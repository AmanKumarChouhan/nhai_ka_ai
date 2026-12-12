"""Benchmark the actual upload, draft extraction and package audit routes."""
import argparse
from collections import Counter
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile
from time import perf_counter

from fastapi.testclient import TestClient
from pydantic import Field

from app.ingestion import RECORD_TYPES, Kind
from app.main import create_app
from app.package_models import Input, Tolerances
from app.rules import RULES, RULESET_VERSION

DATA_KEYS = dict(schedule=("alignment", "segment_id"), drawing=("alignment", "segment_id"),
                 scheduled_structures=("alignment", "location_id", "kind"),
                 drawn_structures=("alignment", "location_id", "kind"),
                 boq_lines=("section", "line_id"), boq_subtotals=("section",),
                 reported_quantities=("section", "item_code"))


class ExpectedFailure(Input):
    rule_id: str
    key: tuple[str, ...]


class Truth(Input):
    name: str
    documents: dict[Kind, str] = Field(min_length=1)
    cells: dict[Kind, list[dict]]
    failures: list[ExpectedFailure]
    continuous_alignments: list[str] = Field(default_factory=list)
    tolerances: Tolerances = Field(default_factory=Tolerances)
    ocr: bool = False


def index_rows(kind, rows, *, reference=False):
    fields = DATA_KEYS[kind]
    indexed = {}
    occurrences = Counter()
    for raw in rows:
        row = RECORD_TYPES[kind].model_validate(raw)
        # Compare numeric values as Decimal, preserving equivalence across formatting.
        normalized = row.model_dump(exclude={"evidence"})
        key = tuple(normalized[field] for field in fields)
        occurrences[key] += 1
        selected = raw.keys() if reference else normalized.keys()
        indexed[key, occurrences[key]] = {field: normalized[field] for field in selected if field != "evidence"}
    return indexed, {key for key, count in occurrences.items() if count > 1}


def score_cells(kind, expected, actual):
    truth, _ = index_rows(kind, expected, reference=True)
    found, duplicates = index_rows(kind, actual)
    correct = sum(count for key, cells in truth.items() if key in found
                  for count in [sum(found[key][field] == value for field, value in cells.items())])
    reference = sum(map(len, truth.values()))
    return {"correct": correct, "expected": reference, "accuracy": ratio(correct, reference),
            "missing_rows": len(truth.keys() - found.keys()),
            "unexpected_rows": len(found.keys() - truth.keys()), "duplicate_keys": len(duplicates)}


def ratio(numerator, denominator):
    return numerator / denominator if denominator else None


def scores(tp, fp, fn):
    return dict(tp=tp, fp=fp, fn=fn, precision=ratio(tp, tp + fp),
                recall=ratio(tp, tp + fn), f1=ratio(2 * tp, 2 * tp + fp + fn))


def require_status(response, status):
    if response.status_code != status:
        raise ValueError(f"{response.request.url.path}: expected HTTP {status}, got "
                         f"{response.status_code}: {response.text[:400]}")
    return response


