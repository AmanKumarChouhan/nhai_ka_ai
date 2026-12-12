"""PDF and Excel exports of a saved package audit report."""

from collections import Counter
from io import BytesIO
from xml.sax.saxutils import escape

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from app.review import DECISION_LABELS
from app.rules import RULES

STATUSES = ("pass", "fail", "inconclusive", "not_applicable")
STATUS_LABELS = {"pass": "Pass", "fail": "Fail", "inconclusive": "Inconclusive",
                 "not_applicable": "Not applicable"}
STATUS_COLORS = {"fail": "F8D7DA", "inconclusive": "FFF3CD", "pass": "D9EAD3"}
TITLES = {rule.id: rule.title for rule in RULES}
# Keeps a pasted table from swamping the PDF. The Excel export carries the full text.
PDF_SOURCE_TEXT = 300


def review_status(report: dict) -> str:
    return DECISION_LABELS.get(report["status"], "Pending review")


def details(report: dict, generated_at: str) -> list[tuple[str, str]]:
    review = report.get("review") or {}
    approval = report.get("approval") or {}
    extraction = []
    for kind, item in report.get("extraction", {}).items():
        score = item["score"]
        confidence = f"Heuristic confidence {score:.0%}." if score is not None else "Confidence unavailable."
        status = "Included." if item["included"] else "Excluded."
        warning = " Manual verification required." if item["manual_verification_required"] else ""
        extraction.append((f"Extraction: {kind}", f"{confidence}{warning} {status}"))
    return [
        ("Package", report["package"]),
        ("Audit run", report["id"]),
        ("Ruleset", report["ruleset"]),
        ("Review status", review_status(report)),
        ("Reviewer", review.get("reviewer") or "None recorded"),
        ("Decision recorded", review.get("recorded_at") or "None recorded"),
        ("Rationale", review.get("rationale") or "None recorded"),
        ("Approved by", approval.get("approver") or "None recorded"),
        ("Approval recorded", approval.get("recorded_at") or "None recorded"),
        ("Approval rationale", approval.get("rationale") or "None recorded"),
        ("Applicable on", report.get("applicable_on") or "Not supplied"),
        ("Regulatory scope", report.get("regulatory_scope") or "Not supplied"),
        ("Clause corpus", report.get("corpus") or "None configured"),
        ("Report generated", generated_at),
        *extraction,
    ]


def rule_counts(report: dict) -> list[tuple[str, str, Counter]]:
    counts = {rule.id: Counter() for rule in RULES}
    for finding in report["findings"]:
        counts.setdefault(finding["rule_id"], Counter())[finding["status"]] += 1
    return [(rule_id, TITLES.get(rule_id, rule_id), count) for rule_id, count in counts.items()]


def key_text(finding: dict) -> str:
    return " / ".join(finding["key"])


def box_text(ref: dict) -> str:
    return ", ".join(f"{value:g}" for value in ref["box"]) if ref.get("box") else ""


# --- Excel ------------------------------------------------------------------------------


def _sheet(book: Workbook, title: str, header: list[str], widths: list[int]):
    sheet = book.create_sheet(title)
    sheet.append(header)
    for cell in sheet[1]:
        cell.font = Font(bold=True)
        cell.fill = PatternFill("solid", fgColor="DCE6EC")
    for index, width in enumerate(widths, start=1):
        sheet.column_dimensions[get_column_letter(index)].width = width
    sheet.freeze_panes = "A2"
    return sheet


def _row(sheet, values: list) -> int:
    """Append a row, storing every string as text so source content is never run as a formula."""
    row = sheet.max_row + 1
    for column, value in enumerate(values, start=1):
        cell = sheet.cell(row=row, column=column)
        if isinstance(value, str):
            cell.value = ILLEGAL_CHARACTERS_RE.sub(" ", value)
            cell.data_type = "s"
            cell.alignment = Alignment(wrap_text=True, vertical="top")
        else:
            cell.value = value
    return row


