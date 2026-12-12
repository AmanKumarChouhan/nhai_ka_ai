# Demo runbook

A ten-minute walkthrough of MargDrishti AI on one laptop, using synthetic documents. Every value in the demo package is invented.

## Set up, once

```sh
python3.11 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python scripts/make_demo_package.py
.venv/bin/python -m app.auth create bala --roles uploader
.venv/bin/python -m app.auth create asha --roles reviewer,exporter
.venv/bin/python -m uvicorn app.main:app
```

On Windows, use `.venv\Scripts\python`. The demo package is written to `artifacts/demo-package/`. Sign in as `bala` in one browser and as `asha` in a second browser or a private window. For a fresh run, stop the app and delete `data/reviews-packages.sqlite3`.

## Walkthrough

| Step | Do this | What to point out |
| --- | --- | --- |
| 1 | Open `http://127.0.0.1:8000` signed out | The app asks for an account before showing anything |
| 2 | As `bala`, open the home page | One width compared across two PDFs, with both source regions highlighted |
| 3 | Open **Package audit**. Name the package. Add `schedule.pdf`, `drawing.pdf`, `boq_lines.pdf` and `boq_subtotals.pdf` to the matching inputs | Each input states the columns it expects |
| 4 | Open **Reading and comparison settings** and enter `Main` under alignments that must have no gaps. Select **Read the PDFs** | The schedule uses headers such as `Chainage From`, which the reader maps to its own columns |
| 5 | On the draft page, compare the rows with the PDFs | Page links open the original sources. The drawing rows come from labelled annotations on three cross-sections |
| 6 | Tick **Include** on all four tables and select **Run the 15 checks**. If the Docling extras are installed, tables it read in full already show **Included** | Nothing read without Docling is audited until a person accepts it |
| 7 | Expand the four failed checks | See the table below |
| 8 | Expand an inconclusive check, such as **Bridge ID mismatch** | A missing input is reported as inconclusive. It is never reported as a pass |
| 9 | As `bala`, note that no reviewer form or report links are shown | Roles limit each account |
| 10 | As `asha`, open the same report URL, record **Confirmed discrepancy** with a rationale | The decision is saved under the signed-in account |
| 11 | Download **PDF report** and **Excel report** | Both carry the decision, the counts, and the evidence for each finding |
| 12 | Restart the app and reopen the report URL | The audit and the decision persist |

## The four planted defects

| Check | Finding | Where it comes from |
| --- | --- | --- |
| DPR-04 Gaps in continuous alignments | 200 m gap between S2 and S3 | S2 ends at 26+000 and S3 starts at 26+200 |
| DPR-06 Carriageway width mismatch | 7.0 m against 7.5 m for S1 | Schedule row S1 and the cross-section at CH. 24+500 |
| DPR-12 BOQ line extension | 55.00 recorded, 50.00 computed | Line E2: 10 × 5.00 |
| DPR-13 BOQ subtotal | 350.00 stated, 355.00 summed | Earthwork subtotal against its two lines |

`tests/test_upload_and_export.py` checks that the demo package produces exactly these four failures.

## Say this about the limits

- This demo uses synthetic documents. A [public NH-4A pilot](INTEGRATIONS.md#extraction-validation) recovered a 14-row underpass table from both the original PDF and an image-only copy. End-to-end validation on a complete real DPR package is still pending.
- The regulatory context shown for the bundled synthetic package is fictional. No IRC, MoRTH or NHAI text is loaded.
- Drawings are read from their labelled text. The app does not measure geometry.
- With Docling installed, tables are read by Docling and scanned pages can use OCR. This laptop demo uses the built-in text-layer reader.
