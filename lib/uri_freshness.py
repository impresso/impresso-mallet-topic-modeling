#!/usr/bin/env python3
"""Check whether a derived local/S3 artifact is at least as new as its source.

Exit codes: 0 = fresh, 3 = target missing or older than source, 2 = error.
"""

from __future__ import annotations

import argparse
import logging
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from impresso_cookbook import get_s3_client, setup_logging  # type: ignore

log = logging.getLogger(__name__)

EXIT_FRESH = 0
EXIT_ERROR = 2
EXIT_STALE = 3


def uri_mtime(path: str) -> datetime | None:
    """Return the modification time of a local path or S3 object, None if missing."""
    if not path.startswith("s3://"):
        local = Path(path)
        if not local.exists():
            return None
        return datetime.fromtimestamp(local.stat().st_mtime, tz=timezone.utc)

    from botocore.exceptions import ClientError  # type: ignore

    parsed = urlparse(path)
    try:
        response = get_s3_client().head_object(
            Bucket=parsed.netloc, Key=parsed.path.lstrip("/")
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") in {"404", "NoSuchKey", "NotFound"}:
            return None
        raise
    return response["LastModified"]


def is_fresh(target: str, source: str) -> bool:
    """Return True if target exists and is not older than source."""
    source_mtime = uri_mtime(source)
    if source_mtime is None:
        raise FileNotFoundError(f"source does not exist: {source}")
    target_mtime = uri_mtime(target)
    return target_mtime is not None and target_mtime >= source_mtime


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", help="Derived artifact, local path or s3:// URI")
    parser.add_argument("source", help="Artifact it was derived from")
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Logging level (default: %(default)s)",
    )
    parser.add_argument(
        "--log-file", dest="log_file", help="Write log to FILE", metavar="FILE"
    )
    args = parser.parse_args()
    setup_logging(args.log_level, args.log_file, logger=log)

    try:
        fresh = is_fresh(args.target, args.source)
    except Exception as exc:
        log.error("Freshness check failed: %s", exc)
        return EXIT_ERROR
    if fresh:
        return EXIT_FRESH
    log.info("Missing or older than %s: %s", args.source, args.target)
    return EXIT_STALE


if __name__ == "__main__":
    raise SystemExit(main())