def export_xlsx(report: dict, generated_at: str) -> bytes:
    book = Workbook()
    book.remove(book.active)

    summary = _sheet(book, "Summary", ["Item", "Value"], [22, 70])
    for label, value in details(report, generated_at):
        _row(summary, [label, value])
    _row(summary, ["", ""])
    header = _row(summary, ["Rule", "Title", *(STATUS_LABELS[s] for s in STATUSES)])
    for cell in summary[header]:
        cell.font = Font(bold=True)
    for index in range(3, 3 + len(STATUSES)):
        summary.column_dimensions[get_column_letter(index)].width = 15
    for rule_id, title, count in rule_counts(report):
        _row(summary, [rule_id, title, *(count[s] for s in STATUSES)])

    findings = _sheet(book, "Findings", ["Finding", "Rule", "Title", "Key", "Status", "Message",
                                         "Evidence references"], [9, 10, 32, 34, 15, 80, 12])
    evidence = _sheet(book, "Evidence", ["Finding", "Rule", "Key", "Document", "Page",
                                         "Box (left, top, right, bottom in points)", "Source text"],
                      [9, 10, 34, 44, 7, 30, 90])
    for number, finding in enumerate(report["findings"], start=1):
        row = _row(findings, [number, finding["rule_id"], TITLES.get(finding["rule_id"], ""),
                              key_text(finding), STATUS_LABELS[finding["status"]], finding["message"],
                              len(finding["evidence"])])
        if finding["status"] in STATUS_COLORS:
            findings.cell(row=row, column=5).fill = PatternFill(
                "solid", fgColor=STATUS_COLORS[finding["status"]])
        for ref in finding["evidence"]:
            _row(evidence, [number, finding["rule_id"], key_text(finding), ref["document"],
                            ref.get("page"), box_text(ref), ref.get("text") or ""])
    findings.auto_filter.ref = findings.dimensions

    context = _sheet(book, "Regulatory context", ["Rule", "Clause", "Version", "Title",
                                                  "Effective from", "Quote", "Source document", "Page"],
                     [10, 18, 9, 40, 14, 90, 40, 7])
    for rule_id, citations in report.get("regulatory_context", {}).items():
        for item in citations:
            _row(context, [rule_id, item["clause_id"], item["version"], item["title"],
                           item["effective_from"], item["quote"], item["source"]["document"],
                           item["source"].get("page")])

    output = BytesIO()
    book.save(output)
    return output.getvalue()


# --- PDF --------------------------------------------------------------------------------


def _plain(value: object) -> str:
    """Replace characters the built-in PDF fonts cannot draw."""
    return str(value).encode("cp1252", "replace").decode("cp1252")


def _text(value: object) -> str:
    return escape(_plain(value))


def _table(rows: list[list], widths: list[float], *, header: bool = True) -> Table:
    table = Table(rows, colWidths=widths, repeatRows=1 if header else 0, splitInRow=1)
    style = [
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#A7B8C5")),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
    ]
    if header:
        style.append(("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#DCE6EC")))
    table.setStyle(TableStyle(style))
    return table


