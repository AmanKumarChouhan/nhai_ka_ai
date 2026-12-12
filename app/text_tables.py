"""Read simple tables from the text layer of a PDF when Docling is not installed.

This covers born-digital tables with separated columns and headers on one or two
lines, and can propose aligned rows from the next page. It does not read scans.
Rows from this reader always require manual verification.
"""

from contextlib import closing
from dataclasses import dataclass

import pypdfium2 as pdfium
from pypdfium2 import raw as pdfium_raw

from app.drawing_notes import PDFIUM
from app.ingestion import RECORD_TYPES, Block, Kind, _header
from app.package_models import EvidenceRef

ADAPTER = "text layer"
MAX_PAGES = 400


@dataclass
class Cell:
    text: str
    left: float
    right: float


@dataclass
class Line:
    cells: list[Cell]
    bottom: float
    top: float


def _lines(text_page) -> list[Line]:
    """Group the page's characters into lines, and each line into cells split at wide gaps."""
    glyphs = []
    for index in range(text_page.count_chars()):
        char = chr(pdfium_raw.FPDFText_GetUnicode(text_page, index))
        left, bottom, right, top = text_page.get_charbox(index, loose=True)
        if not char.isspace() and char.isprintable() and right > left and top > bottom:
            glyphs.append((char, left, bottom, right, top))
    rows: list[list[tuple]] = []
    for glyph in sorted(glyphs, key=lambda item: -item[2]):
        height = glyph[4] - glyph[2]
        if rows and abs(rows[-1][0][2] - glyph[2]) <= .3 * height:
            rows[-1].append(glyph)
        else:
            rows.append([glyph])
    lines = []
    for row in rows:
        row.sort(key=lambda item: item[1])
        cells = [Cell(row[0][0], row[0][1], row[0][3])]
        for char, left, bottom, right, top in row[1:]:
            cell, gap, height = cells[-1], left - cells[-1].right, top - bottom
            if gap > .9 * height:
                cells.append(Cell(char, left, right))
            else:
                cell.text += (" " if gap > .15 * height else "") + char
                cell.right = max(cell.right, right)
        lines.append(Line(cells, min(item[2] for item in row), max(item[4] for item in row)))
    return lines


def _place(cells: list[Cell], header: list[Cell]) -> list[str]:
    """Put each cell under the header it overlaps most, so a blank cell stays blank."""
    if len(cells) == len(header):
        return [cell.text for cell in cells]
    row = [""] * len(header)
    for cell in cells:
        def distance(column: int) -> tuple[float, float]:
            head = header[column]
            overlap = min(cell.right, head.right) - max(cell.left, head.left)
            return (-overlap, abs((cell.left + cell.right) - (head.left + head.right)))
        column = min(range(len(header)), key=distance)
        row[column] = f"{row[column]} {cell.text}".strip()
    return row


def _wrapped_header(upper: Line, lower: Line, fields: set[str], required: set[str]) -> Line | None:
    # Wrapped text should be within one line of the text above it.
    if upper.bottom - lower.top > min(upper.top - upper.bottom, lower.top - lower.bottom):
        return None
    cells = []
    top = iter(upper.cells)
    bottom = iter(lower.cells)
    top_cell, bottom_cell = next(top, None), next(bottom, None)
    joined = False
    while top_cell or bottom_cell:
        if bottom_cell is None or (top_cell and top_cell.right <= bottom_cell.left):
            cell, top_cell = top_cell, next(top, None)
        elif top_cell is None or bottom_cell.right <= top_cell.left:
            cell, bottom_cell = bottom_cell, next(bottom, None)
        else:
            # The horizontal spans overlap, so read this column top to bottom.
            cell = Cell(f"{top_cell.text} {bottom_cell.text}",
                        min(top_cell.left, bottom_cell.left), max(top_cell.right, bottom_cell.right))
            top_cell, bottom_cell = next(top, None), next(bottom, None)
            joined = True
        if _header(cell.text) not in fields or (cells and cells[-1].right > cell.left):
            return None
        cells.append(cell)
    if joined and len(cells) > 1 and required <= {_header(cell.text) for cell in cells}:
        return Line(cells, lower.bottom, upper.top)
    return None


def text_layer_blocks(data: bytes, name: str, kind: Kind) -> list[Block]:
    model = RECORD_TYPES[kind]
    fields = set(model.model_fields) - {"evidence"}
    required = {field for field, info in model.model_fields.items()
                if field != "evidence" and info.is_required()}
    blocks = []
    prior = None
    with PDFIUM, pdfium.PdfDocument(data) as document:
        for number in range(1, min(len(document), MAX_PAGES) + 1):
            with closing(document[number - 1]) as page, closing(page.get_textpage()) as text_page:
                # Boxes are only trusted on unrotated pages.
                height = page.get_height() if page.get_rotation() == 0 else None
                raw_lines = iter(_lines(text_page))
                lines = []
                line = next(raw_lines, None)
                while line is not None:
                    following = next(raw_lines, None)
                    header = _wrapped_header(line, following, fields, required) if following else None
                    lines.append(header or line)
                    line = next(raw_lines, None) if header else following

            def reference(line: Line, text: str) -> EvidenceRef:
                box = None
                if height:
                    box = (max(0.0, line.cells[0].left), max(0.0, height - line.top),
                           line.cells[-1].right, height - line.bottom)
                    box = box if box[0] < box[2] and box[1] < box[3] else None
                return EvidenceRef(document=name, page=number, box=box, text=text[:8000])

            def is_header(line: Line) -> bool:
                return len(line.cells) > 1 and required <= {_header(cell.text) for cell in line.cells}

            index = 0
            # Carry the last page's column positions only to tightly aligned data near the top.
            inherited = prior
            prior = None
            while index < len(lines):
                head = lines[index]
                continuation = False
                if not is_header(head):
                    if (inherited is None or index > 3 or height is None
                            or height - head.top > 200):
                        index += 1
                        continue
                    columns = inherited.cells
                    if (len(head.cells) != len(columns)
                            or any(abs(cell.left - column.left) > 15 for cell, column in zip(head.cells, columns))
                            or not any(any(char.isdigit() for char in cell.text) for cell in head.cells)):
                        index += 1
                        continue
                    continuation = True
                    head, reference_line = inherited, lines[index]
                    inherited = None
                else:
                    reference_line = head
                    inherited = None
                    index += 1
                rows = [[cell.text for cell in head.cells]]
                evidence = [reference_line]
                previous, pitch = (None if continuation else head), None
                while index < len(lines) and not is_header(lines[index]):
                    line = lines[index]
                    if continuation and (len(line.cells) != len(head.cells)
                                         or any(abs(cell.left - column.left) > 15
                                                for cell, column in zip(line.cells, head.cells))):
                        break
                    step = previous.bottom - line.bottom if previous else None
                    # A gap much wider than the first row's marks the end of the table.
                    if pitch is not None and step is not None and step > 2.5 * pitch:
                        break
                    pitch = pitch or step
                    rows.append(_place(line.cells, head.cells))
                    evidence.append(line)
                    previous = line
                    index += 1
                texts = [" | ".join(row) for row in rows]
                refs = [[reference(line, text)] for line, text in zip(evidence, texts)]
                blocks.append(Block("\n".join(texts), [refs[0][0]], rows, refs, continuation))
                if len(rows) > 1 and index == len(lines) and height and evidence[-1].bottom <= 0.35 * height:
                    prior = head
    return blocks
