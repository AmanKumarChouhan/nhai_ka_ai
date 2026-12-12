"""The paved-width fallback compares equivalent measurements with source pages."""

from io import BytesIO

from fastapi.testclient import TestClient
import pytest
from reportlab.pdfgen import canvas

from app.main import create_app
from pdfs import drawing_pdf
from test_upload_and_export import BASE_URL, audit, no_docling, upload


def cross_section(width, route, location):
    output = BytesIO()
    pdf = canvas.Canvas(output, pagesize=(792, 500))
    pdf.drawString(20, 470, "TCS-1")
    pdf.drawString(20, 450, route)
    pdf.drawString(20, 430, "4-Lane Carriageway with NJCB in Median and Embankment Height <3.0m (Widening)")
    for x, label, dimension in zip(
        (90, 215, 340, 450, 575, 700),
        ("PAVED SHOULDER", "CARRIGEWAY", "SHY", "SHY", "CARRIGEWAY", "PAVED SHOULDER"),
        ("1500", width, "500", "500", "7000", "1500"),
        strict=True,
    ):
        pdf.drawCentredString(x, 380, dimension)
        pdf.drawCentredString(x, 364, label)
    pdf.drawString(20, 210, "TCS LOCATION:")
    pdf.drawString(20, 190, "Sr. No. Chainage Length")
    pdf.drawString(20, 170, location)
    pdf.save()
    return output.getvalue()


@pytest.mark.parametrize(("dimension", "route", "location", "expected"), [
    ("7000", "NH-123", "1 10+100 10+250 150", "pass"),
    ("7500", "NH-123", "1 10+100 10+250 150", "fail"),
    ("", "NH-123", "1 10+100 10+250 150", "inconclusive"),
    ("7000", "NH-321", "1 10+100 10+250 150", "inconclusive"),
    ("7000", "NH-123", "1 10+100 10+300 200", "inconclusive"),
    ("7000", "NH-123", "", "inconclusive"),
])
def test_upload_compares_tcs_paved_width(tmp_path, monkeypatch, dimension, route, location, expected):
    monkeypatch.setattr("app.package_routes.docling_blocks", no_docling)
    schedule = drawing_pdf(
        ["NH-123", "Four-Laning with paved shoulders from Design Ch. 10+000 to Ch. 20+000 km shall",
         "be undertaken. The paved carriageway shall be 18.0 metre for Four Laning (including",
         "paved shoulder and kerb shyness/edge strip)."],
        ["NH-123", "1 10+100 10+250 150 TCS-1",
         "Four-Lane Carriageway with NJCB in Median and Embankment < 3m (Widening)"],
    )
    files = {"schedule": schedule, "drawing": cross_section(dimension, route, location)}
    with TestClient(create_app(db_path=tmp_path / "review.db"), base_url=BASE_URL) as client:
        draft_url = upload(client, files).headers["location"]
        draft = client.get("/api/drafts/" + draft_url.rsplit("/", 1)[1]).json()["documents"]
        schedule_row, = draft["schedule"]["rows"]
        assert schedule_row["paved_width_m"] == "18.0" and schedule_row["carriageway_m"] is None
        assert [ref["page"] for ref in schedule_row["evidence"]] == [2, 1]
        assert draft["schedule"]["verified"] is False
        run_url = audit(client, draft_url, list(files)).headers["location"]
        report = client.get("/api/audits/" + run_url.rsplit("/", 1)[1]).json()

    width, = [item for item in report["findings"] if item["rule_id"] == "DPR-06"]
    assert width["status"] == expected
    if expected == "inconclusive":
        assert draft["drawing"]["rows"] == []
    else:
        drawing_row, = draft["drawing"]["rows"]
        assert drawing_row["evidence"][1]["text"] == location
        assert drawing_row["evidence"][0]["page"] == 1 and draft["drawing"]["verified"] is False
        assert "Total paved width (m): 18.0 versus " in width["message"]
