"""Operations CLI: PostgreSQL backups with pg_dump, retention pruning and S3 upload.

Shows argparse, subprocess, filesystem cleanup and a boto3 client. Indexing fixture
only; it is never run by the ingestion agent.
"""

import argparse
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import boto3
from botocore.exceptions import BotoCoreError, ClientError

DEFAULT_KEEP_DAYS = 14


def run_pg_dump(database_url: str, output_dir: Path) -> Path:
    """Write a compressed custom-format pg_dump archive and return its path.

    The password is passed via the environment, never on the command line.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    target = output_dir / f"backup-{datetime.now(UTC):%Y%m%dT%H%M%SZ}.dump"
    try:
        subprocess.run(
            ["pg_dump", "--format=custom", "--compress=9", "--file", str(target), database_url],
            check=True, capture_output=True, text=True, timeout=3600,
            env={**os.environ, "PGCONNECT_TIMEOUT": "10"},
        )
    except FileNotFoundError as exc:
        raise SystemExit("pg_dump is not installed or not on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        target.unlink(missing_ok=True)
        raise SystemExit("pg_dump took longer than an hour; partial file removed") from exc
    except subprocess.CalledProcessError as exc:
        target.unlink(missing_ok=True)
        raise SystemExit(f"pg_dump failed: {exc.stderr.strip()[:500]}") from exc
    return target


def prune_old_backups(output_dir: Path, keep_days: int = DEFAULT_KEEP_DAYS, dry_run: bool = False) -> list[Path]:
    """Delete local backups older than `keep_days`, always keeping the newest one."""
    backups = sorted(output_dir.glob("backup-*.dump"), key=lambda path: path.stat().st_mtime)
    cutoff = datetime.now(UTC) - timedelta(days=keep_days)
    removed = []
    for path in backups[:-1]:
        if datetime.fromtimestamp(path.stat().st_mtime, UTC) < cutoff:
            if not dry_run:
                path.unlink()
            removed.append(path)
    return removed


def upload_to_s3(path: Path, bucket: str, prefix: str = "postgres/") -> str:
    """Upload a backup with server-side encryption and return its s3:// URI."""
    key = f"{prefix}{path.name}"
    try:
        boto3.client("s3").upload_file(
            str(path), bucket, key, ExtraArgs={"ServerSideEncryption": "AES256"},
        )
    except (BotoCoreError, ClientError) as exc:
        raise SystemExit(f"S3 upload failed for {path.name}: {exc}") from exc
    return f"s3://{bucket}/{key}"


def main(argv: list[str] | None = None) -> int:
    """Command-line entry point: back up, optionally upload, then prune."""
    parser = argparse.ArgumentParser(description="Back up the orders database")
    parser.add_argument("--output", type=Path, default=Path("backups"))
    parser.add_argument("--bucket", help="S3 bucket for off-site copies")
    parser.add_argument("--keep-days", type=int, default=DEFAULT_KEEP_DAYS)
    parser.add_argument("--dry-run", action="store_true", help="Show what would be pruned")
    args = parser.parse_args(argv)
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        print("DATABASE_URL is not set", file=sys.stderr)
        return 2
    archive = run_pg_dump(database_url, args.output)
    print(f"Wrote {archive}")
    if args.bucket:
        print(f"Uploaded {upload_to_s3(archive, args.bucket)}")
    for path in prune_old_backups(args.output, args.keep_days, args.dry_run):
        print(f"{'Would remove' if args.dry_run else 'Removed'} {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
