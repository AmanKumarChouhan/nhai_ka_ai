import pypdfium2 as pdfium
import pytest

from app.ingestion import table_records
from app.text_tables import text_layer_blocks
from pdfs import SCHEDULE_COLUMNS, SCHEDULE_ROWS, drawing_pdf, table_pdf


def read(data, kind="schedule"):
    return table_records(text_layer_blocks(data, "schedule.pdf", kind), kind)


def test_reads_a_ruled_table_with_row_evidence():
    data = table_pdf([SCHEDULE_COLUMNS, *SCHEDULE_ROWS], after=["Prepared for review."])
    records, issues = read(data)
    assert issues == []
    assert [(row.segment_id, row.start_m, row.end_m, str(row.carriageway_m)) for row in records] == [
        ("S1", 24000, 25000, "7.0"), ("S2", 25000, 26000, "7.0")]
    ref = records[1].evidence[0]
    assert ref.page == 1 and ref.text == "Main | S2 | 25+000 | 26+000 | 7.0 | 1.5"
    # The recorded box holds the row it claims to hold.
    with pdfium.PdfDocument(data) as document:
        page = document[0]
        left, top, right, bottom = ref.box
        found = page.get_textpage().get_text_bounded(left, page.get_height() - bottom, right, page.get_height() - top)
    assert found.split() == ["Main", "S2", "25+000", "26+000", "7.0", "1.5"]


def test_common_header_wording_maps_to_the_input_columns():
    header = ["Alignment", "Segment No", "Chainage From", "Chainage To", "Carriageway Width", "Shoulder Width"]
    records, issues = read(table_pdf([header, *SCHEDULE_ROWS]))
    assert issues == [] and len(records) == 2


@pytest.mark.parametrize("header", [
    ["Alignment", "Segment\nNo", "Chainage\nFrom", "Chainage\nTo", "Carriageway\nWidth", "Shoulder\nWidth"],
    ["Alignment", "Segment No", "Chainage From", "Chainage To", "Carriageway\nWidth", "Shoulder Width"],
])
def test_reads_wrapped_headers_and_keeps_row_evidence(header):
    records, issues = read(table_pdf([header, SCHEDULE_ROWS[0], header, SCHEDULE_ROWS[1]]))
    assert issues == []
    assert [(row.segment_id, row.start_m, row.end_m, str(row.carriageway_m), str(row.shoulder_m))
            for row in records] == [("S1", 24000, 25000, "7.0", "1.5"), ("S2", 25000, 26000, "7.0", "1.5")]
    for record, values in zip(records, SCHEDULE_ROWS, strict=True):
        source = record.evidence[0]
        assert source.page == 1 and source.box and source.text == " | ".join(values)


def test_a_blank_cell_stays_in_its_own_column():
    rows = [SCHEDULE_COLUMNS, ["Main", "S1", "24+000", "25+000", "", "1.5"]]
    records, issues = read(table_pdf(rows))
    assert issues == []
    assert records[0].carriageway_m is None and str(records[0].shoulder_m) == "1.5"


def test_a_row_missing_a_required_cell_is_reported_not_guessed():
    rows = [SCHEDULE_COLUMNS, ["Main", "", "24+000", "25+000", "7.0", "1.5"], SCHEDULE_ROWS[1]]
    records, issues = read(table_pdf(rows))
    assert [row.segment_id for row in records] == ["S2"]
    assert issues == ["Table row 1 has invalid or missing fields: segment_id."]


def test_pages_without_a_matching_table_yield_nothing():
    assert read(drawing_pdf(["CH. 24+500", "CARRIAGEWAY WIDTH 7500 mm"])) == ([], [])
    assert read(table_pdf([["item", "remark"], ["1", "none"]])) == ([], [])


def test_rotated_pages_are_read_without_a_box():
    records, issues = read(table_pdf([SCHEDULE_COLUMNS, *SCHEDULE_ROWS], rotation=90))
    assert issues == [] and len(records) == 2
    assert all(ref.box is None for row in records for ref in row.evidence)
