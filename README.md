# MargDrishti AI

MargDrishti AI is a proposed engineering review tool for National Highways Authority of India (NHAI) Detailed Project Reports (DPRs). A DPR package can describe the same road segment or structure across a narrative report, technical schedules, drawings and a Bill of Quantities (BOQ). Reviewers need to reconcile those sources and check the applicable engineering requirements before approving a finding.

**Status** · The local width demo and 15-rule package audit are available. You can upload PDF tables, check the extracted rows against their original pages, run the audit, record a review under a signed-in account, and download a PDF or Excel report. Scanned tables require the optional extraction dependencies. See [extraction validation](INTEGRATIONS.md#extraction-validation) for the tested layouts and the public DPR sample.

## Run the width audit locally

Use Python 3.11 from the repository root.

On Windows PowerShell:

```powershell
py -3.11 -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m uvicorn app.main:app
```

On macOS or Linux:

```sh
python3.11 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m uvicorn app.main:app
```

The app asks you to sign in. Create the first account in a second terminal at the repository root, then open [the local audit](http://127.0.0.1:8000). On Windows, use `.venv\Scripts\python` in place of `.venv/bin/python`.

```sh
.venv/bin/python -m app.auth create asha --roles admin
```

The app reads the bundled schedule and drawing, compares their widths at km 24+500, and displays the highlighted measurements side by side. Select either image for the full-size highlight or use **Original PDF** to inspect the underlying document.

Select a decision and enter a rationale. The decision is recorded under your account. The decision history is saved in the local SQLite file at `data/reviews.sqlite3` and persists across restarts. This milestone uses a fixed, born-digital synthetic package and local PDFium extraction. The package audit has its own review workflow and extraction API.

## Accounts and roles

Each account has one or more roles. Reading audits needs any account.

| Role | Allows |
| --- | --- |
| `uploader` | Upload PDFs, submit packages and start audits |
| `reviewer` | Record review decisions |
| `exporter` | Download PDF and Excel reports |
| `admin` | Everything above |

```sh
.venv/bin/python -m app.auth create bala --roles uploader,exporter
.venv/bin/python -m app.auth list
.venv/bin/python -m app.auth roles bala reviewer
.venv/bin/python -m app.auth password bala
.venv/bin/python -m app.auth disable bala
```

Passwords need at least 10 characters and are stored as scrypt hashes in `data/reviews-users.sqlite3`. A session lasts 12 hours. Changing an account's password or roles, or disabling it, signs it out. Five failed sign-ins for a name pause that name for five minutes.

To run without accounts on your own machine, set `DPR_AUTH=off` before starting the app. Reviewer names are then self-entered, as in earlier milestones.

## Run the 15-rule package audit

Start the same app and open [Package audit](http://127.0.0.1:8000/package-audit). Run the synthetic package, expand the checks, and record a reviewer decision. Reopen the same report URL after a restart to see the decision. The fictional regulatory context demonstrates supersession without supplying real engineering requirements.

### Audit your own PDFs

1. On the Package audit page, name the package and add a PDF for each table you have: schedule segments, drawing segments, structures, BOQ lines, BOQ subtotals and reported quantities.
2. Select **Read the PDFs**. The draft lists extracted rows, links to the original pages, and flags any extraction issues. Install the optional extraction dependencies to use OCR, which is enabled by default in the upload form.
3. Compare the rows with your documents. Tables that Docling read in full are included. Tick **Include** for any other table once you have checked it.
4. Select **Run the 15 checks**. Open **Original PDF** to see a finding's source page and **View highlight** to see its source region when extraction found a box. Record a decision on the report.

A table is read when its header row uses the column names shown under each input, such as `alignment`, `segment_id`, `start_m`, `end_m`, `carriageway_m` and `shoulder_m`. A few common variants are accepted, such as `Chainage From`, `Chainage To`, `Carriageway Width` and `Segment No`.

How each PDF is read depends on what is installed:

| Reader | When it is used | What needs your check |
| --- | --- | --- |
| Docling | `requirements-extraction.txt` is installed. Reads tables and, with the OCR option, scanned pages | Tables with rejected rows |
| Text layer | Docling is not installed. Reads plain tables from born-digital PDFs, including recognized headings that wrap across two closely spaced lines in the same columns | Every table |
| Annotations | The drawing PDF holds no table. Reads labelled widths such as `CARRIAGEWAY WIDTH 7500 mm` on a page that names one chainage, and assigns them to the schedule segment containing that chainage | Every row |

To try the flow without your own documents, run `.venv/bin/python scripts/make_demo_package.py` and upload the four PDFs it writes to `artifacts/demo-package/`. They contain four planted defects. [The demo runbook](DEMO.md) walks through them.

### Export the report

A report page links to **PDF report** and **Excel report**. Both include the package, review decision, counts by rule and finding messages. The PDF shows source excerpts for findings that need review. The workbook's Summary, Findings, Evidence and Regulatory context sheets include full source excerpts. The PDF uses a built-in font, so characters outside Western European text, such as ₹ or Devanagari, print as `?`. The Excel file keeps them.

### Use the API

For your own normalized package, use the OpenAPI UI at [the local API docs](http://127.0.0.1:8000/docs). With accounts on, API requests use the same session cookie as the pages and return 401 without one.

- Submit a package to `POST /api/audits`. Use [the demo package](app/demo/package.json) as a schema example.
- Read the results and review at `GET /api/audits/{run_id}` and `POST /api/audits/{run_id}/review`. The HTML view is at `/package-audit/{run_id}`.
- Install the optional extraction requirements and upload a PDF to `POST /api/extract/{kind}` as multipart field `pdf`. Use canonical model field names as table headers, such as `alignment`, `segment_id`, `start_m`, `end_m`, `carriageway_m` and `shoulder_m`. BOQ inputs are in INR. Lengths and widths are in metres. Quantities must use the same unit in both records. Review the candidate rows and evidence before assembling the package. A table with rejected rows returns a null package field, retaining its candidate rows for correction.
- Download a report at `GET /api/audits/{run_id}/export.pdf` or `export.xlsx`. Read the rows of an uploaded draft at `GET /api/drafts/{draft_id}`.
- Treat `null` as an unavailable input and `[]` as a supplied, empty input. Mark continuous alignments explicitly. The default comparison tolerance is zero and can be set by the package owner.

The single-worker local app saves package reports, review decisions, drafts and original PDFs in `data/reviews-packages.sqlite3`. Treat this database and its backups as private DPR data. See [Upstream integrations](INTEGRATIONS.md) for optional providers and corpus setup, and [Deployment](DEPLOY.md) for running the app on a server.

Run the [live synthetic audit](INTEGRATIONS.md#run-the-live-synthetic-audit) to exercise PDF extraction, all 15 checks, the two width highlights, and the review workflow together.

## What the prototype will demonstrate

1. Ingest a DPR package and extract technical schedule rows, BOQ line items, and visible annotations from PDF drawings.
2. Normalize engineering values while retaining the original wording, page, table or drawing reference, and highlight region where available.
3. Validate technical schedules and compare matching records across documents. Recompute BOQ arithmetic and flag missing, ambiguous or inconsistent data.
4. Retrieve applicable IRC, MoRTH and NHAI clauses from an authorized, versioned corpus when a finding requires a regulatory citation.
5. Let an engineering reviewer confirm, revise, reject or request clarification, then export a PDF or Excel report with traceable evidence and review history.

The system uses an existing language model to extract and explain information. Versioned Python rules perform comparisons and calculations. An engineering reviewer decides which findings are issued.

## What is not covered yet

- **Complete real DPR validation.** The public NH-4A excerpt verifies OCR on a real table and shows a continuation that Docling grouped with adjacent prose. A complete real package with matching schedules, drawings and BOQs is still needed to verify engineering findings end to end.
- **Real standards.** The local demo uses fictional clauses. To configure real IRC, MoRTH or NHAI text, follow the [verified corpus intake](PILOT_READINESS.md#2-load-authorized-regulatory-text).
- **Drawing geometry.** The app reads labelled text on born-digital drawings. It does not measure lines, follow dimension arrows, or read CAD files or scanned drawings.
- **Complex tables.** Two-line headings need aligned text and recognized columns. The readers can propose some headerless continuations with a manual verification warning. Layouts interrupted by prose still require special care.

## Example finding

A synthetic technical schedule lists a carriageway width of **7.0 m** at **km 24+500**, while drawing GAD-04 marks **7.5 m** at the same chainage. The comparison rule reports a **0.5 m discrepancy**, points to both source regions, and asks the reviewer to reconcile the revisions. Regulatory applicability remains pending until a verified clause is available.

## Start here

| Document | What it covers |
| --- | --- |
| [Architecture](ARCHITECTURE.md) | Pipeline, data contracts, reviewer workflow and proposed stack |
| [Upstream integrations](INTEGRATIONS.md) | Six upstream components and provider setup |
| [Implementation roadmap](ROADMAP.md) | Phases 0–5, priorities, acceptance criteria and demo sequence |
| [Contributing](CONTRIBUTING.md) | How to start development and work with test data |
| [Demo runbook](DEMO.md) | A ten-minute walkthrough with the synthetic demo package |
| [Pilot readiness](PILOT_READINESS.md) | Benchmarking, verified corpus intake, engineering sign-off, pilot security and operations |
| [Deployment](DEPLOY.md) | Running the app on a server behind HTTPS |

See [Contributing](CONTRIBUTING.md#test-the-width-audit) for test and fixture-generation commands.
