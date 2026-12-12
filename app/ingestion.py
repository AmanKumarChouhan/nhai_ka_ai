"""Map Docling tables and source-grounded fallback text into audit inputs."""

from dataclasses import dataclass, field
from functools import lru_cache
from io import BytesIO
import os
from pathlib import Path
from threading import Lock
import re
from typing import Literal

from pydantic import ValidationError

from app.package_models import BoqLine, BoqSubtotal, EvidenceRef, Quantity, Segment, Structure

Kind = Literal["schedule", "drawing", "scheduled_structures", "drawn_structures",
               "boq_lines", "boq_subtotals", "reported_quantities"]
RECORD_TYPES = {
    "schedule": Segment, "drawing": Segment, "scheduled_structures": Structure,
    "drawn_structures": Structure, "boq_lines": BoqLine, "boq_subtotals": BoqSubtotal,
    "reported_quantities": Quantity,
}
NUMBER_FIELDS = {"start_m", "end_m"}
GROUPED_DECIMAL = re.compile(r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]{1,2}(?:,[0-9]{2})+,[0-9]{3})(?:\.[0-9]+)?")
DOC_LOCK = Lock()


@dataclass
class Block:
    text: str
    evidence: list[EvidenceRef]
    rows: list[list[str]] = field(default_factory=list)
    row_evidence: list[list[EvidenceRef]] = field(default_factory=list)
    continuation: bool = False
    page_height: float | None = None


@lru_cache(maxsize=2)
def _docling_converter(ocr: bool):
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import PdfPipelineOptions
    from docling.document_converter import DocumentConverter, PdfFormatOption

    artifacts = os.environ.get("DPR_DOCLING_ARTIFACTS")
    options = PdfPipelineOptions(do_ocr=ocr, enable_remote_services=False,
                                 artifacts_path=Path(artifacts) if artifacts else None)
    return DocumentConverter(allowed_formats=[InputFormat.PDF],
                             format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=options)})


def _reference(document, page_number, bbox, text, source: str) -> EvidenceRef:
    position = None
    page = document.pages.get(page_number)
    if page and bbox:
        try:
            box = bbox.to_top_left_origin(page.size.height)
            position = (max(0.0, box.l), max(0.0, box.t),
                        min(page.size.width, box.r), min(page.size.height, box.b))
            if not (position[0] < position[2] and position[1] < position[3]):
                position = None
        except ValueError:
            pass
    return EvidenceRef(document=source, page=page_number, box=position,
                       text=text[:8000] if text else None)


def docling_blocks(data: bytes, name: str, *, ocr: bool) -> list[Block]:
    from docling_core.types.io import DocumentStream

    blocks = []
    with DOC_LOCK:
        result = _docling_converter(ocr).convert(DocumentStream(name="source.pdf", stream=BytesIO(data)))
        document = result.document
        for item, _ in document.iterate_items():
            if hasattr(item, "export_to_dataframe"):
                data = item.data
                rows = [[""] * data.num_cols for _ in range(data.num_rows)]
                for cell in data.table_cells:
                    for row_index in range(cell.start_row_offset_idx, cell.end_row_offset_idx):
                        for col_index in range(cell.start_col_offset_idx, cell.end_col_offset_idx):
                            # Keep vertical spans on their first physical row.
                            if row_index == cell.start_row_offset_idx:
                                rows[row_index][col_index] = cell.text or ""
                text = "\n".join(" | ".join(row) for row in rows)
                evidence = [_reference(document, p.page_no, p.bbox, text, name) for p in item.prov]
                row_evidence = []
                cells = item.data.table_cells
                # Cell boxes reference the first page of a standard Docling table.
                if len(item.prov) == 1 and item.data.num_rows == len(rows):
                    page_number = item.prov[0].page_no
                    by_row: dict[int, list] = {}
                    for cell in cells:
                        if cell.bbox and cell.end_row_offset_idx - cell.start_row_offset_idx == 1:
                            by_row.setdefault(cell.start_row_offset_idx, []).append(cell.bbox)
                    for index, row in enumerate(rows):
                        refs = [_reference(document, page_number, box, " | ".join(row), name)
                                for box in by_row.get(index, [])[:20]]
                        row_evidence.append(refs or evidence)
                source_page = document.pages.get(item.prov[0].page_no) if len(item.prov) == 1 else None
                blocks.append(Block(text, evidence, rows, row_evidence,
                                    page_height=source_page.size.height if source_page else None))
            elif getattr(item, "text", "").strip():
                text = item.text
                evidence = [_reference(document, p.page_no, p.bbox, text, name) for p in item.prov]
                blocks.append(Block(text, evidence))
    return blocks


