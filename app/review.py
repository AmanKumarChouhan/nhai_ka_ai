"""Store an append-only review history in the local SQLite database."""

from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from typing import Annotated, Literal

from pydantic import BaseModel, StringConstraints

from app.pilot_storage import append_event, initialize_journal

Decision = Literal["confirmed", "rejected", "clarification_requested"]
DECISION_LABELS: dict[Decision, str] = {
    "confirmed": "Confirmed discrepancy",
    "rejected": "Rejected finding",
    "clarification_requested": "Requested clarification",
}


class ReviewDecision(BaseModel):
    reviewer: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
    decision: Decision
    rationale: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


class ApprovalRequest(BaseModel):
    rationale: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


class ReviewEvent(ReviewDecision):
    recorded_at: str


def initialize(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS reviews (
                id INTEGER PRIMARY KEY,
                audit_id TEXT NOT NULL,
                reviewer TEXT NOT NULL,
                decision TEXT NOT NULL,
                rationale TEXT NOT NULL,
                recorded_at TEXT NOT NULL
            )
            """
        )


def record_review(db_path: Path, audit_id: str, review: ReviewDecision) -> None:
    recorded_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with closing(sqlite3.connect(db_path)) as db, db:
        initialize_journal(db)
        append_event(db, audit_id, "width_review", review.reviewer, review.model_dump(), recorded_at)
        db.execute(
            """
            INSERT INTO reviews (audit_id, reviewer, decision, rationale, recorded_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (audit_id, review.reviewer, review.decision, review.rationale, recorded_at),
        )


def review_history(db_path: Path, audit_id: str) -> list[ReviewEvent]:
    with closing(sqlite3.connect(db_path)) as db:
        db.row_factory = sqlite3.Row
        rows = db.execute(
            """
            SELECT reviewer, decision, rationale, recorded_at
            FROM reviews WHERE audit_id = ? ORDER BY id DESC
            """,
            (audit_id,),
        )
        return [ReviewEvent(**dict(row)) for row in rows]
