#!/usr/bin/env python3
"""Create a deterministic stratified sample from eligible MALLET TSV shards."""

import argparse
import heapq
import hashlib
import logging
try:
    import ujson as json  # type: ignore
except ImportError:
    import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Iterable
from urllib.parse import urlparse

from s3_overwrite import add_force_s3_overwrite_argument, assert_can_write_uri
from impresso_cookbook import get_s3_client, get_timestamp, get_transport_params, setup_logging  # type: ignore
from smart_open import open as smart_open  # type: ignore
from uri_freshness import is_fresh

log = logging.getLogger(__name__)


CI_ID_RE = re.compile(r"^(?P<newspaper>.+?)-(?P<year>\d{4})-\d{2}-\d{2}-")


def list_s3(prefix: str, suffix: str) -> list[str]:
    """List S3 objects with the given prefix and suffix.
    
    Uses impresso_cookbook get_s3_client() which loads credentials from .env file.
    """
    parsed = urlparse(prefix)
    bucket = parsed.netloc
    key_prefix = parsed.path.lstrip("/")
    client = get_s3_client()
    paginator = client.get_paginator("list_objects_v2")
    paths: list[str] = []
    for page in paginator.paginate(Bucket=bucket, Prefix=key_prefix):
        for item in page.get("Contents", []):
            key = item["Key"]
            if key.endswith(suffix):
                paths.append(f"s3://{bucket}/{key}")
    return sorted(paths)


def list_local(prefix: str, suffix: str) -> list[str]:
    root = Path(prefix)
    return sorted(str(path) for path in root.rglob(f"*{suffix}") if path.is_file())


def expand_inputs(inputs: list[str], prefixes: list[str], suffix: str) -> list[str]:
    paths = list(inputs)
    for prefix in prefixes:
        if prefix.startswith("s3://"):
            paths.extend(list_s3(prefix, suffix))
        else:
            paths.extend(list_local(prefix, suffix))
    return sorted(dict.fromkeys(paths))


def stratum_for_ci_id(ci_id: str, fields: set[str]) -> str:
    match = CI_ID_RE.match(ci_id)
    newspaper = "unknown"
    decade = "unknown"
    year = "unknown"
    if match:
        newspaper = match.group("newspaper")
        year_int = int(match.group("year"))
        year = str(year_int)
        decade = f"{year_int // 10 * 10}s"

    parts: list[str] = []
    if "newspaper" in fields:
        parts.append(newspaper)
    if "year" in fields:
        parts.append(year)
    if "decade" in fields:
        parts.append(decade)
    return "|".join(parts) if parts else "all"


def score_line(seed: int, ci_id: str) -> int:
    digest = hashlib.blake2b(f"{seed}\t{ci_id}".encode("utf-8"), digest_size=8)
    return int.from_bytes(digest.digest(), "big")


