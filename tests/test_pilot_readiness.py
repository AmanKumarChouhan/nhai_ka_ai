from contextlib import ExitStack, closing
from datetime import date
import csv
import json
import sqlite3

from fastapi.testclient import TestClient
from openpyxl import load_workbook
from io import BytesIO
import pytest
from reportlab.pdfgen.canvas import Canvas
from pydantic import ValidationError

from app import drafts
from app.auth import create_user
from app.ingestion import Block, table_records
from app.main import create_app
from app.package_models import EvidenceRef
from app.text_tables import text_layer_blocks
from app.text_tables import text_layer_blocks
from app.verified_corpus import load_verified
from scripts.evaluate_dpr import Truth, evaluate, markdown
from scripts.export_engineering_rules import export
from scripts.maintain_pilot_storage import backup, restore
from scripts.make_demo_package import demo_package, table_pdf


def test_benchmark_exercises_upload_rules_review_and_exports(tmp_path, monkeypatch):
    def no_docling(*args, **kwargs):
        raise ImportError
    monkeypatch.setattr("app.package_routes.docling_blocks", no_docling)
    files = demo_package()
    for kind, data in files.items():
        (tmp_path / f"{kind}.pdf").write_bytes(data)
    truth = Truth.model_validate({
        "name": "Synthetic benchmark",
        "documents": {kind: f"{kind}.pdf" for kind in files},
        "cells": {
            "schedule": [{"alignment": "Main", "segment_id": "S1", "carriageway_m": "7.00"}],
            "drawing": [{"alignment": "Main", "segment_id": "S1", "carriageway_m": "7.50"}],
            "boq_lines": [{"section": "Earthwork", "line_id": "2", "item_code": "E2", "amount": "55"}],
            "boq_subtotals": [{"section": "Earthwork", "amount": "350"}],
        },
        "continuous_alignments": ["Main"],
        "failures": [
            {"rule_id": "DPR-04", "key": ["Main", "S2", "S3"]},
            {"rule_id": "DPR-06", "key": ["Main", "S1"]},
            {"rule_id": "DPR-12", "key": ["Earthwork", "2"]},
            {"rule_id": "DPR-13", "key": ["Earthwork"]},
        ],
    })
    result = evaluate(tmp_path, truth)
    assert result["cell_accuracy"] == 1
    assert result["micro"] == dict(tp=4, fp=0, fn=0, precision=1, recall=1, f1=1)
    assert "100.0%" in markdown(result)


def test_corpus_validation_and_rule_inventory(tmp_path):
    path = tmp_path / "submitted.json"
    fixture = {"standard_code": "IRC", "clause_number": "fixture-identifier",
               "effective_date": "2026-01-01", "version": "fixture", "source_document": "Fixture only",
               "verified_by": "Fixture reviewer", "source_page": 2, "title": "Fixture",
               "text": "This is a schema test string.", "scope": "test", "rule_ids": ["DPR-06"]}
    path.write_text(json.dumps({"name": "Schema validation fixture", "clauses": [fixture]}))
    indexed = load_verified(path).index().clauses[0]
    assert indexed.effective_from == date(2026, 1, 1) and indexed.source.page == 2
    del fixture["verified_by"]
    path.write_text(json.dumps({"name": "Schema validation fixture", "clauses": [fixture]}))
    with pytest.raises(ValidationError, match="verified_by"):
        load_verified(path)
    rules = tmp_path / "rules.csv"
    export(rules)
    with rules.open(encoding="utf-8") as file:
        rows = list(csv.DictReader(file))
    assert len(rows) == 15
    assert all(not row["Verified_By"] and not row["Official_Citation"] for row in rows)


def test_wrapped_header_and_headerless_table_fragment():
    a = EvidenceRef(document="test.pdf", page=1, box=(40, 400, 560, 700))
    b = EvidenceRef(document="test.pdf", page=2, box=(42, 70, 560, 190))
    headings = [["Alignment", "Segment", "Chainage", "Chainage", "Carriageway"],
                ["", "No", "From", "To", "Width"]]
    first = Block("", [a], headings + [["Main", "S1", "24+000", "24+500", "7.0"]])
    second = Block("", [b], [["Main", "S2", "24+500", "25+000", "7.0"],
                             ["Main", "S3", "25+000", "25+500", "7.0"]])
    records, issues = table_records([first, second], "schedule")
    assert [row.segment_id for row in records] == ["S1", "S2", "S3"]
    assert [row.evidence[0].page for row in records] == [1, 2, 2]
    assert "inferred table continuation" in issues[0]
    unrelated = second.evidence[0].model_copy(update={"page": 3})
    assert len(table_records([first, Block("", [unrelated], second.rows)], "schedule")[0]) == 1


