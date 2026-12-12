"""Run the synthetic seven-document audit against live local extraction services."""

import json
import os
from collections import Counter
from contextlib import closing
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from time import monotonic, sleep, time_ns

import pypdfium2 as pdfium
from fastapi.testclient import TestClient
from PIL import ImageDraw
from reportlab.lib import colors
from reportlab.pdfgen import canvas
from reportlab.platypus import Table, TableStyle

from app.ingestion import RECORD_TYPES
from app.main import create_app
from app.package_models import AuditPackage
from app.ragflow import connect
from app.rules import RULES, validate_package

ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "app/demo"


def synthetic_pdf(kind, rows):
    output = BytesIO()
    page_width, page_height = 792, 500
    pdf = canvas.Canvas(output, pagesize=(page_width, page_height), invariant=True)
    title = f"Synthetic DPR {kind.replace('_', ' ')}"
    pdf.setTitle(title)
    pdf.setFont("Helvetica-Bold", 20)
    pdf.drawString(36, 448, title)
    columns = [field for field in RECORD_TYPES[kind].model_fields if field != "evidence"]

    if kind == "drawing":
        pdf.setFont("Helvetica", 12)
        for index, row in enumerate(rows):
            line = "; ".join(f"{key}: {row[key]}" for key in columns if row.get(key) is not None)
            pdf.drawString(36, 382 - 50 * index, line)
    else:
        # Keep missing values visible because some PDF parsers discard empty cells.
        values = [[str(row[key]) if row.get(key) is not None else "-" for key in columns] for row in rows]
        table = Table([columns, *values], colWidths=[720 / len(columns)] * len(columns), rowHeights=34)
        table.setStyle(TableStyle([
            ("GRID", (0, 0), (-1, -1), 1, colors.black),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, -1), 11),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ]))
        if kind == "schedule":
            table.setStyle(TableStyle([("FONTNAME", (0, 1), (-1, -1), "Helvetica-Bold"),
                                       ("FONTSIZE", (0, 1), (-1, -1), 14)]))
        _, height = table.wrapOn(pdf, page_width, page_height)
        table.drawOn(pdf, 36, 407 - height)
    pdf.save()
    data = output.getvalue()
    if kind != "schedule":
        return data

    # DeepDoc must supply evidence for a scanned schedule with no embedded text.
    with pdfium.PdfDocument(data) as document:
        with closing(document[0]) as page, closing(page.render(scale=3)) as bitmap:
            scan = BytesIO()
            bitmap.to_pil().convert("RGB").save(scan, "PDF", resolution=216)
            return scan.getvalue()


def ragflow_data(response):
    response.raise_for_status()
    payload = response.json()
    if payload.get("code") != 0:
        raise RuntimeError(f"RAGFlow {response.request.method} {response.request.url.path}: {payload.get('message')}")
    return payload.get("data")


def parse_schedule(client, dataset, file_name, pdf):
    documents = f"/api/v1/datasets/{dataset}/documents"
    uploaded = ragflow_data(client.post(documents, files={"file": (file_name, pdf, "application/pdf")}))
    document_id = uploaded[0]["id"]
    ragflow_data(client.post(f"/api/v1/datasets/{dataset}/chunks", json={"document_ids": [document_id]}))
    deadline = monotonic() + 600
    while monotonic() < deadline:
        result = ragflow_data(client.get(documents, params={"id": document_id}))
        (document,) = result["docs"]
        status = document.get("ingestion_status", document.get("run"))
        if status in {"COMPLETED", "DONE", "3", 3}:
            return document_id
        if status in {"FAILED", "FAIL", "CANCELED", "CANCELLED", "CANCEL", "4", "2", 4, 2}:
            raise RuntimeError(f"RAGFlow parsing stopped: {document.get('progress_msg')}")
        sleep(3)
    raise TimeoutError(f"RAGFlow did not finish parsing {document_id}")


def verify_rows(kind, actual, expected):
    schema = RECORD_TYPES[kind]
    got = Counter(tuple(schema.model_validate(row).model_dump(exclude={"evidence"}).items()) for row in actual)
    want = Counter(tuple(schema.model_validate(row).model_dump(exclude={"evidence"}).items()) for row in expected)
    assert got == want, f"{kind}: parsed rows differ; missing={want - got}, extra={got - want}"
    assert all(any(ref.get("box") for ref in row["evidence"]) for row in actual), kind


def highlight(pdf, ref, path):
    scale = 2
    with pdfium.PdfDocument(pdf) as document:
        with closing(document[ref["page"] - 1]) as page, closing(page.render(scale=scale)) as bitmap:
            image = bitmap.to_pil().convert("RGB")
            left, top, right, bottom = [round(value * scale) for value in ref["box"]]
            assert 0 <= left < right <= image.width and 0 <= top < bottom <= image.height, ref
            draw = ImageDraw.Draw(image, "RGBA")
            draw.rectangle((left, top, right, bottom), fill=(255, 217, 20, 85), outline=(201, 107, 0), width=3)
            image.save(path)