def clean_values(values: dict[str, str]) -> dict:
    cleaned = {}
    for field, value in values.items():
        value = value.strip()
        if not value or value in {"-", "—"}:
            continue
        if field in NUMBER_FIELDS and value.isascii() and value.isdigit():
            cleaned[field] = int(value)
        elif field.endswith("_m") and field not in NUMBER_FIELDS:
            cleaned[field] = re.sub(r"\s+m$", "", value, flags=re.IGNORECASE)
        elif field in {"amount", "rate", "quantity"}:
            if field != "quantity":
                value = re.sub(r"^(?:INR\s+|₹\s*)", "", value, flags=re.IGNORECASE)
            cleaned[field] = value.replace(",", "") if GROUPED_DECIMAL.fullmatch(value) else value
        else:
            cleaned[field] = value.casefold() if field == "kind" else value
    return cleaned


def _header(value: str) -> str:
    field = re.sub(r"[^a-z0-9]+", "_", value.strip().casefold()).strip("_")
    return {"segment": "segment_id", "carriageway_width_m": "carriageway_m",
            "shoulder_width_m": "shoulder_m", "start_chainage": "start_m",
            "end_chainage": "end_m", "amount_inr": "amount", "rate_inr": "rate",
            "chainage_from": "start_m", "from_chainage": "start_m", "chainage_to": "end_m",
            "to_chainage": "end_m", "carriageway_width": "carriageway_m", "shoulder_width": "shoulder_m",
            "segment_no": "segment_id", "item_no": "item_code", "qty": "quantity",
            "amount_rs": "amount", "rate_rs": "rate", "item_number": "item_code",
            "unit_of_measure": "unit", "structure_type": "kind", "line_number": "line_id"}.get(field, field)


def table_records(blocks: list[Block], kind: Kind) -> tuple[list, list[str]]:
    model = RECORD_TYPES[kind]
    columns = model.model_fields.keys() - {"evidence"}
    required = {name for name in columns if model.model_fields[name].is_required()}
    records, issues = [], []
    previous = None
    for block in blocks:
        if not block.rows:
            continue
        headers = []
        skip = set()
        first = block.evidence[0] if block.evidence else None
        if previous and first and first.box and first.page and len(block.rows) >= 2:
            prior, prior_headers, prior_height = previous
            same_columns = (prior.box and abs(first.box[0] - prior.box[0]) <= 15
                            and abs(first.box[2] - prior.box[2]) <= 25)
            if (prior.document == first.document and prior.page == first.page - 1
                    and first.box[1] <= min(200, block.page_height * 0.35 if block.page_height else 200)
                    and same_columns and (not prior_height or prior.box[3] >= prior_height * 0.65)
                    and all(len(row) == len(prior_headers) for row in block.rows[:2])):
                for row in block.rows[:2]:
                    values = clean_values({name: value for name, value in zip(prior_headers, row)
                                           if name in columns})
                    if (not any(isinstance(value, int) or re.fullmatch(r"\d+(?:\.\d+)?", str(value))
                                for value in values.values() if isinstance(value, (str, int)))
                            or any(_header(value) in columns for value in row)):
                        break
                    try:
                        model.model_validate(values)
                    except ValidationError:
                        break
                else:
                    headers = prior_headers
                    issues.append(f"Page {first.page}: inferred table continuation. Verify column mapping.")
        if block.continuation:
            issues.append(f"Page {first.page if first else '?'}: inferred table continuation. Verify column mapping.")
        for index, row in enumerate(block.rows):
            if index in skip:
                continue
            if not headers and index + 1 < len(block.rows) and len(row) == len(block.rows[index + 1]):
                following = block.rows[index + 1]
                merged = [_header(" ".join((a, b))) for a, b in zip(row, following)]
                if (required <= set(merged) and set(merged) <= columns | {""}
                        and len(set(merged) - {""}) > len({_header(value) for value in row} & columns)):
                    headers = merged
                    skip.add(index + 1)
                    continue
            if not any(value.strip() for value in row):
                continue
            candidate = [_header(value) for value in row]
            known = set(candidate) & columns
            if required.issubset(known):
                if any(candidate.count(name) != 1 for name in known):
                    issues.append("Table has duplicate input columns.")
                    headers = []
                else:
                    headers = candidate
                continue
            if not headers:
                continue
            if len(row) != len(headers):
                issues.append(f"Table row {index} has an unexpected cell count.")
                continue
            values = clean_values({name: value for name, value in zip(headers, row) if name in columns})
            row_refs = block.row_evidence[index] if block.row_evidence else block.evidence
            try:
                records.append(model(**values, evidence=row_refs[:20]))
            except ValidationError as exc:
                invalid = ", ".join(str(error["loc"][0]) for error in exc.errors())
                issues.append(f"Table row {index} has invalid or missing fields: {invalid}.")
        previous = (first, headers, block.page_height) if first and headers else None
    return records, issues


