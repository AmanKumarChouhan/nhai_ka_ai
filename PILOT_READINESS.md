# MargDrishti AI pilot readiness

The pilot configuration is designed for a private deployment on one host with one Uvicorn worker and named accounts. The normal local workflow remains available, including the explicitly labeled synthetic demo. The engineering rules report discrepancies from inputs and configured tolerances. They do not make regulatory compliance determinations.

## 1. Benchmark an authorized DPR

Install `requirements-dev.txt`. For scans, also install `requirements-extraction.txt`, provision approved Docling model artifacts, and set `DPR_DOCLING_ARTIFACTS`.

Copy `ground_truth_template.json` outside Git. Under `documents`, map each available upload field to a PDF path relative to the package directory. The keys match the upload form. Under `cells`, provide the independently labeled normalized rows for each supplied document. Include the model's required fields and row identity. Use the column names shown on the upload page. Decimal strings are accepted. Use explicit nulls for cells that should be empty. Repeated row identities are matched in source order and counted separately, including intentional duplicate BOQ lines.

Label every expected failed finding as a rule ID plus its exact key array. Segment widths use [alignment, segment_id], BOQ extensions use [section, line_id], and subtotals use [section]. The remaining checks use the key structure defined in `app/rules.py`. Keep the tolerance and continuous alignment settings consistent between the annotation guide and the run.

```sh
python -m scripts.evaluate_dpr /approved/dpr /approved/truth.json /approved/evaluation
```

The evaluator runs upload, extraction, draft audit, review, and both exports in a temporary isolated app. It scores extracted candidate rows before corrections. It reports labeled cell accuracy, missing/extra rows, duplicate identities, rule precision/recall/F1, inconclusive counts, runtime, and document hashes. Report both files with the parser configuration and the scope of labeled data. Use encrypted scratch storage for real packages. Independently verify the labels and redact release evidence as required.

### Reproduce the synthetic benchmark

```sh
python -m scripts.make_demo_package artifacts/demo-package
python -m scripts.evaluate_dpr artifacts/demo-package tests/fixtures/dpr_demo_truth.json artifacts/demo-evaluation
```

The reference labels cover the visible fields in the generated PDFs. The drawing annotations contain widths and a chainage marker but no segment bounds. On the text-layer baseline, the benchmark matched 46 of 46 labeled cells and detected all four planted defects with zero false positives. This benchmark covers the demo fixture.

## 2. Load authorized regulatory text

The bundled fictional clauses can be reached only through the explicit local demo or the isolated live synthetic script. Pilot mode disables the demo and accepts only the verified external corpus schema via `DPR_CORPUS_PATH`.

Prepare a JSON object with a `name` and `clauses` array. Fill every required field with verified material.

| Required field | Value |
| --- | --- |
| `standard_code` | Exactly `IRC`, `MoRTH`, or `NHAI` |
| `clause_number`, `version` | Authority's clause identifier (qualify it by publication when needed) and edition identifier |
| `effective_date` | ISO date when the clause becomes applicable |
| `source_document`, `source_page` | Authorized document identifier and one-based page |
| `verified_by` | Named verifier or accountable identifier |
| `text`, `title`, `scope` | Verbatim text, title, and exact project applicability scope |

Optional fields are `rule_ids`, `effective_until` (exclusive), and `supersedes` (pairs of standard-prefixed clause identifier and version). The tool validates the data and citation references. A reviewer must verify the text, its source, authorization, and applicability before signing off.

```sh
python -m scripts.ingest_corpus /approved/submission.json /protected/corpus.json
```

## 3. Sign off engineering rules

Regenerate `docs/engineering_rules_audit.csv` with `python -m scripts.export_engineering_rules`. Give the CSV to a domain engineer. Review all 15 rows and complete the four sign-off fields. Severity is currently unassigned. Zero defaults and BOQ rounding reflect the implementation. An approved tolerance in the CSV does not change runtime behavior.

## 4. Review document extraction

The text reader supports column headers on two lines. Both readers can propose headerless continuations when page order, column alignment and row shape support that interpretation. Inferred continuation, partial, annotation and fallback results carry a manual verification warning. The scores are conservative heuristics. Inspect the source pages before accepting rows, especially for OCR, scanned drawings, unexpected layouts, and tables interrupted by prose. General drawing geometry remains outside the supported scope.

## 5. Deploy and verify the pilot

