"""Pilot data location and an append-only application audit journal."""
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3

ROOT = Path(__file__).resolve().parents[1]


def data_dir() -> Path:
    return Path(os.environ.get("DPR_DATA_DIR", ROOT / "data")).resolve()


def retention_days() -> int:
    days = int(os.environ.get("DPR_DOCUMENT_RETENTION_DAYS", "0"))
    if not 0 <= days <= 36500:
        raise ValueError("DPR_DOCUMENT_RETENTION_DAYS must be from 0 to 36500.")
    return days


def initialize_journal(db: sqlite3.Connection) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS audit_events (
        id INTEGER PRIMARY KEY, run_id TEXT NOT NULL, action TEXT NOT NULL,
        actor TEXT NOT NULL, recorded_at TEXT NOT NULL, payload TEXT NOT NULL
    )""")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS audit_event_package_once
        ON audit_events(run_id, action) WHERE action IN ('package_review', 'package_approval')""")
    # REPLACE can delete suppressed rows without recursive triggers on some connections.
    db.execute("""CREATE TRIGGER IF NOT EXISTS audit_events_no_replace BEFORE INSERT ON audit_events
        WHEN EXISTS(SELECT 1 FROM audit_events WHERE id = NEW.id
            OR (run_id = NEW.run_id AND action = NEW.action
                AND action IN ('package_review', 'package_approval')))
        BEGIN SELECT RAISE(ABORT, 'audit event already exists'); END""")
    for operation in ("UPDATE", "DELETE"):
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS audit_events_no_{operation.lower()}
            BEFORE {operation} ON audit_events BEGIN SELECT RAISE(ABORT, 'append-only journal'); END""")


def append_event(db, run_id, action, actor, payload, recorded_at=None):
    timestamp = recorded_at or datetime.now(timezone.utc).isoformat(timespec="microseconds")
    db.execute("INSERT INTO audit_events(run_id, action, actor, recorded_at, payload) VALUES (?, ?, ?, ?, ?)",
               (run_id, action, actor, timestamp, json.dumps(payload, ensure_ascii=False)))


def log_export(db_path, run_id, actor, extension, digest, approved):
    with closing(sqlite3.connect(db_path)) as db, db:
        initialize_journal(db)
        append_event(db, run_id, "report_export", actor,
                     {"format": extension, "sha256": digest, "approved": approved})
