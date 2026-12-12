"""Hold extracted candidate rows until a reviewer assembles them into an audit."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

from app.pilot_storage import retention_days


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(db_path)
    db.execute("PRAGMA secure_delete=ON")
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS package_drafts (
            id TEXT PRIMARY KEY,
            created_at TEXT NOT NULL,
            payload TEXT NOT NULL,
            run_id TEXT
        )
        """
    )
    db.execute("""
        CREATE TABLE IF NOT EXISTS package_draft_sources (
            draft_id TEXT NOT NULL REFERENCES package_drafts(id),
            kind TEXT NOT NULL,
            pdf BLOB NOT NULL,
            PRIMARY KEY (draft_id, kind)
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS package_drafts_run_id ON package_drafts (run_id)")
    return db


def cutoff() -> str:
    days = retention_days()
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds") if days else ""


def purge_expired(db_path: Path) -> int:
    threshold = cutoff()
    if not threshold:
        return 0
    with closing(_connect(db_path)) as db, db:
        return db.execute("DELETE FROM package_draft_sources WHERE draft_id IN "
                          "(SELECT id FROM package_drafts WHERE created_at <= ?)", (threshold,)).rowcount


def save(db_path: Path, payload: dict, sources: dict[str, bytes]) -> str:
    draft_id = uuid4().hex
    created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with closing(_connect(db_path)) as db, db:
        db.execute("INSERT INTO package_drafts (id, created_at, payload) VALUES (?, ?, ?)",
                   (draft_id, created_at, json.dumps(payload)))
        db.executemany("INSERT INTO package_draft_sources (draft_id, kind, pdf) VALUES (?, ?, ?)",
                       ((draft_id, kind, data) for kind, data in sources.items()))
    return draft_id


def load(db_path: Path, draft_id: str) -> dict | None:
    with closing(_connect(db_path)) as db:
        row = db.execute("SELECT created_at, payload, run_id FROM package_drafts WHERE id = ?",
                         (draft_id,)).fetchone()
        sources = [kind for (kind,) in db.execute(
            "SELECT kind FROM package_draft_sources JOIN package_drafts ON id = draft_id "
            "WHERE draft_id = ? AND created_at > ?", (draft_id, cutoff()))]
    if row is None:
        return None
    return {"id": draft_id, "created_at": row[0], "run_id": row[2], "source_kinds": sources, **json.loads(row[1])}


def for_run(db_path: Path, run_id: str) -> tuple[str, dict[str, str]] | None:
    """Map a finding's source label back to the original PDF in its draft."""
    with closing(_connect(db_path)) as db:
        row = db.execute("SELECT id, payload FROM package_drafts WHERE run_id = ? AND created_at > ?", (run_id, cutoff())).fetchone()
        if row is None:
            return None
        draft_id, payload = row
        kinds = db.execute("SELECT kind FROM package_draft_sources WHERE draft_id = ?", (draft_id,)).fetchall()
    documents = json.loads(payload)["documents"]
    names = {}
    for (kind,) in kinds:
        document = documents[kind]
        names[f"{document['filename']} · {document['sha256'][:16]}"] = kind
    return draft_id, names


def source(db_path: Path, draft_id: str, kind: str) -> bytes | None:
    with closing(_connect(db_path)) as db:
        row = db.execute("SELECT pdf FROM package_draft_sources JOIN package_drafts ON id = draft_id "
                         "WHERE draft_id = ? AND kind = ? AND created_at > ?",
                         (draft_id, kind, cutoff())).fetchone()
    return row[0] if row else None


def set_run(db_path: Path, draft_id: str, run_id: str, included: list[str]) -> None:
    """Record the audit a draft produced and which of its tables went into it."""
    with closing(_connect(db_path)) as db, db:
        row = db.execute("SELECT payload FROM package_drafts WHERE id = ? AND run_id IS NULL",
                         (draft_id,)).fetchone()
        if row:
            payload = json.dumps({**json.loads(row[0]), "included": included})
            db.execute("UPDATE package_drafts SET run_id = ?, payload = ? WHERE id = ?",
                       (run_id, payload, draft_id))