def export_pdf(report: dict, generated_at: str) -> bytes:
    sheet = getSampleStyleSheet()
    body = ParagraphStyle("body", parent=sheet["BodyText"], fontSize=9, leading=12)
    small = ParagraphStyle("small", parent=body, fontSize=8, leading=10, textColor=colors.HexColor("#3D5364"))
    bold = ParagraphStyle("bold", parent=body, fontName="Helvetica-Bold")
    h1 = ParagraphStyle("h1", parent=sheet["Title"], fontSize=18, leading=22, alignment=0, spaceAfter=2)
    h2 = ParagraphStyle("h2", parent=sheet["Heading2"], fontSize=12, leading=15, spaceBefore=12, spaceAfter=5)
    h3 = ParagraphStyle("h3", parent=sheet["Heading3"], fontSize=10, leading=13, spaceBefore=8, spaceAfter=3)

    def cell(value: object, style: ParagraphStyle = body) -> Paragraph:
        return Paragraph(_text(value), style)

    reviewed = report.get("review") is not None
    story = [
        Paragraph("DPR package audit report", h1),
        cell(report["package"], ParagraphStyle("package", parent=body, fontSize=11, leading=14)),
        Spacer(1, 6),
        cell(f"Reviewer decision: {review_status(report)}" if reviewed
             else "DRAFT. No reviewer decision is recorded for this audit.", bold),
        Spacer(1, 6),
        _table([[cell(label, bold), cell(value)] for label, value in details(report, generated_at)],
               [38 * mm, 136 * mm], header=False),
        Paragraph("Results by rule", h2),
        _table([[cell(text, bold) for text in ("Rule", "Title", *(STATUS_LABELS[s] for s in STATUSES))],
                *([cell(rule_id), cell(title), *(cell(count[s]) for s in STATUSES)]
                  for rule_id, title, count in rule_counts(report))],
               [18 * mm, 68 * mm, 18 * mm, 18 * mm, 26 * mm, 26 * mm]),
    ]

    by_rule: dict[str, list[dict]] = {}
    for finding in report["findings"]:
        by_rule.setdefault(finding["rule_id"], []).append(finding)

    story.append(Paragraph("Findings for review", h2))
    open_rules = [rule_id for rule_id, rows in by_rule.items()
                  if any(row["status"] in ("fail", "inconclusive") for row in rows)]
    if not open_rules:
        story.append(cell("No check failed or was inconclusive."))
    for rule_id in open_rules:
        story.append(cell(f"{rule_id} · {TITLES.get(rule_id, '')}", h3))
        for finding in by_rule[rule_id]:
            if finding["status"] not in ("fail", "inconclusive"):
                continue
            key = f" · {key_text(finding)}" if finding["key"] else ""
            story.append(Paragraph(
                f"<b>{STATUS_LABELS[finding['status']]}</b>{_text(key)}: {_text(finding['message'])}", body))
            for ref in finding["evidence"]:
                parts = [ref["document"]]
                if ref.get("page"):
                    parts.append(f"page {ref['page']}")
                if ref.get("box"):
                    parts.append(f"box {box_text(ref)}")
                source = (ref.get("text") or "").strip()
                if len(source) > PDF_SOURCE_TEXT:
                    source = source[:PDF_SOURCE_TEXT] + " [truncated; full text is in the Excel export]"
                if source:
                    parts.append(f'"{source}"')
                story.append(cell("Source: " + ", ".join(parts), small))
            story.append(Spacer(1, 4))
        for item in report.get("regulatory_context", {}).get(rule_id, []):
            story.append(cell(
                f"Regulatory context: {item['clause_id']} version {item['version']}, {item['title']}, "
                f"effective {item['effective_from']}, {item['source']['document']} "
                f"page {item['source'].get('page')}: \"{item['quote']}\"", small))

    passed = [finding for finding in report["findings"] if finding["status"] in ("pass", "not_applicable")]
    story.append(Paragraph("Other results", h2))
    if passed:
        story.append(_table(
            [[cell(text, bold) for text in ("Rule", "Key", "Status", "Result")],
             *([cell(f["rule_id"]), cell(key_text(f)), cell(STATUS_LABELS[f["status"]]), cell(f["message"])]
               for f in passed)],
            [18 * mm, 48 * mm, 24 * mm, 84 * mm]))
    else:
        story.append(cell("None."))

    def footer(canvas, document):
        canvas.saveState()
        canvas.setFont("Helvetica", 7)
        canvas.setFillColor(colors.HexColor("#3D5364"))
        canvas.drawString(18 * mm, 10 * mm, _plain(
            f"Audit run {report['id']} · ruleset {report['ruleset']} · generated {generated_at}"))
        canvas.drawRightString(A4[0] - 18 * mm, 10 * mm, f"Page {document.page}")
        canvas.restoreState()

    output = BytesIO()
    SimpleDocTemplate(
        output, pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm, topMargin=16 * mm,
        bottomMargin=18 * mm, title=f"DPR package audit report: {_plain(report['package'])}",
        author="MargDrishti AI",
    ).build(story, onFirstPage=footer, onLaterPages=footer)
    return output.getvalue()
