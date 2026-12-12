"""Purge expired PDFs and back up or restore verified SQLite snapshots."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
from hashlib import file_digest
import json
from pathlib import Path
import sqlite3
import shutil
from tempfile import TemporaryDirectory
from uuid import uuid4

from app import drafts
from app.pilot_storage import data_dir, retention_days


DATABASES = {"reviews.sqlite3", "reviews-users.sqlite3", "reviews-packages.sqlite3"}


def digest(path: Path) -> str:
    with path.open("rb") as file:
        return file_digest(file, "sha256").hexdigest()


def restore(snapshot: Path, destination: Path) -> Path:
    """Validate a snapshot and copy it into a new directory for a restore drill."""
    snapshot, destination = snapshot.resolve(), destination.absolute()
    if destination.exists() or destination.is_symlink() or destination.resolve().is_relative_to(snapshot):
        raise ValueError("Use a new directory outside the snapshot.")
    manifest = json.loads((snapshot / "manifest.json").read_text(encoding="utf-8"))
    hashes = manifest["sha256"]
    if not isinstance(hashes, dict) or not hashes or not hashes.keys() <= DATABASES:
        raise ValueError("Snapshot manifest contains unexpected SQLite files.")
    with TemporaryDirectory(prefix=".restore-", dir=destination.parent) as working:
        staging = Path(working) / "verified"
        staging.mkdir(mode=0o700)
        for name, expected in hashes.items():
            source = snapshot / name
            if not source.is_file() or source.is_symlink():
                raise ValueError(f"Missing or invalid snapshot file: {name}")
            target = staging / name
            shutil.copyfile(source, target)
            target.chmod(0o600)
            if digest(target) != expected:
                raise ValueError(f"Snapshot checksum mismatch: {name}")
            with closing(sqlite3.connect(target.as_uri() + "?mode=ro", uri=True)) as db:
                if db.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                    raise ValueError(f"Snapshot integrity check failed: {name}")
        if destination.exists() or destination.is_symlink():
            raise ValueError("Restore destination already exists.")
        staging.rename(destination)
    return destination


def backup(source: Path, destination: Path) -> Path:
    source, destination = source.resolve(), destination.resolve()
    if destination == source or destination.is_relative_to(source):
        raise ValueError("Use a separate approved encrypted backup destination.")
    databases = [source / name for name in sorted(DATABASES) if (source / name).is_file()]
    if not databases:
        raise ValueError("No application databases found.")
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    recorded_at = datetime.now(timezone.utc)
    snapshot = destination / f"dpr-{recorded_at:%Y%m%dT%H%M%SZ}-{uuid4().hex[:8]}"
    with TemporaryDirectory(prefix=".staging-", dir=destination) as working:
        staging = Path(working) / "snapshot"
        staging.mkdir(mode=0o700)
        hashes = {}
        for original in databases:
            target = staging / original.name
            with closing(sqlite3.connect(original.as_uri() + "?mode=ro", uri=True)) as live, closing(
                sqlite3.connect(target)
            ) as copy:
                live.backup(copy)
                if copy.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                    raise ValueError(f"Backup failed integrity check: {original.name}")
            target.chmod(0o600)
            hashes[target.name] = digest(target)
        (staging / "manifest.json").write_text(json.dumps({
            "created_at": recorded_at.isoformat(), "sha256": hashes,
        }, indent=2) + "\n", encoding="utf-8")
        staging.rename(snapshot)
    return snapshot


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("purge", help="Delete expired source PDFs, keeping the audit records.")
    save = commands.add_parser("backup")
    save.add_argument("encrypted_destination", type=Path)
    load = commands.add_parser("restore", help="Restore a verified snapshot into a new directory.")
    load.add_argument("snapshot", type=Path)
    load.add_argument("new_encrypted_directory", type=Path)
    args = parser.parse_args()
    if args.command == "backup":
        print(backup(data_dir(), args.encrypted_destination))
    elif args.command == "restore":
        print(restore(args.snapshot, args.new_encrypted_directory))
    else:
        if not retention_days():
            parser.error("Set a positive DPR_DOCUMENT_RETENTION_DAYS.")
        db = data_dir() / "reviews-packages.sqlite3"
        print(f"Purged {drafts.purge_expired(db) if db.exists() else 0} original PDFs.")


if __name__ == "__main__":
    main()
