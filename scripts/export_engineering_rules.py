"""Export implemented rule behavior for engineering review and sign-off."""
import argparse
import csv
from pathlib import Path

from app.package_models import Tolerances
from app.rules import CENT, RULES

DEFAULTS = Tolerances()
DIMENSION = f"dimension_m (default {DEFAULTS.dimension_m})"
MONEY = f"money (default {DEFAULTS.money})"
RULE_DETAILS = {
    "DPR-01": ("None", "Each schedule row must have both bounds and both widths."),
    "DPR-02": ("Strict start < end", "Check available schedule and drawing ranges. Missing bounds are inconclusive."),
    "DPR-03": ("Overlap > 0 m", "Compare ordered valid schedule ranges within each alignment."),
    "DPR-04": ("Gap > 0 m", "Check only alignments explicitly declared continuous, with valid ranges."),
    "DPR-05": (f"chainage_m (default {DEFAULTS.chainage_m})", "One matching segment per source. Compare start and end independently."),
    "DPR-06": (DIMENSION, "One matching segment per source, with carriageway widths."),
    "DPR-07": (DIMENSION, "One matching segment per source, with shoulder widths."),
    "DPR-08": ("Exact ID equality", "Match bridge records by alignment, location and kind. Both IDs required."),
    "DPR-09": ("Exact ID equality", "Match culvert records by alignment, location and kind. Both IDs required."),
    "DPR-10": (DIMENSION, "Compare length, width and height for unique matching structures when present."),
    "DPR-11": ("One counterpart", "Missing entries fail only when both structure inputs are supplied."),
    "DPR-12": (f"{MONEY}; round quantity × rate to INR {CENT}, half up", "Each BOQ line needs quantity, rate and stated amount."),
    "DPR-13": (MONEY, "One stated subtotal and unique BOQ lines with amounts per section."),
    "DPR-14": ("Count > 1", "Group lines by section and line ID."),
    "DPR-15": (f"quantity (default {DEFAULTS.quantity})", "Compare summed unique BOQ lines to one reported quantity per section and item, in a common unit."),
}


def export(path: Path):
    if set(RULE_DETAILS) != {rule.id for rule in RULES}:
        raise ValueError("Engineering sign-off descriptions are out of sync with the rule registry.")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file, lineterminator="\n")
        writer.writerow(["Rule ID", "Name", "Required Inputs", "Hardcoded Tolerances/Thresholds",
                         "Applicability Logic", "Severity", "Verified_By", "Approved_Tolerance",
                         "Official_Citation", "Signoff_Date"])
        for rule in RULES:
            inputs = ", ".join(rule.inputs)
            if rule.id == "DPR-02":
                inputs += " (drawing also checked when supplied)"
            writer.writerow([rule.id, rule.title, inputs, *RULE_DETAILS[rule.id],
                             "Unassigned", "", "", "", ""])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, nargs="?", default=Path("docs/engineering_rules_audit.csv"))
    export(parser.parse_args().output)
