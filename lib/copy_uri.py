#!/usr/bin/env python3
"""Copy files between local paths and smart_open-supported URIs."""

import argparse
import logging
import shutil
from pathlib import Path

from smart_open import open as smart_open  # type: ignore

from s3_overwrite import (
    add_force_s3_overwrite_argument,
    assert_can_write_uri,
    is_s3_uri,
    s3_uri_exists,
)
from impresso_cookbook import get_transport_params, setup_logging  # type: ignore

log = logging.getLogger(__name__)

CHUNK_SIZE = 8 * 1024 * 1024


def uri_exists(path: str) -> bool:
    if is_s3_uri(path):
        return s3_uri_exists(path)
    return Path(path).exists()


def same_content(left: str, right: str) -> bool:
    """Compare the raw stored bytes of two existing URIs."""
    if left == right:
        return True
    with smart_open(
        left, "rb", compression="disable", transport_params=get_transport_params(left)
    ) as left_handle, smart_open(
        right, "rb", compression="disable", transport_params=get_transport_params(right)
    ) as right_handle:
        while True:
            left_chunk = left_handle.read(CHUNK_SIZE)
            if left_chunk != right_handle.read(CHUNK_SIZE):
                return False
            if not left_chunk:
                return True


def copy_uri(
    src: str,
    dst: str,
    *,
    force_s3_overwrite: bool,
    skip_existing: bool,
) -> None:
    if skip_existing and uri_exists(dst):
        log.info("Destination exists, skipping copy: %s", dst)
        return
    assert_can_write_uri(dst, force_s3_overwrite=force_s3_overwrite)
    # Copy raw bytes unless the compression suffix changes (e.g. .tsv.bz2 -> .tsv).
    compression = (
        "disable" if Path(src).suffix == Path(dst).suffix else "infer_from_extension"
    )
    with smart_open(
        src, "rb", compression=compression, transport_params=get_transport_params(src)
    ) as in_handle:
        with smart_open(
            dst, "wb", compression=compression, transport_params=get_transport_params(dst)
        ) as out_handle:
            shutil.copyfileobj(in_handle, out_handle)


def main() -> int:
    parser = argparse.ArgumentParser(description="Copy local/S3 URI pairs.")
    parser.add_argument("pairs", nargs="+", help="Source/destination URI pairs")
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Logging level (default: %(default)s)",
    )
    parser.add_argument(
        "--log-file", dest="log_file", help="Write log to FILE", metavar="FILE"
    )
    parser.add_argument(
        "--skip-existing",
        action="store_true",
        help="Skip a source/destination pair when the destination already exists.",
    )
    parser.add_argument(
        "--skip-identical",
        action="store_true",
        help=(
            "Skip a pair when the s3:// destination already has the same content. "
            "Differing destinations still need --force-s3-overwrite TRUE."
        ),
    )
    add_force_s3_overwrite_argument(parser)
    args = parser.parse_args()
    setup_logging(args.log_level, args.log_file, logger=log)

    if len(args.pairs) % 2:
        parser.error("copy_uri requires source/destination pairs")

    pairs = list(zip(args.pairs[::2], args.pairs[1::2]))
    if args.skip_identical:
        changed = []
        for src, dst in pairs:
            if is_s3_uri(dst) and uri_exists(dst) and same_content(src, dst):
                log.info("Destination is identical, skipping copy: %s", dst)
            else:
                changed.append((src, dst))
        pairs = changed

    # Check every destination first so that a refused overwrite copies nothing.
    for _, dst in pairs:
        if not args.skip_existing or not uri_exists(dst):
            assert_can_write_uri(dst, force_s3_overwrite=args.force_s3_overwrite)

    for src, dst in pairs:
        copy_uri(
            src,
            dst,
            force_s3_overwrite=args.force_s3_overwrite,
            skip_existing=args.skip_existing,
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