def grounded_records(blocks: list[Block], kind: Kind, *, model_id: str) -> tuple[list, list[str]]:
    import langextract as lx

    schema = RECORD_TYPES[kind]
    fields = [name for name in schema.model_fields if name != "evidence"]
    examples_by_kind = {
        Segment: "alignment: Main; segment_id: S01; start_m: 24+000; end_m: 24+500; carriageway_m: 7.0",
        Structure: "alignment: Main; location_id: L1; kind: bridge; structure_id: BR1; length_m: 25",
        BoqLine: "section: Earthwork; item_code: E1; line_id: 1; unit: m3; quantity: 40; rate: 7.50",
        BoqSubtotal: "section: Earthwork; amount: 300.00",
        Quantity: "section: Earthwork; item_code: E1; unit: m3; quantity: 40",
    }
    example = examples_by_kind[schema]
    examples = [lx.data.ExampleData(text=example, extractions=[
        lx.data.Extraction(extraction_class="record", extraction_text=example)
    ])]
    config = lx.factory.ModelConfig(
        model_id=model_id, provider="OllamaLanguageModel",
        provider_kwargs={"model_url": "http://127.0.0.1:11434"},
    )
    records, issues = [], []
    for block in blocks:
        if ":" not in block.text:
            continue
        annotated = lx.extract(
            text_or_documents=block.text,
            prompt_description=("Extract verbatim semicolon-delimited engineering records with these labels: "
                                + ", ".join(fields) + ". Copy each complete record. Omit any unlabelled prose."),
            examples=examples,
            show_progress=False,
            config=config,
            temperature=0.0,
            use_schema_constraints=False,
        )
        for item in annotated.extractions or []:
            if item.extraction_class != "record":
                continue
            span = item.char_interval
            if (span is None or not (0 <= span.start_pos < span.end_pos <= len(block.text))
                    or block.text[span.start_pos:span.end_pos] != item.extraction_text):
                issues.append("Discarded a LangExtract result without exact source grounding.")
                continue
            values = {}
            for entry in item.extraction_text.split(";"):
                key, delimiter, value = entry.partition(":")
                key = _header(key)
                if not delimiter or key not in fields or key in values:
                    values = {}
                    break
                values[key] = value
            if not values:
                issues.append("Discarded a LangExtract result with unrecognized or duplicate labels.")
                continue
            refs = [ref.model_copy(update={"text": item.extraction_text[:8000]})
                    for ref in block.evidence[:20]]
            try:
                records.append(schema(**clean_values(values), evidence=refs))
            except ValidationError:
                issues.append("Discarded a grounded record that failed the engineering schema.")
    return records, issues