def evaluate(directory: Path, truth: Truth):
    directory = directory.resolve()
    if truth.cells.keys() != truth.documents.keys():
        raise ValueError("Provide ground truth cells for every supplied document.")
    expected = {(entry.rule_id, entry.key) for entry in truth.failures}
    rule_ids = {rule.id for rule in RULES}
    if len(expected) != len(truth.failures) or any(rule not in rule_ids for rule, _ in expected):
        raise ValueError("Ground truth failures must be unique and reference known rules.")
    files, hashes = {}, {}
    for kind, relative in truth.documents.items():
        path = (directory / relative).resolve()
        if not path.is_relative_to(directory) or path.suffix.lower() != ".pdf":
            raise ValueError(f"Invalid PDF path for {kind}.")
        data = path.read_bytes()
        files[kind] = (path.name, data, "application/pdf")
        hashes[kind] = sha256(data).hexdigest()
    started = perf_counter()
    with tempfile.TemporaryDirectory() as work:
        with TestClient(create_app(db_path=Path(work) / "evaluation.sqlite3"),
                        base_url="http://localhost", follow_redirects=False) as client:
            tolerances = truth.tolerances
            upload = require_status(client.post("/package-audit/upload", files=files, data={
                "name": truth.name, "ocr": str(truth.ocr).lower(),
                "continuous_alignments": ",".join(truth.continuous_alignments),
                "chainage_tolerance_m": str(tolerances.chainage_m),
                "dimension_tolerance_m": str(tolerances.dimension_m),
                "quantity_tolerance": str(tolerances.quantity), "money_tolerance": str(tolerances.money),
            }), 303)
            draft_id = upload.headers["location"].rsplit("/", 1)[-1]
            draft = require_status(client.get(f"/api/drafts/{draft_id}"), 200).json()
            # Evaluate the candidate rows without corrections. This opt-in is isolated to the benchmark.
            if any(doc["rows"] for doc in draft["documents"].values()):
                run = require_status(client.post(f"/package-audit/drafts/{draft_id}/audit",
                                                 data={"include": list(files)}), 303)
                run_id = run.headers["location"].rsplit("/", 1)[-1]
                audit = require_status(client.get(f"/api/audits/{run_id}"), 200).json()
            else:
                run = require_status(client.post("/api/audits", json=draft["settings"]), 201)
                audit = run.json()
            require_status(client.post(f'/api/audits/{audit["id"]}/review', json={
                "reviewer": "Benchmark runner", "decision": "clarification_requested",
                "rationale": "Automated evaluation only.",
            }), 200)
            for extension in ("pdf", "xlsx"):
                require_status(client.get(f'/api/audits/{audit["id"]}/export.{extension}'), 200)
    predicted = {(item["rule_id"], tuple(item["key"])) for item in audit["findings"]
                 if item["status"] == "fail"}
    extraction = {kind: score_cells(kind, rows, draft["documents"][kind]["rows"])
                  for kind, rows in truth.cells.items()}
    rules = {}
    for rule in RULES:
        wanted = {key for rule_id, key in expected if rule_id == rule.id}
        got = {key for rule_id, key in predicted if rule_id == rule.id}
        rules[rule.id] = {**scores(len(wanted & got), len(got - wanted), len(wanted - got)),
                          "statuses": dict(Counter(item["status"] for item in audit["findings"]
                                                   if item["rule_id"] == rule.id))}
    return {"ruleset": RULESET_VERSION, "runtime_seconds": round(perf_counter() - started, 3),
            "sha256": hashes, "ocr_requested": truth.ocr, "extraction": extraction,
            "cell_accuracy": ratio(sum(row["correct"] for row in extraction.values()),
                                   sum(row["expected"] for row in extraction.values())),
            "rules": rules, "micro": scores(len(expected & predicted), len(predicted - expected),
                                            len(expected - predicted)),
            "documents": {k: {"adapters": d["adapters"], "issue_count": len(d["issues"]),
                              "confidence": d.get("confidence")}
                          for k, d in draft["documents"].items()}}


def markdown(metrics):
    def percent(value):
        return "N/A" if value is None else f"{value:.1%}"

    lines = ["# DPR evaluation report", "", f"Ruleset **{metrics['ruleset']}**",
             f"Runtime **{metrics['runtime_seconds']} seconds**",
             f"Cell accuracy **{percent(metrics['cell_accuracy'])}**", "",
             "| Document kind | Correct cells | Expected cells | Accuracy | Missing rows | Extra rows | Duplicate keys |",
             "|---|---:|---:|---:|---:|---:|---:|"]
    for kind, row in metrics["extraction"].items():
        lines.append(f"| {kind} | {row['correct']} | {row['expected']} | {percent(row['accuracy'])} | "
                     f"{row['missing_rows']} | {row['unexpected_rows']} | {row['duplicate_keys']} |")
    lines += ["", "| Rule | TP | FP | FN | Precision | Recall | F1 | Inconclusive |",
              "|---|---:|---:|---:|---:|---:|---:|---:|"]
    for key, row in [*metrics["rules"].items(), ("Overall (micro)", metrics["micro"])]:
        values = [row["tp"], row["fp"], row["fn"], *(percent(row[k]) for k in ("precision", "recall", "f1")),
                  row.get("statuses", {}).get("inconclusive", 0) if key in metrics["rules"] else "-"]
        lines.append("| " + " | ".join(map(str, [key, *values])) + " |")
    lines += ["", "## Input provenance", "", f"OCR requested **{metrics['ocr_requested']}**", "",
              "| Document kind | Extraction adapters | Issues | SHA-256 |",
              "|---|---|---:|---|"]
    for kind, document in metrics["documents"].items():
        adapters = ", ".join(document["adapters"]) or "None"
        lines.append(f"| {kind} | {adapters} | {document['issue_count']} | `{metrics['sha256'][kind]}` |")
    lines += ["", "Cell accuracy uses labeled reference cells. Extra rows are counted separately. Rule scores use",
              "failed findings keyed by rule and record. Inconclusive findings never count as detected failures.",
              "N/A indicates a zero denominator. Results apply to this labeled package and parser configuration.", ""]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("truth", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    if os.environ.get("DPR_PILOT") == "1":
        parser.error("Run isolated benchmarks outside the pilot process.")
    truth = Truth.model_validate_json(args.truth.read_bytes())
    metrics = evaluate(args.directory, truth)
    args.output.mkdir(parents=True, exist_ok=True)
    (args.output / "evaluation.json").write_text(json.dumps(metrics, indent=2) + "\n", encoding="utf-8")
    (args.output / "evaluation.md").write_text(markdown(metrics), encoding="utf-8")


if __name__ == "__main__":
    main()
