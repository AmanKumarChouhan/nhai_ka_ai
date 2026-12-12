"""API and review screen for normalized package audits."""

from contextlib import closing
from datetime import date, datetime, timezone
from decimal import Decimal
from hashlib import sha256
import logging
import os
from pathlib import Path
from typing import Annotated, Literal, get_args
from urllib.parse import quote

from fastapi import APIRouter, File, Form, HTTPException, Path as APIPath, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response
import httpx
from pydantic import ValidationError
import pypdfium2 as pdfium

from app import drafts, tcs_width
from app.audit import render_box
from app.auth import signed
from app.drawing_notes import drawing_rows, read_notes
from app.export import export_pdf, export_xlsx
from app.ingestion import DOC_LOCK, RECORD_TYPES, Kind, docling_blocks, grounded_records, table_records
from app.package_models import AuditPackage, EvidenceRef, Segment
from app.package_workflow import PackageWorkflow
from app.ragflow import MAX_PDF, connect, deepdoc_blocks
from app.regulations import Corpus, search
from app.verified_corpus import load_verified
from app.review import ApprovalRequest, DECISION_LABELS, ReviewDecision
from app.pilot_storage import log_export
from app.rules import RULES
from app.text_tables import ADAPTER as TEXT_LAYER, text_layer_blocks

DEMO = Path(__file__).resolve().parent / "demo"
logger = logging.getLogger(__name__)
RunID = Annotated[str, APIPath(pattern=r"^[a-f0-9]{32}$")]
KIND_LABELS: dict[Kind, str] = {
    "schedule": "Technical schedule segments",
    "drawing": "Drawing segments",
    "scheduled_structures": "Structure schedule",
    "drawn_structures": "Structures on drawings",
    "boq_lines": "BOQ lines",
    "boq_subtotals": "BOQ subtotals",
    "reported_quantities": "Reported quantities",
}
assert tuple(KIND_LABELS) == get_args(Kind)
# The column headers each uploaded table must carry, in model order.
KIND_COLUMNS = {kind: [name for name in RECORD_TYPES[kind].model_fields if name != "evidence"]
                for kind in KIND_LABELS}
NO_ROWS = "No rows matched this input schema."
OptionalPDF = Annotated[UploadFile | None, File()]
Tolerance = Annotated[Decimal, Form(ge=0)]
PRIVATE_RESPONSE = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}


def confidence(adapters: list[str], issues: list[str], rows: list) -> dict:
    # A conservative heuristic, not a calibrated probability of correctness.
    score = (0.95 if adapters == ["docling"] else 0.65) if rows else 0.0
    if issues and rows:
        score = min(score, 0.5)
    return {"score": score, "manual_verification_required": score < 0.8}


def file_name(name: str | None) -> str:
    return (name or "source.pdf").replace("\\", "/").split("/")[-1][:100] or "source.pdf"


