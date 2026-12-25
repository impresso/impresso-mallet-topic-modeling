#!/usr/bin/env python3
"""Create a topic-model vocabulary from aggregated lemma frequencies."""

import argparse
import bz2
import hashlib
import logging
try:
    import ujson as json  # type: ignore
except ImportError:
    import json
from pathlib import Path
from typing import Iterable

from smart_open import open as smart_open  # type: ignore

from s3_overwrite import add_force_s3_overwrite_argument, assert_can_write_uri
from impresso_cookbook import get_timestamp, get_transport_params, setup_logging  # type: ignore

log = logging.getLogger(__name__)


def read_word_file(path: str | None, lower: bool = True) -> set[str]:
    if not path:
        return set()
    if not path.startswith("s3://") and not Path(path).exists():
        raise FileNotFoundError(
            f"word list not found: {path} (create an empty file if there is nothing to list)"
        )

    words: set[str] = set()
    with smart_open(path, "r", encoding="utf-8", transport_params=get_transport_params(path)) as handle:
        for line in handle:
            word = line.strip().split("\t", 1)[0]
            if word:
                words.add(word.lower() if lower else word)
    return words


def sha256_path(path: str | None) -> str | None:
    if not path:
        return None
    if not path.startswith("s3://") and not Path(path).exists():
        return None

    digest = hashlib.sha256()
    with smart_open(path, "rb", transport_params=get_transport_params(path)) as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def iter_vocab(
    freqs: dict[str, int],
    *,
    min_freq: int,
    max_freq: int,
    min_length: int,
    negative_words: set[str],
    include_words: set[str],
    exclude_words: set[str],
) -> Iterable[tuple[str, int]]:
    for lemma, count in freqs.items():
        normalized = lemma.strip().lower()
        if not normalized:
            continue
        if len(normalized) < min_length:
            continue
        if count < min_freq or count > max_freq:
            continue
        if normalized in negative_words or normalized in exclude_words:
            continue
        if include_words and normalized not in include_words:
            continue
        yield normalized, int(count)


def write_vocab(path: str, rows: list[tuple[str, int]]) -> None:
    with smart_open(path, "w", encoding="utf-8", transport_params=get_transport_params(path)) as handle:
        for lemma, count in rows:
            handle.write(f"{lemma}\t{count}\n")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Trim an aggregated lemmafreq JSON file into a topic vocabulary."
    )
    parser.add_argument("--lemmafreq", required=True, help="Aggregated lemmafreq JSON.bz2")
    parser.add_argument(
        "--freqs-key",
        default="freqs",
        help="JSON object key containing lemma frequencies (default: %(default)s)",
    )
    parser.add_argument("--language", required=True, help="Language code")
    parser.add_argument("--min-frequency", type=int, required=True)
    parser.add_argument("--max-frequency", type=int, required=True)
    parser.add_argument("--min-length", type=int, default=3)
    parser.add_argument(
        "--negative-list",
        action="append",
        default=[],
        help="Words to exclude. Can be provided multiple times.",
    )
    parser.add_argument("--include-vocab", help="Optional allow-list")
    parser.add_argument(
        "--exclude-vocab",
        action="append",
        default=[],
        help="Optional deny-list. Can be provided multiple times.",
    )
    parser.add_argument("--output", required=True, help="Output vocab TSV")
    parser.add_argument("--metadata-output", required=True, help="Output metadata JSON")
    parser.add_argument("--run-id", required=True)
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Logging level (default: %(default)s)",
    )
    parser.add_argument(
        "--log-file", dest="log_file", help="Write log to FILE", metavar="FILE"
    )
    add_force_s3_overwrite_argument(parser)
    args = parser.parse_args()
    setup_logging(args.log_level, args.log_file, logger=log)

    assert_can_write_uri(args.output, force_s3_overwrite=args.force_s3_overwrite)
    assert_can_write_uri(
        args.metadata_output, force_s3_overwrite=args.force_s3_overwrite
    )

    negative_words: set[str] = set()
    for negative_list in args.negative_list:
        negative_words.update(read_word_file(negative_list))
    include_words = read_word_file(args.include_vocab)
    exclude_words: set[str] = set()
    for exclude_vocab in args.exclude_vocab:
        exclude_words.update(read_word_file(exclude_vocab))

    with smart_open(args.lemmafreq, "r", encoding="utf-8", transport_params=get_transport_params(args.lemmafreq)) as handle:
        data = json.load(handle)

    freqs = data.get(args.freqs_key)
    if not isinstance(freqs, dict):
        log.error("Lemmafreq file does not contain a %r object", args.freqs_key)
        return 2

    rows = sorted(
        iter_vocab(
            {str(k): int(v) for k, v in freqs.items()},
            min_freq=args.min_frequency,
            max_freq=args.max_frequency,
            min_length=args.min_length,
            negative_words=negative_words,
            include_words=include_words,
            exclude_words=exclude_words,
        ),
        key=lambda item: (-item[1], item[0]),
    )
    write_vocab(args.output, rows)

    metadata = {
        "created_at": get_timestamp(),
        "run_id": args.run_id,
        "language": args.language,
        "source_lemmafreq": args.lemmafreq,
        "source_lemmafreq_sha256": sha256_path(args.lemmafreq),
        "source_freqs_key": args.freqs_key,
        "source_metadata": {
            k: v for k, v in data.items() if k not in {"freqs", "normalized_freqs"}
        },
        "criteria": {
            "min_frequency": args.min_frequency,
            "max_frequency": args.max_frequency,
            "min_length": args.min_length,
            "negative_lists": args.negative_list,
            "negative_list_sha256": {
                path: sha256_path(path) for path in args.negative_list
            },
            "include_vocab": args.include_vocab,
            "include_vocab_sha256": sha256_path(args.include_vocab),
            "exclude_vocabs": args.exclude_vocab,
            "exclude_vocab_sha256": {
                path: sha256_path(path) for path in args.exclude_vocab
            },
        },
        "counts": {
            "source_vocab_size": len(freqs),
            "output_vocab_size": len(rows),
            "negative_words": len(negative_words),
            "include_words": len(include_words),
            "exclude_words": len(exclude_words),
        },
    }

    with smart_open(args.metadata_output, "w", encoding="utf-8", transport_params=get_transport_params(args.metadata_output)) as handle:
        json.dump(metadata, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