def test_text_layer_stitches_headerless_page_with_correct_evidence():
    output = BytesIO()
    pdf = Canvas(output, pagesize=(792, 500))
    def draw(y, cells):
        for index, value in enumerate(cells):
            pdf.drawString(40 + 118 * index, y, value)
    draw(100, ["alignment", "segment_id", "start_m", "end_m", "carriageway_m"])
    draw(72, ["Main", "S1", "24000", "24500", "7.0"])
    pdf.showPage()
    draw(442, ["Main", "S2", "24500", "25000", "7.2"])
    draw(414, ["Main", "S3", "25000", "25500", "7.2"])
    pdf.save()
    rows, issues = table_records(text_layer_blocks(output.getvalue(), "split.pdf", "schedule"), "schedule")
    assert [(row.segment_id, row.evidence[0].page) for row in rows] == [("S1", 1), ("S2", 2), ("S3", 2)]
    assert len(issues) == 1 and "Page 2" in issues[0]


def test_pilot_roles_journal_warning_exports_and_retention(tmp_path, monkeypatch):
    def no_docling(*args, **kwargs):
        raise ImportError
    monkeypatch.setattr("app.package_routes.docling_blocks", no_docling)
    monkeypatch.setenv("DPR_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("DPR_ENCRYPTED_VOLUME", "1")
    monkeypatch.setenv("DPR_DOCUMENT_RETENTION_DAYS", "30")
    db = tmp_path / "reviews.sqlite3"
    users = tmp_path / "reviews-users.sqlite3"
    package_db = tmp_path / "reviews-packages.sqlite3"
    credentials = {"upload": ["uploader"], "review": ["reviewer", "approver"], "approve": ["approver"]}
    for user, roles in credentials.items():
        create_user(users, user, "test password", roles)
    app = create_app(db_path=db, require_login=True, pilot=True)
    with ExitStack() as stack:
        clients = {user: stack.enter_context(TestClient(app, base_url="https://localhost",
                                                        follow_redirects=False)) for user in credentials}
        for user, client in clients.items():
            assert client.post("/login", data={"username": user, "password": "test password"}).status_code == 303
        uploader, reviewer, approver = (clients[user] for user in credentials)
        assert uploader.post("/package-audit/demo").status_code == 404
        pdf = table_pdf("Schedule", [["alignment", "segment_id", "start_m", "end_m"],
                                     ["Main", "S1", "24000", "24500"]])
        uploaded = uploader.post("/package-audit/upload", data={"name": "Synthetic pilot"},
                                 files={"schedule": ("schedule.pdf", pdf, "application/pdf")})
        assert uploaded.status_code == 303, uploaded.text
        draft_id = uploaded.headers["location"].rsplit("/", 1)[-1]
        assert "Manual verification required" in reviewer.get(uploaded.headers["location"]).text
        run = uploader.post(f"/package-audit/drafts/{draft_id}/audit", data={"include": "schedule"})
        assert run.status_code == 303, run.text
        run_id = run.headers["location"].rsplit("/", 1)[-1]
        url = f"/api/audits/{run_id}"
        review_data = dict(reviewer="Spoofed", decision="confirmed", rationale="Reviewed.")
        assert uploader.post(url + "/review", json=review_data).status_code == 403
        assert reviewer.post(url + "/review", json=review_data).json()["review"]["reviewer"] == "review"
        assert approver.get(url + "/export.pdf").status_code == 409
        assert reviewer.post(url + "/approve", json={"rationale": "Self-approval"}).status_code == 409
        assert approver.post(url + "/approve", json={"rationale": "Checked."}).status_code == 200
        assert b"%PDF-" in approver.get(url + "/export.pdf").content[:8]
        workbook = load_workbook(BytesIO(approver.get(url + "/export.xlsx").content))
        assert any("Manual verification required" in str(value)
                   for row in workbook["Summary"].values for value in row)
        assert reviewer.get(f"/api/drafts/{draft_id}/sources/schedule.pdf").is_success
        with closing(sqlite3.connect(package_db)) as connection, connection:
            events = connection.execute("SELECT action, actor FROM audit_events ORDER BY id").fetchall()
            assert events == [("package_review", "review"), ("package_approval", "approve"),
                              ("report_export", "approve"), ("report_export", "approve")]
            with pytest.raises(sqlite3.IntegrityError, match="append-only"):
                connection.execute("DELETE FROM audit_events")
            connection.execute("UPDATE package_drafts SET created_at = '2000-01-01' WHERE id = ?", (draft_id,))
        assert reviewer.get(f"/api/drafts/{draft_id}/sources/schedule.pdf").status_code == 404
        assert drafts.purge_expired(package_db) == 1
        assert reviewer.get(url).json()["approval"]["approver"] == "approve"
    dest = tmp_path.parent / f"{tmp_path.name}-backup"
    snapshot = backup(tmp_path, dest)
    assert len(json.loads((snapshot / "manifest.json").read_text())["sha256"]) == 3
    from app.package_workflow import PackageWorkflow
    restored_directory = restore(snapshot, tmp_path / "restored")
    restored = PackageWorkflow(restored_directory / package_db.name).get(run_id)
    assert restored["approval"]["approver"] == "approve"
    assert restored["review"]["reviewer"] == "review"
    with pytest.raises(ValueError, match="new directory"):
        restore(snapshot, restored_directory)
    (snapshot / package_db.name).write_bytes(b"corrupted for the restore test")
    invalid = tmp_path / "invalid-restore"
    with pytest.raises(ValueError, match="checksum"):
        restore(snapshot, invalid)
    assert not invalid.exists()
