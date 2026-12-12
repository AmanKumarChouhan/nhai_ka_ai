"""Persist engineering findings and overlay the append-only review and approval journal."""

from contextlib import closing
import json
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from threading import RLock
from typing import TypedDict
from uuid import uuid4

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt
from langsmith import tracing_context

from app.package_models import AuditPackage
from app.pilot_storage import append_event, initialize_journal
from app.regulations import Corpus, search
from app.review import ReviewDecision
from app.rules import RULES, RULESET_VERSION, validate_package


class AuditState(TypedDict, total=False):
    package: dict
    corpus: dict | None
    extraction: dict
    report: dict


def run_checks(state: AuditState) -> AuditState:
    package = AuditPackage.model_validate(state["package"])
    findings = validate_package(package)
    contexts = {}
    if state.get("corpus") and package.applicable_on and package.regulatory_scope:
        corpus = Corpus.model_validate(state["corpus"])
        for rule in RULES:
            matches = search(corpus, rule.title, package.applicable_on, package.regulatory_scope,
                             rule_id=rule.id, limit=3)
            if matches:
                contexts[rule.id] = [match.model_dump(mode="json") for match in matches]
    return {"report": {
        "package": package.name,
        "ruleset": RULESET_VERSION,
        "applicable_on": package.applicable_on.isoformat() if package.applicable_on else None,
        "regulatory_scope": package.regulatory_scope,
        "status": "pending_review",
        "extraction": state.get("extraction", {}),
        "findings": [finding.model_dump(mode="json") for finding in findings],
        "regulatory_context": contexts,
        "corpus": state["corpus"]["name"] if state.get("corpus") else None,
    }}


def approval_gate(state: AuditState) -> AuditState:
    review = interrupt({"status": "pending_review"})
    return {"report": {**state["report"], "status": review["decision"], "review": review}}


class PackageWorkflow:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.lock = RLock()
        self.builder = StateGraph(AuditState)
        self.builder.add_node("run_checks", run_checks)
        self.builder.add_node("approval_gate", approval_gate)
        self.builder.add_edge(START, "run_checks")
        self.builder.add_edge("run_checks", "approval_gate")
        self.builder.add_edge("approval_gate", END)

    def start(self, package: AuditPackage, corpus: Corpus | None, *, extraction: dict | None = None) -> dict:
        run_id = uuid4().hex
        with self.lock, tracing_context(enabled=False), closing(
            sqlite3.connect(self.db_path, check_same_thread=False)
        ) as connection:
            graph = self.builder.compile(checkpointer=SqliteSaver(connection))
            state = graph.invoke(
                {"package": package.model_dump(mode="json"), "extraction": extraction or {},
                 "corpus": corpus.model_dump(mode="json") if corpus else None},
                {"configurable": {"thread_id": run_id}},
            )
            return {"id": run_id, **state["report"]}

    def get(self, run_id: str) -> dict | None:
        with self.lock, tracing_context(enabled=False), closing(
            sqlite3.connect(self.db_path, check_same_thread=False)
        ) as connection:
            graph = self.builder.compile(checkpointer=SqliteSaver(connection))
            snapshot = graph.get_state({"configurable": {"thread_id": run_id}})
            report = snapshot.values.get("report")
            if report is None:
                return None
            initialize_journal(connection)
            for action, payload in connection.execute(
                "SELECT action, payload FROM audit_events WHERE run_id = ? "
                "AND action IN ('package_review', 'package_approval') ORDER BY id", (run_id,)
            ):
                event = json.loads(payload)
                if action == "package_review":
                    report = {**report, "review": event, "status": event["decision"]}
                else:
                    report = {**report, "approval": event}
            return {"id": run_id, **report}

    def review(self, run_id: str, decision: ReviewDecision) -> dict:
        with self.lock:
            report = self.get(run_id)
            if report is None:
                raise KeyError(run_id)
            if report.get("review"):
                raise ValueError("This audit already has a reviewer decision.")
            review = {**decision.model_dump(),
                      "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            # The journal entry is the decision. A crash cannot commit one without the other.
            self._record(run_id, "package_review", decision.reviewer, review)
            return {**report, "review": review, "status": review["decision"]}

    def approve(self, run_id: str, actor: str, rationale: str) -> dict:
        with self.lock:
            report = self.get(run_id)
            if report is None:
                raise KeyError(run_id)
            if not report.get("review") or report["status"] == "clarification_requested":
                raise ValueError("Approval requires a resolved reviewer decision.")
            if report["review"]["reviewer"].casefold() == actor.casefold():
                raise ValueError("A different account must approve the reviewer decision.")
            if report.get("approval"):
                raise ValueError("This audit already has an approval.")
            approval = {"approver": actor, "rationale": rationale,
                        "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            self._record(run_id, "package_approval", actor, approval)
            return {**report, "approval": approval}

    def _record(self, run_id: str, action: str, actor: str, payload: dict) -> None:
        with closing(sqlite3.connect(self.db_path)) as db, db:
            initialize_journal(db)
            append_event(db, run_id, action, actor, payload, payload["recorded_at"])