1. Provision a private Linux host with an encrypted data volume. Place all SQLite files, temporary upload files, proxy body staging, and backups on approved encrypted storage. Use a fresh pilot data directory to avoid carrying synthetic or legacy project data into the pilot. Provision separate protected storage for the corpus and key management outside the app.
2. Create a restricted service account and precreate its data directory. Set the variables below in the service environment. Adapt `deploy/pilot.env.example` and `deploy/dpr-pilot.service` to the host. Run one worker. Keep the app port private and trust proxy headers only from the local proxy.
3. Install `deploy/nginx.conf`, replace the host/certificate paths, create the encrypted proxy body directory with restricted permissions, run `nginx -t`, and reload. Use an approved TLS certificate and restrict network reachability to the pilot team.
4. Create named users with `python -m app.auth create NAME --roles ROLE`. Uploaders submit documents, reviewers record decisions, approvers independently approve resolved decisions and can export, and admins manage the deployment and accounts. The legacy exporter role can export approved reports in pilot mode. All signed-in users are members of the same trusted pilot workspace and can read its records.
5. Set `DPR_SMOKE_UPLOADER_USER`, `DPR_SMOKE_REVIEWER_USER` and `DPR_SMOKE_APPROVER_USER` to three dedicated accounts with single roles. Run `bash scripts/verify_pilot_readiness.sh https://dpr.example.org` from an authorized client. The script prompts for passwords unless the matching `_PASSWORD` variables are set. It creates an identifiable synthetic audit, verifies role separation, and downloads both exports. Run it on staging first.
6. Schedule the storage operations below and perform a restore drill before admitting real documents.

| Variable | Pilot setting |
| --- | --- |
| `DPR_PILOT` | `1` |
| `DPR_AUTH` | `on` or unset |
| `DPR_ALLOWED_HOSTS` | Pilot host name |
| `DPR_DATA_DIR` | Absolute path on the encrypted data volume |
| `DPR_ENCRYPTED_VOLUME` | `1` after the operator verifies volume encryption |
| `DPR_DOCUMENT_RETENTION_DAYS` | Positive, explicitly approved number of days |
| `DPR_CORPUS_PATH` | Verified corpus output when approved |
| `DPR_DOCLING_ARTIFACTS` | Approved local model artifact path when using OCR |
| `TMPDIR` | Approved private temporary directory on encrypted storage |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` for the supplied Nginx configuration |

```sh
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --proxy-headers --workers 1
python -m scripts.maintain_pilot_storage purge
python -m scripts.maintain_pilot_storage backup /approved/encrypted-backups
```

The encryption hook places the application data on operator-managed encrypted storage. The environment flag records provisioning and cannot verify the underlying encryption. Expiry immediately blocks access to original PDF files. The daily purge deletes those blobs and retains normalized rows, excerpts, findings, decisions and the audit journal. Set their retention, backup retention and any legal hold requirements at the host level before onboarding a pilot.

Backups use SQLite's online snapshot API, check integrity and include a SHA-256 manifest. Install the provided `deploy/dpr-maintenance.service` and timer after adapting the mount points, service account and paths. Enable the timer with `systemctl enable --now dpr-maintenance.timer`. The service uses the same environment as the application. For a coordinated snapshot of all three databases, stop application writes for the backup window. For a restore drill, run `python -m scripts.maintain_pilot_storage restore /approved/snapshot /approved/new-encrypted-directory`. The utility checks hashes and SQLite integrity before making the new directory available and rejects an existing destination. Start staging with that directory and confirm accounts, findings, approvals, and exports. For recovery, stop the service before switching to the validated restored directory. Keep backups access restricted and apply their own retention.

Review, approval and export events are append-only in the application database. SQLite triggers block ordinary updates, deletes and replacements. For protection against privileged host administrators, retain independent copies in approved append-only or WORM storage. Export events include the account, run, format, approval state, timestamp and SHA-256 of the generated bytes.

## Local release verification

- Regression suite passed with 81 tests. Four optional Docling/OCR tests were skipped.
- A loopback smoke test through Nginx and Uvicorn verified the HTTP-to-HTTPS redirect, session cookie flags, upload, independent approval, both exports, and all four journal events from that run.
- The backup and verified restore recovered the reviewer decision and independent approval. This drill used synthetic data and a local certificate.

## Gates before using real DPRs

Record a real package benchmark, signed engineering rule inventory, approved corpus and verifier records where regulatory evidence is in scope, and a successful smoke and restore drill on the authorized host. Confirm account ownership, single workspace access, retention and publication controls with the pilot sponsor.
