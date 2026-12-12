"""Read total paved width from the TCS-1 widening layout used in the pilot sample."""

from contextlib import closing
import re

import pypdfium2 as pdfium

from app.drawing_notes import PDFIUM, _box, _metres
from app.package_models import EvidenceRef, Segment, parse_chainage
from app.text_tables import MAX_PAGES

ADAPTER = "TCS-1 paved width"
HIGHWAY = re.compile(r"\bNH[ -]+(\d{1,4}[A-Z]?)\b", re.IGNORECASE)
STATION = r"\d{1,4}\+\d{3}"
REQUIREMENT = re.compile(
    rf"\bFour[- ]Laning with paved shoulders from Design Ch\.\s*({STATION})\s+to Ch\.\s*({STATION})"
    r"\s+km shall\s+be undertaken\.\s+The paved carriageway shall be (\d{1,3}(?:\.\d{1,6})?)"
    r"\s+metres? for Four Lann?ing\s*\(including\s+paved shoulder and kerb shyness/edge strip\)",
    re.IGNORECASE,
)
WIDENING = (r"(?:Four|4)-Lane Carriageway with NJCB in\s+Median and Embankment\s+"
            r"(?:Height\s*)?[<≤]\s*3(?:\.0)?\s*m\s*\(Widening\)")
LOCATION = re.compile(
    rf"(?m)^\s*\d{{1,4}}[ \t]+({STATION})[ \t]+({STATION})[ \t]+(\d{{1,6}})[ \t]+"
    rf"TCS-1\s+{WIDENING}", re.IGNORECASE,
)
SHEET = re.compile(r"(?m)^\s*TCS-1\b(?![ \t]*\()", re.IGNORECASE)
DRAWING_TITLE = re.compile(WIDENING, re.IGNORECASE)
LABELS = re.compile(r"\b(?:PAVED\s+SHOULDER|CARRI(?:A)?GEWAY|SHY)\b", re.IGNORECASE)
DIMENSIONS = re.compile(r"(?<![\w.+-])\d{3,5}(?![\w.+-])")
EXPECTED_LABELS = ("shoulder", "carriageway", "shy", "shy", "carriageway", "shoulder")


def _reference(name, number, text_page, content, match, height):
    box = _box(text_page, content, *match.span(), height) if height else None
    return EvidenceRef(document=name, page=number, box=box, text=" ".join(match[0].split()))


def schedule_segments(data: bytes, name: str) -> list[Segment]:
    requirements = []
    locations = []
    with PDFIUM, pdfium.PdfDocument(data) as document:
        for index in range(min(len(document), MAX_PAGES)):
            with closing(document[index]) as page, closing(page.get_textpage()) as text_page:
                content = text_page.get_text_range()
                highways = {f"NH-{match[1].upper()}" for match in HIGHWAY.finditer(content)}
                if len(highways) != 1:
                    continue
                highway = highways.pop()
                height = page.get_height() if page.get_rotation() == 0 else None
                for match in REQUIREMENT.finditer(content):
                    start, end = map(parse_chainage, match.group(1, 2))
                    requirements.append((highway, start, end, _metres(match[3], "m"),
                                         _reference(name, index + 1, text_page, content, match, height)))
                for match in LOCATION.finditer(content):
                    start, end = map(parse_chainage, match.group(1, 2))
                    if end - start == int(match[3]) and start < end:
                        locations.append((highway, match[1], match[2], start, end,
                                          _reference(name, index + 1, text_page, content, match, height)))

    rows = []
    for highway, first, last, start, end, location_ref in locations:
        applicable = [(width, source) for route, low, high, width, source in requirements
                      if route == highway and low <= start < end <= high]
        if len(applicable) == 1:
            width, source = applicable[0]
            rows.append(Segment(alignment=highway, segment_id=f"{first} to {last}", start_m=start, end_m=end,
                                paved_width_m=width, evidence=[location_ref, source]))
    return rows


