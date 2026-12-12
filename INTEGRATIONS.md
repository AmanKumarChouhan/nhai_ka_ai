# Upstream integrations

The package audit keeps the existing FastAPI app. Three upstreams supply executable dependencies or a service adapter. Three supply architecture that is implemented in project-owned code.

| Upstream | Integrated behavior | Reference or version |
| --- | --- | --- |
| [Complyra](https://github.com/weiguangli-io/complyra) | The package workflow follows its approval-request and reviewer-decision pattern. LangGraph persists the draft in SQLite. The append-only journal records the reviewer decision, rationale and timestamp independently of the checkpoint. | Reviewed commit `93c61cafffa4d87440ef31a1a8c22ccc08a43533`, MIT. The app retains its local, self-entered reviewer identity. |
| [BIM-Lawyer](https://github.com/MayconAlvesss/BIM-Lawyer) | The rule engine applies a strategy registry to typed engineering records. It implements 15 DPR checks with versioned output and evidence. | Reviewed commit `11d324a4d102b8c11ce33cdade6ab73367fa8c59`, MIT. Building rules and geometry dependencies stay upstream. |
| [Docling](https://github.com/docling-project/docling) | The PDF extract endpoint maps tables to typed DPR records and retains page and box references. Pass `ocr=true` for scans. | Python package `docling==2.158.0`. Code is MIT. OCR and layout weights have separate terms. |
| [LangExtract](https://github.com/google/langextract) | Optional fallback for semicolon-delimited, labelled text in a PDF. Uses the loopback Ollama provider and accepts only exact source spans that satisfy the record schema. | Python package `langextract==1.7.2`, Apache-2.0. Set `DPR_OLLAMA_MODEL` to a model available on the same machine. |
| [RAGFlow](https://github.com/infiniflow/ragflow) | Optional fallback for pre-parsed DeepDoc chunks. Checks the server PDF against the submitted file, reads tables and positions, and maps them into the same record schema. | RAGFlow [HTTP API](https://ragflow.io/docs/http_api_reference), Apache-2.0. Configure `DPR_RAGFLOW_URL`, `DPR_RAGFLOW_TOKEN` and `DPR_RAGFLOW_DATASET` on the server. |
| [Regulations-Tracking-RAG-System](https://github.com/pkprajapati7402/Regulations-Tracking-RAG-System) | The local clause index adapts its version filtering, sparse and fuzzy ranking fusion, and citation checks. It filters by scope and date, handles explicit supersession, and returns exact quotes with source pages. | Reviewed commit `d64387d628c4d97883a3274da3aab9d2889090ae`. The upstream README states MIT. The implementation reuses the design and carries no upstream source or financial corpus. |

## Local setup

Install `requirements.txt` to run the checks and review UI. Install `requirements-extraction.txt` for PDF extraction. The first Docling run needs its layout and table model artifacts. After provisioning the artifacts, set `DPR_DOCLING_ARTIFACTS` to use an approved local model directory.

Use an approved RAGFlow instance with a dataset configured for DeepDoc. Upload and parse the PDF there ahead of time. Supply its `ragflow_document` ID to the extract endpoint to allow fallback when Docling yields no usable rows. The app only retrieves data from the configured service and verifies it matches the uploaded bytes. For local Ollama, pass `use_langextract=true` to allow grounding when table extraction yields no usable rows.

Set `DPR_CORPUS_PATH` to a local JSON corpus of authorized clauses. Validate it with the [verified ingestion workflow](PILOT_READINESS.md#2-load-authorized-regulatory-text). Supply `applicable_on` and an exact `regulatory_scope` on the audit request. Match source editions and applicability during corpus curation. Regulatory context supports review, while the 15 rule decisions come from input comparisons and explicit tolerances.

## Run the live synthetic audit

1. Start Ollama at `127.0.0.1:11434` and run `ollama pull qwen2.5:0.5b`. Pull `nomic-embed-text` on the Ollama instance used by RAGFlow if you want to keep embeddings local.
2. Start RAGFlow `v1.1.0` using its [Docker Compose setup](https://ragflow.io/docs/). The local smoke test uses the Infinity document engine (`DOC_ENGINE=infinity`). Create a private dataset with the General parser and DeepDoc PDF extraction. Set the dataset's embedding model to `nomic-embed-text` or another configured model. For a shared Compose network, the Ollama provider URL is typically `http://ollama:11434`. Create a RAGFlow API key and copy the dataset ID.
3. Install both sets of dependencies and run the check. This PowerShell example uses a RAGFlow HTTP endpoint published on the same machine. Use `export` to set the same environment variables on macOS or Linux.

   ```powershell
   python -m pip install -r requirements-dev.txt -r requirements-extraction.txt
   $env:DPR_OLLAMA_MODEL = 'qwen2.5:0.5b'
   $env:DPR_RAGFLOW_URL = 'http://127.0.0.1:9388'
   $env:DPR_RAGFLOW_DATASET = '<private synthetic dataset ID>'
   $env:DPR_RAGFLOW_TOKEN = '<RAGFlow API key>'
   python -m scripts.live_audit
   ```

The command generates seven synthetic PDFs and uploads the scanned schedule to the configured dataset. It sends the other PDFs through the app's extraction API, verifies every extracted row, checks all 15 rules and the current synthetic clause, then reopens the audit and records a simulated reviewer decision. The report and both highlighted width sources go under `data/live/runs/`. Use a dataset dedicated to synthetic tests, since each run adds a document.

## Extraction validation

Set `DPR_TEST_DOCLING=1` and run `python -m pytest -q` after installing the development and extraction dependencies. The extraction tests include a born-digital table, an image-only scan, and a mixed three-page annex with reordered columns and an unrelated cover table. They check values, page numbers, and source boxes. The BOQ regression checks repeated headers and Indian digit grouping.

The public NH-4A pilot used pages 14–16 of the executive summary and an image-only copy of page 15. Docling recovered the 14-row underpass table in both versions, including the sampled chainages and dimensions. The continuation on page 16 was grouped with nearby prose. The audit's typed rules cover bridges and culverts, so the VUP and LVUP table was checked at the extraction layer. A complete project package with paired schedules, drawings and BOQs is still needed to measure accuracy on real engineering findings. [NHAI NH-4A executive summary](https://nhai.gov.in/nhai/sites/default/files/tender/OtherDocuments/4_ExecutiveSummary.pdf)