def package_router(templates, db_path: Path, *, pilot=False, demo_corpus: Corpus | None = None) -> APIRouter:
    router = APIRouter()
    package_db = db_path.with_name(f"{db_path.stem}-packages.sqlite3")
    workflow = PackageWorkflow(package_db)

    def get_report(run_id: str) -> dict:
        report = workflow.get(run_id)
        if report is None:
            raise HTTPException(404, "Audit run not found.")
        return report

    def same_origin(request: Request) -> None:
        origin = request.headers.get("origin")
        if origin and origin != str(request.base_url).rstrip("/"):
            raise HTTPException(403, "Submit from this application.")

    def record(run_id: str, review: ReviewDecision) -> dict:
        try:
            return workflow.review(run_id, review)
        except KeyError as exc:
            raise HTTPException(404, "Audit run not found.") from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    def configured_corpus() -> Corpus | None:
        location = os.environ.get("DPR_CORPUS_PATH")
        if not location:
            return demo_corpus
        try:
            return load_verified(Path(location)).index()
        except (OSError, ValueError) as exc:
            logger.error("Configured regulatory corpus could not be loaded.")
            raise HTTPException(503, "Configured regulatory corpus is unavailable.") from exc

    @router.post("/api/audits", status_code=201)
    def start_audit(request: Request, package: AuditPackage):
        same_origin(request)
        extraction = {
            kind: {"score": None, "manual_verification_required": True, "included": True,
                   "adapters": [], "issues": ["Source extraction confidence was not assessed by this upload workflow."]}
            for kind in KIND_LABELS if getattr(package, kind)
        }
        return workflow.start(package, configured_corpus(), extraction=extraction)

    @router.get("/api/audits/{run_id}")
    def read_audit(run_id: RunID):
        return get_report(run_id)

    @router.post("/api/audits/{run_id}/review")
    def review_audit(request: Request, run_id: RunID, review: ReviewDecision):
        same_origin(request)
        return record(run_id, signed(request, review))

    def approve(request: Request, run_id: str, approval: ApprovalRequest) -> dict:
        same_origin(request)
        user = request.state.user
        if user is None or not user.can("approver"):
            raise HTTPException(403, "A signed-in approver is required.")
        try:
            return workflow.approve(run_id, user.username, approval.rationale)
        except KeyError as exc:
            raise HTTPException(404, "Audit run not found.") from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.post("/api/audits/{run_id}/approve")
    def approve_audit(request: Request, run_id: RunID, approval: ApprovalRequest):
        return approve(request, run_id, approval)

    @router.post("/package-audit/{run_id}/approve")
    def approve_package(request: Request, run_id: RunID, approval: Annotated[ApprovalRequest, Form()]):
        approve(request, run_id, approval)
        return RedirectResponse(request.url_for("package_report", run_id=run_id), status_code=303)

    @router.get("/api/audits/{run_id}/export.{extension}")
    def export_audit(request: Request, run_id: RunID, extension: Literal["pdf", "xlsx"]):
        report = get_report(run_id)
        if pilot and not report.get("approval"):
            raise HTTPException(409, "An independent approval is required before exporting.")
        generated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        if extension == "pdf":
            content, media_type = export_pdf(report, generated_at), "application/pdf"
        else:
            content = export_xlsx(report, generated_at)
            media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        user = request.state.user
        log_export(package_db, run_id, user.username if user else "local-anonymous",
                   extension, sha256(content).hexdigest(), bool(report.get("approval")))
        name = f"dpr-audit-{run_id[:12]}.{extension}"
        return Response(content, media_type=media_type,
                        headers={**PRIVATE_RESPONSE, "Content-Disposition": f'attachment; filename="{name}"'})

    @router.get("/api/audits/{run_id}/highlights/{finding}/{reference}.png")
    def package_highlight(run_id: RunID, finding: Annotated[int, APIPath(ge=0)],
                          reference: Annotated[int, APIPath(ge=0)]):
        report = get_report(run_id)
        draft_id, kinds = drafts.for_run(package_db, run_id) or (None, {})
        try:
            ref = EvidenceRef.model_validate(report["findings"][finding]["evidence"][reference])
            if not draft_id or not ref.box or not ref.page:
                raise ValueError("Evidence has no source position.")
            data = drafts.source(package_db, draft_id, kinds[ref.document])
            if data is None:
                raise ValueError("Original PDF is unavailable.")
            with DOC_LOCK, pdfium.PdfDocument(data) as document, closing(document[ref.page - 1]) as page:
                left, top, right, bottom = ref.box
                width, height = page.get_size()
                if right > width or bottom > height:
                    raise ValueError("Evidence is outside the page.")
                png = render_box(page, (left, height - bottom, right, height - top),
                                 scale=min(2, 1600 / max(width, height)))
        except (IndexError, KeyError, ValueError, pdfium.PdfiumError) as exc:
            raise HTTPException(404, "Source highlight not available.") from exc
        return Response(png, media_type="image/png", headers=PRIVATE_RESPONSE)

    @router.get("/api/regulations/search")
    def search_clauses(query: str, as_of: date, scope: str):
        corpus = configured_corpus()
        return {"corpus": corpus.name if corpus else None,
                "citations": search(corpus, query, as_of, scope) if corpus else []}

    def read_pdf(pdf: UploadFile) -> bytes:
        data = pdf.file.read(MAX_PDF + 1)
        if len(data) > MAX_PDF:
            raise HTTPException(413, "PDF exceeds 20 MiB.")
        if not data.startswith(b"%PDF-"):
            raise HTTPException(422, "Upload a PDF.")
        return data

    def extract(kind: Kind, data: bytes, filename: str | None, *, ocr: bool, use_langextract: bool,
                ragflow_document: str | None, text_layer: bool = False) -> dict:
        name = f"{file_name(filename)} · {sha256(data).hexdigest()[:16]}"
        used: list[str] = []
        issues = []
        try:
            blocks = docling_blocks(data, name, ocr=ocr)
            used.append("docling")
        except ImportError as exc:
            blocks = []
            if text_layer:
                # Without Docling, read plain tables from the PDF's own text. Scans yield nothing.
                try:
                    blocks = text_layer_blocks(data, name, kind)
                    used.append(TEXT_LAYER)
                except pdfium.PdfiumError:
                    issues.append("This PDF could not be read.")
            elif not ragflow_document:
                raise HTTPException(503, "Install requirements-extraction.txt to use Docling.") from exc
        except Exception:
            logger.exception("Docling conversion failed")
            blocks = []
            issues.append("Docling could not read this PDF.")
        records, rejected = table_records(blocks, kind)
        issues.extend(rejected)
        if not records and ragflow_document:
            settings = ("DPR_RAGFLOW_URL", "DPR_RAGFLOW_TOKEN", "DPR_RAGFLOW_DATASET")
            url, token, dataset = (os.environ.get(setting) for setting in settings)
            if not url or not token or not dataset:
                raise HTTPException(503, "Configure the RAGFlow dataset and credentials.")
            try:
                with connect(url, token) as client:
                    fallback = deepdoc_blocks(client, dataset, ragflow_document, data, name)
            except (ValueError, KeyError, TypeError, httpx.HTTPError) as exc:
                raise HTTPException(502, "RAGFlow could not return matching parsed source evidence.") from exc
            used.append("deepdoc")
            records, rejected = table_records(fallback, kind)
            issues.extend(rejected)
            blocks = fallback or blocks
        if not records and use_langextract:
            model = os.environ.get("DPR_OLLAMA_MODEL")
            if not model:
                raise HTTPException(503, "Configure DPR_OLLAMA_MODEL on local Ollama.")
            try:
                records, rejected = grounded_records(blocks, kind, model_id=model)
            except ImportError as exc:
                raise HTTPException(503, "Install requirements-extraction.txt to use LangExtract.") from exc
            except Exception as exc:
                logger.exception("LangExtract failed")
                raise HTTPException(502, "LangExtract could not finish with the configured local model.") from exc
            used.append("langextract")
            issues.extend(rejected)
        if not records and not issues:
            issues.append(NO_ROWS)
        # Partial tables, model-extracted text and rows read without Docling remain drafts for
        # human verification. Keep proposed rows visible, but leave the verified package field unset.
        quality = confidence(used, issues, records)
        verified = records and not rejected and not {"langextract", TEXT_LAYER} & set(used)
        if pilot and quality["manual_verification_required"]:
            verified = False
        return {"confidence": quality, "field": kind, "candidate_rows": records, "issues": issues, "adapters": used,
                "package_patch": {kind: records if verified else None}}

    @router.post("/api/extract/{kind}")
    def extract_records(
        request: Request,
        kind: Kind,
        pdf: Annotated[UploadFile, File()],
        ocr: Annotated[bool, Form()] = False,
        use_langextract: Annotated[bool, Form()] = False,
        ragflow_document: Annotated[str | None, Form()] = None,
    ):
        same_origin(request)
        return extract(kind, read_pdf(pdf), pdf.filename, ocr=ocr, use_langextract=use_langextract,
                       ragflow_document=ragflow_document)

    def home(request: Request, error: str | None = None, status_code: int = 200):
        return templates.TemplateResponse(
            request=request, name="package.html", status_code=status_code,
            context={"report": None, "error": error, "kinds": KIND_LABELS, "columns": KIND_COLUMNS})

    def get_draft(draft_id: str) -> dict:
        draft = drafts.load(package_db, draft_id)
        if draft is None:
            raise HTTPException(404, "Package draft not found.")
        return draft

    def draft_page(request: Request, draft: dict, error: str | None = None, status_code: int = 200):
        return templates.TemplateResponse(
            request=request, name="draft.html", status_code=status_code,
            context={"draft": draft, "error": error, "kinds": KIND_LABELS, "columns": KIND_COLUMNS})

    def read_drawing_notes(drawing: dict, schedule: dict, data: bytes) -> None:
        """When a drawing holds no table, offer the widths annotated on it for the reviewer to check."""
        try:
            notes, issues = read_notes(data, f"{drawing['filename']} · {drawing['sha256'][:16]}")
        except pdfium.PdfiumError:
            drawing["issues"].append("The drawing text could not be read.")
            return
        rows, unassigned = drawing_rows(notes, [Segment.model_validate(row) for row in schedule["rows"]])
        if rows:
            drawing["issues"] = [issue for issue in drawing["issues"] if issue != NO_ROWS]
            drawing["rows"] = [row.model_dump(mode="json") for row in rows]
        if rows or issues or unassigned:
            drawing["adapters"].append("annotations")
            drawing["issues"].extend([*issues, *unassigned])
        drawing["confidence"] = confidence(drawing["adapters"], drawing["issues"], drawing["rows"])

    def add_tcs_rows(document: dict, rows: list[Segment]) -> None:
        document["rows"] = [row.model_dump(mode="json") for row in rows]
        document["issues"] = [issue for issue in document["issues"] if issue != NO_ROWS]
        document["adapters"].append(tcs_width.ADAPTER)
        document["confidence"] = confidence(document["adapters"], document["issues"], rows)
        document["verified"] = False

    @router.get("/package-audit", response_class=HTMLResponse)
    def package_home(request: Request):
        return home(request)

    @router.post("/package-audit/upload")
    def upload_package(
        request: Request,
        name: Annotated[str, Form()],
        schedule: OptionalPDF = None,
        drawing: OptionalPDF = None,
        scheduled_structures: OptionalPDF = None,
        drawn_structures: OptionalPDF = None,
        boq_lines: OptionalPDF = None,
        boq_subtotals: OptionalPDF = None,
        reported_quantities: OptionalPDF = None,
        ocr: Annotated[bool, Form()] = False,
        use_langextract: Annotated[bool, Form()] = False,
        continuous_alignments: Annotated[str, Form()] = "",
        chainage_tolerance_m: Annotated[int, Form(ge=0)] = 0,
        dimension_tolerance_m: Tolerance = Decimal("0"),
        quantity_tolerance: Tolerance = Decimal("0"),
        money_tolerance: Tolerance = Decimal("0"),
        applicable_on: Annotated[str, Form()] = "",
        regulatory_scope: Annotated[str, Form()] = "",
    ):
        same_origin(request)
        files = dict(zip(KIND_LABELS, (schedule, drawing, scheduled_structures, drawn_structures,
                                       boq_lines, boq_subtotals, reported_quantities)))
        # A browser submits an empty part for every file input left blank.
        uploads = {kind: pdf for kind, pdf in files.items() if pdf is not None and pdf.filename}
        if not uploads:
            return home(request, "Choose at least one PDF.", 422)
        try:
            settings = AuditPackage(
                name=name,
                continuous_alignments=[item for item in continuous_alignments.split(",") if item.strip()],
                tolerances={"chainage_m": chainage_tolerance_m, "dimension_m": dimension_tolerance_m,
                            "quantity": quantity_tolerance, "money": money_tolerance},
                applicable_on=applicable_on.strip() or None,
                regulatory_scope=regulatory_scope.strip() or None,
            )
        except ValidationError as exc:
            fields = ", ".join(sorted({str(error["loc"][0]) for error in exc.errors()}))
            return home(request, f"Check these package settings: {fields}.", 422)

        documents, contents = {}, {}
        for kind, pdf in uploads.items():
            try:
                data = contents[kind] = read_pdf(pdf)
                result = extract(kind, data, pdf.filename, ocr=ocr, use_langextract=use_langextract,
                                 ragflow_document=None, text_layer=True)
            except HTTPException as exc:
                return home(request, f"{KIND_LABELS[kind]}: {exc.detail}", exc.status_code)
            documents[kind] = {
                "filename": file_name(pdf.filename),
                "sha256": sha256(data).hexdigest(),
                "adapters": list(result["adapters"]),
                "issues": list(result["issues"]),
                "confidence": result["confidence"],
                "rows": [row.model_dump(mode="json") for row in result["candidate_rows"]],
                # Clean table rows can be audited as they are. Partial tables, model-extracted
                # text and drawing annotations need the reviewer to accept them first.
                "verified": result["package_patch"][kind] is not None,
            }
        # The TCS schedule uses a prose requirement and a chainage-to-sheet table.
        # Its matching drawing uses separate dimension labels for the paved components.
        if "schedule" in documents and not documents["schedule"]["rows"]:
            schedule = documents["schedule"]
            drawing = documents.get("drawing")
            try:
                source = f"{schedule['filename']} · {schedule['sha256'][:16]}"
                tcs_schedule = tcs_width.schedule_segments(contents["schedule"], source)
                if tcs_schedule:
                    add_tcs_rows(schedule, tcs_schedule)
                    if drawing is not None and not drawing["rows"]:
                        source = f"{drawing['filename']} · {drawing['sha256'][:16]}"
                        tcs_drawing, issues = tcs_width.drawing_segments(contents["drawing"], source, tcs_schedule)
                        drawing["issues"].extend(issues)
                        if issues and not tcs_drawing:
                            drawing["adapters"].append(tcs_width.ADAPTER)
                        if tcs_drawing:
                            add_tcs_rows(drawing, tcs_drawing)
            except pdfium.PdfiumError:
                # Keep the extractor's existing failure visible for damaged PDFs.
                logger.info("Could not read TCS width sources", exc_info=True)
        if ("drawing" in documents and not documents["drawing"]["rows"]
                and tcs_width.ADAPTER not in documents["drawing"]["adapters"]
                and documents.get("schedule", {}).get("rows")):
            read_drawing_notes(documents["drawing"], documents["schedule"], contents["drawing"])
        draft_id = drafts.save(package_db, {
            "settings": settings.model_dump(mode="json", include={
                "name", "continuous_alignments", "tolerances", "applicable_on", "regulatory_scope"}),
            "documents": documents,
        }, contents)
        return RedirectResponse(request.url_for("package_draft", draft_id=draft_id), status_code=303)

    @router.get("/package-audit/drafts/{draft_id}", response_class=HTMLResponse)
    def package_draft(request: Request, draft_id: RunID):
        return draft_page(request, get_draft(draft_id))

    @router.get("/api/drafts/{draft_id}")
    def read_draft(draft_id: RunID):
        return get_draft(draft_id)

    @router.get("/api/drafts/{draft_id}/sources/{kind}.pdf")
    def draft_source(draft_id: RunID, kind: Kind):
        draft = get_draft(draft_id)
        data = drafts.source(package_db, draft_id, kind)
        if data is None:
            raise HTTPException(404, "Original PDF is unavailable.")
        name = quote(draft["documents"][kind]["filename"], safe="")
        return Response(data, media_type="application/pdf", headers={
            **PRIVATE_RESPONSE, "Content-Disposition": f"inline; filename*=UTF-8''{name}",
        })

    @router.post("/package-audit/drafts/{draft_id}/audit")
    def audit_draft(request: Request, draft_id: RunID,
                    include: Annotated[list[Kind] | None, Form()] = None):
        same_origin(request)
        # One audit per draft, even if the form is submitted twice.
        with workflow.lock:
            draft = get_draft(draft_id)
            if draft["run_id"] is None:
                accepted = set(include or ())
                rows = {kind: document["rows"] for kind, document in draft["documents"].items()
                        if document["rows"] and (document["verified"] or kind in accepted)}
                if not rows:
                    return draft_page(request, draft, "Include at least one table with extracted rows.", 422)
                package = AuditPackage.model_validate({**draft["settings"], **rows})
                extraction = {kind: {
                    **(document.get("confidence") or confidence(document["adapters"], document["issues"],
                                                                 document["rows"])),
                    "included": kind in rows, "adapters": document["adapters"], "issues": document["issues"],
                } for kind, document in draft["documents"].items()}
                draft["run_id"] = workflow.start(package, configured_corpus(), extraction=extraction)["id"]
                drafts.set_run(package_db, draft_id, draft["run_id"], sorted(rows))
        return RedirectResponse(request.url_for("package_report", run_id=draft["run_id"]),
                                status_code=303)

    @router.post("/package-audit/demo")
    def demo(request: Request):
        same_origin(request)
        if pilot:
            raise HTTPException(404, "Demo is disabled in pilot mode.")
        package = AuditPackage.model_validate_json((DEMO / "package.json").read_bytes())
        corpus = Corpus.model_validate_json((DEMO / "corpus.json").read_bytes())
        result = workflow.start(package, corpus)
        return RedirectResponse(request.url_for("package_report", run_id=result["id"]),
                                status_code=303)

    @router.get("/package-audit/{run_id}", response_class=HTMLResponse)
    def package_report(request: Request, run_id: RunID):
        report = get_report(run_id)
        results = {rule.id: [] for rule in RULES}
        for index, item in enumerate(report["findings"]):
            results[item["rule_id"]].append({**item, "index": index})
        draft_id, source_kinds = drafts.for_run(package_db, run_id) or (None, {})
        return templates.TemplateResponse(request=request, name="package.html", context={
            "report": report, "results": results, "rules": RULES, "decisions": DECISION_LABELS,
            "draft_id": draft_id, "source_kinds": source_kinds,
        })

    @router.post("/package-audit/{run_id}/review")
    def package_review(request: Request, run_id: RunID, review: Annotated[ReviewDecision, Form()]):
        same_origin(request)
        record(run_id, signed(request, review))
        return RedirectResponse(request.url_for("package_report", run_id=run_id), status_code=303)

    return router