def iter_rows(paths: Iterable[str]) -> Iterable[tuple[str, str]]:
    for path in paths:
        with smart_open(path, "r", encoding="utf-8", transport_params=get_transport_params(path)) as handle:
            for line in handle:
                row = line.rstrip("\n")
                if not row:
                    continue
                fields = row.split("\t", 2)
                if len(fields) != 3:
                    continue
                yield fields[0], row


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Sample eligible MALLET TSV rows with deterministic stratification."
    )
    parser.add_argument("--input", action="append", default=[])
    parser.add_argument("--s3-prefix", action="append", default=[])
    parser.add_argument("--input-suffix", default=".eligible.tsv.bz2")
    parser.add_argument("--sample-size", type=int, required=True)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--strata", default="newspaper,decade")
    parser.add_argument("--min-per-stratum", type=int, default=0)
    parser.add_argument("--max-per-stratum", type=int)
    parser.add_argument(
        "--vocab",
        help=(
            "Vocabulary the eligible texts were filtered with. If given, fail when "
            "any input is older than it."
        ),
    )
    parser.add_argument("--output", required=True)
    parser.add_argument("--manifest-output", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--language", required=True)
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

    inputs = expand_inputs(args.input, args.s3_prefix, args.input_suffix)
    if not inputs:
        log.error("No input files found")
        return 2

    if args.vocab:
        stale = [path for path in inputs if not is_fresh(path, args.vocab)]
        if stale:
            log.error(
                "%d of %d eligible file(s) are older than %s, e.g. %s. "
                "Re-extract the eligible texts before sampling.",
                len(stale),
                len(inputs),
                args.vocab,
                stale[0],
            )
            return 2

    assert_can_write_uri(args.output, force_s3_overwrite=args.force_s3_overwrite)
    assert_can_write_uri(
        args.manifest_output, force_s3_overwrite=args.force_s3_overwrite
    )

    stratum_fields = {field.strip() for field in args.strata.split(",") if field.strip()}
    heaps: dict[str, list[tuple[int, str]]] = defaultdict(list)
    stratum_counts: Counter[str] = Counter()
    malformed = 0

    # Keep the best max_per_stratum rows per stratum if configured. Otherwise
    # keep all rows per stratum and trim globally later.
    stratum_limit = args.max_per_stratum
    for ci_id, row in iter_rows(inputs):
        stratum = stratum_for_ci_id(ci_id, stratum_fields)
        stratum_counts[stratum] += 1
        score = score_line(args.seed, ci_id)
        heap = heaps[stratum]
        item = (-score, row)
        if stratum_limit:
            if len(heap) < stratum_limit:
                heapq.heappush(heap, item)
            elif item > heap[0]:
                heapq.heapreplace(heap, item)
        else:
            heap.append(item)

    candidates: list[tuple[int, str, str]] = []
    selected_by_stratum: Counter[str] = Counter()

    for stratum, heap in heaps.items():
        rows = sorted(((-score, row) for score, row in heap), key=lambda item: item[0])
        guaranteed = rows[: args.min_per_stratum] if args.min_per_stratum else []
        for score, row in guaranteed:
            candidates.append((score, stratum, row))
            selected_by_stratum[stratum] += 1
        for score, row in rows[len(guaranteed) :]:
            candidates.append((score, stratum, row))

    # Deduplicate rows that may have appeared through overlapping inputs, then
    # keep the globally best scoring rows.
    seen: set[str] = set()
    unique_candidates: list[tuple[int, str, str]] = []
    for score, stratum, row in sorted(candidates, key=lambda item: item[0]):
        ci_id = row.split("\t", 1)[0]
        if ci_id in seen:
            continue
        seen.add(ci_id)
        unique_candidates.append((score, stratum, row))

    selected = unique_candidates[: args.sample_size]
    selected_by_stratum = Counter(stratum for _, stratum, _ in selected)

    with smart_open(args.output, "w", encoding="utf-8", transport_params=get_transport_params(args.output)) as out:
        for _, _, row in selected:
            out.write(row)
            out.write("\n")

    manifest = {
        "created_at": get_timestamp(),
        "run_id": args.run_id,
        "language": args.language,
        "inputs": inputs,
        "criteria": {
            "sample_size": args.sample_size,
            "seed": args.seed,
            "strata": sorted(stratum_fields),
            "min_per_stratum": args.min_per_stratum,
            "max_per_stratum": args.max_per_stratum,
        },
        "counts": {
            "input_rows": sum(stratum_counts.values()),
            "malformed_rows": malformed,
            "candidate_rows": len(unique_candidates),
            "sample_rows": len(selected),
        },
        "stratum_counts": dict(sorted(stratum_counts.items())),
        "selected_by_stratum": dict(sorted(selected_by_stratum.items())),
    }
    with smart_open(args.manifest_output, "w", encoding="utf-8", transport_params=get_transport_params(args.manifest_output)) as handle:
        json.dump(manifest, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