def main():
    from app.regulations import Corpus

    corpus = Corpus.model_validate_json((DEMO / "corpus.json").read_bytes())
    settings = ("DPR_OLLAMA_MODEL", "DPR_RAGFLOW_URL", "DPR_RAGFLOW_TOKEN", "DPR_RAGFLOW_DATASET")
    missing = [key for key in settings if not os.environ.get(key)]
    if missing:
        raise SystemExit(f"Set {', '.join(missing)} before running the live audit.")

    expected = json.loads((DEMO / "package.json").read_bytes())
    output = ROOT / "data/live/runs"
    output.mkdir(parents=True, exist_ok=True)
    pdfs = {kind: synthetic_pdf(kind, expected[kind]) for kind in RECORD_TYPES}
    dataset = os.environ["DPR_RAGFLOW_DATASET"]
    schedule = pdfs["schedule"]
    print("Parsing scanned schedule in RAGFlow", flush=True)
    with connect(os.environ["DPR_RAGFLOW_URL"], os.environ["DPR_RAGFLOW_TOKEN"]) as ragflow:
        name = f"synthetic-schedule-{sha256(schedule).hexdigest()[:10]}-{time_ns()}.pdf"
        ragflow_id = parse_schedule(ragflow, dataset, name, schedule)

    package = {key: value for key, value in expected.items() if key not in RECORD_TYPES}
    db = output / "reviews.sqlite3"
    with TestClient(create_app(db_path=db, demo_corpus=corpus), base_url="http://localhost") as client:
        for kind, pdf in pdfs.items():
            form = {}
            adapter = "docling"
            if kind == "schedule":
                adapter = "deepdoc"
                form["ragflow_document"] = ragflow_id
            if kind == "drawing":
                adapter = "langextract"
                form["use_langextract"] = "true"
            response = client.post(f"/api/extract/{kind}", data=form,
                                   files={"pdf": (f"{kind}.pdf", pdf, "application/pdf")})
            assert response.is_success, response.text
            extraction = response.json()
            assert adapter in extraction["adapters"], extraction
            assert not extraction["issues"], extraction["issues"]
            rows = extraction["candidate_rows"]
            # Verify synthetic values before promoting the model's draft into the package.
            verify_rows(kind, rows, expected[kind])
            package[kind] = rows
            print(f"{kind}: {len(rows)} rows via {adapter}", flush=True)

        response = client.post("/api/audits", json=package)
        assert response.status_code == 201, response.text
        report = response.json()
        expected_findings = validate_package(AuditPackage.model_validate(expected))
        assert Counter((f["rule_id"], tuple(f["key"]), f["status"]) for f in report["findings"]) == Counter(
            (f.rule_id, f.key, f.status) for f in expected_findings
        )
        failures = {f["rule_id"] for f in report["findings"] if f["status"] == "fail"}
        assert failures == {rule.id for rule in RULES}
        assert report["regulatory_context"]["DPR-06"][0]["version"] == "2"
        assert report["status"] == "pending_review"

    run_id = report["id"]
    run = output / run_id
    run.mkdir()
    width = next(f for f in report["findings"] if f["rule_id"] == "DPR-06" and f["status"] == "fail")
    for kind in ("schedule", "drawing"):
        ref = next(f for f in width["evidence"] if f["document"].startswith(f"{kind}.pdf · ") and f["box"])
        highlight(pdfs[kind], ref, run / f"{kind}-highlight.png")

    review = {"reviewer": "Synthetic DPR reviewer", "decision": "confirmed",
              "rationale": "Compared the scanned schedule and drawing against the synthetic source values."}
    with TestClient(create_app(db_path=db), base_url="http://localhost") as client:
        response = client.post(f"/api/audits/{run_id}/review", json=review)
        assert response.is_success, response.text
        assert client.post(f"/api/audits/{run_id}/review", json=review).status_code == 409
        saved = client.get(f"/api/audits/{run_id}").json()
        assert saved["status"] == "confirmed" and saved["review"]["recorded_at"]
        assert all(saved["review"][key] == value for key, value in review.items())
        page = client.get(f"/package-audit/{run_id}")
        assert page.is_success and "Carriageway width mismatch" in page.text and review["reviewer"] in page.text
    (run / "report.json").write_text(json.dumps(saved, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"{len(failures)} rules verified, decision saved, report and highlights written to {run}")


if __name__ == "__main__":
    main()