def _drawing_measurements(page, text_page, content):
    """Associate dimension text with the label directly beneath it in display coordinates."""
    rotation = page.get_rotation()
    if rotation not in (0, 270):
        return []

    def positioned(pattern):
        for match in pattern.finditer(content):
            height = page.get_width() if rotation == 270 else page.get_height()
            box = _box(text_page, content, *match.span(), height)
            if box:
                left, top, right, bottom = box
                if rotation == 270:
                    box = (top, page.get_height() - right, bottom, page.get_height() - left)
                yield match[0], box

    numbers = list(positioned(DIMENSIONS))
    measurements = []
    for label, (left, top, right, _) in positioned(LABELS):
        aligned = [(value, box) for value, box in numbers
                   if left <= (box[0] + box[2]) / 2 <= right
                   and 0 <= top - box[3] <= 2.5 * (box[3] - box[1])]
        if len(aligned) == 1:
            value, box = aligned[0]
            field = "shoulder" if label.casefold().startswith("paved") else (
                "shy" if label.casefold() == "shy" else "carriageway")
            measurements.append((box[0], field, value))

    ordered = sorted(measurements)
    if tuple(field for _, field, _ in ordered) != EXPECTED_LABELS:
        return []
    return [value for _, _, value in ordered]


def _location_rows(content):
    """Read numbered start/end/length rows only inside an identified TCS location table."""
    table = re.search(r"(?im)^\s*TCS LOCATION\s*:\s*(?:TCS-1\s+)?"
                      r"Sr\.?\s*No\.?\s+Chainage\s+Length[ \t]*\r?$", content)
    if not table:
        return {}
    locations = {}
    for line in content[table.end():].strip().splitlines():
        row = re.fullmatch(rf"\s*\d+\s+({STATION})\s+({STATION})\s+(\d+)\s*", line)
        if not row:
            break
        bounds = tuple(map(parse_chainage, row.group(1, 2)))
        if 0 < bounds[1] - bounds[0] == int(row[3]):
            locations[bounds] = line.strip()
    return locations


def drawing_segments(data: bytes, name: str, schedule: list[Segment]) -> tuple[list[Segment], list[str]]:
    sheets = {}
    with PDFIUM, pdfium.PdfDocument(data) as document:
        for index in range(min(len(document), MAX_PAGES)):
            with closing(document[index]) as page, closing(page.get_textpage()) as text_page:
                content = text_page.get_text_range()
                if not (SHEET.search(content) and DRAWING_TITLE.search(content)):
                    continue
                routes = {f"NH-{match[1].upper()}" for match in HIGHWAY.finditer(content)}
                if len(routes) == 1:
                    dimensions = _drawing_measurements(page, text_page, content)
                    sheets.setdefault(routes.pop(), []).append((index + 1, dimensions, _location_rows(content)))

    rows = []
    issues = set()
    for segment in schedule:
        matches = sheets.get(segment.alignment, [])
        if len(matches) != 1 or not matches[0][1]:
            continue
        page, dimensions, locations = matches[0]
        left = " + ".join(dimensions[:3])
        right = " + ".join(dimensions[3:])
        width = _metres(str(sum(map(int, dimensions))), "mm")
        location = locations.get((segment.start_m, segment.end_m))
        if location is None:
            issues.add(f"Page {page}: TCS-1 template width {width} m. Only segments with a readable "
                       "matching start and end in the drawing location table can be verified.")
            continue
        source = EvidenceRef(document=name, page=page,
                             text=f"TCS-1 paved width: ({left}) + ({right}) mm = {width} m.")
        rows.append(Segment(alignment=segment.alignment, segment_id=segment.segment_id, paved_width_m=width,
                            start_m=segment.start_m, end_m=segment.end_m, evidence=[
                                source, EvidenceRef(document=name, page=page, text=location)]))
    return rows, sorted(issues)
