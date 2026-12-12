"""Deterministic highway checks over normalized DPR records."""

from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP, localcontext
from typing import TypeVar

from app.package_models import AuditPackage, Finding, Segment, Sourced

RULESET_VERSION = "dpr@2"
CENT = Decimal("0.01")
Record = TypeVar("Record")
Key = tuple[str, ...]
Outcome = tuple[Key, str, str, tuple[Sourced, ...]]


def group(records: Iterable[Record], key: Callable[[Record], Key]) -> dict[Key, list[Record]]:
    groups = defaultdict(list)
    for record in records:
        groups[key(record)].append(record)
    return dict(groups)


def outcome(key: Key, status: str, message: str, *records: Sourced) -> Outcome:
    return key, status, message, records


def comparison(key: Key, left, right, tolerance, label: str, *records: Sourced) -> Outcome:
    if left is None or right is None:
        return outcome(key, "inconclusive", f"{label} needs a value from each source.", *records)
    difference = abs(left - right)
    status = "fail" if difference > tolerance else "pass"
    return outcome(key, status, f"{label}: {left} versus {right}, difference {difference}, tolerance {tolerance}.",
                   *records)


def required_schedule(package: AuditPackage) -> Iterable[Outcome]:
    for row in package.schedule or ():
        fields = ("start_m", "end_m", "carriageway_m", "shoulder_m")
        missing = [name for name in fields if getattr(row, name) is None]
        status = "fail" if missing else "pass"
        message = f"Missing schedule fields: {', '.join(missing)}." if missing else "Required fields are present."
        yield outcome(row.key, status, message, row)


def valid_range(row: Segment) -> bool:
    return row.start_m is not None and row.end_m is not None and row.start_m < row.end_m


def chainage_ranges(package: AuditPackage) -> Iterable[Outcome]:
    for source, rows in (("schedule", package.schedule), ("drawing", package.drawing)):
        for row in rows or ():
            key = (source, *row.key)
            if row.start_m is None or row.end_m is None:
                yield outcome(key, "inconclusive", "Both chainage bounds are required.", row)
            else:
                status = "pass" if valid_range(row) else "fail"
                yield outcome(key, status, f"Start {row.start_m} m must precede end {row.end_m} m.", row)


def continuity(package: AuditPackage, *, gaps: bool) -> Iterable[Outcome]:
    alignment_rows = group(package.schedule or (), lambda row: (row.alignment,))
    alignments = [(name,) for name in package.continuous_alignments] if gaps else list(alignment_rows)
    for key in sorted(alignments):
        rows = alignment_rows.get(key, [])
        if any(not valid_range(row) for row in rows) or not rows:
            # Valid rows can prove overlap even when another range is invalid.
            yield outcome(key, "inconclusive", "Alignment contains missing or invalid ranges.", *rows)
            if gaps:
                continue
        ordered = sorted((row for row in rows if valid_range(row)), key=lambda row: row.start_m)
        if len(ordered) < 2:
            continue
        frontier = ordered[0]
        for current in ordered[1:]:
            delta = current.start_m - frontier.end_m
            bad = delta > 0 if gaps else delta < 0
            label = "Gap" if gaps else "Overlap"
            size = delta if gaps else min(frontier.end_m, current.end_m) - current.start_m
            yield outcome((*key, frontier.segment_id, current.segment_id), "fail" if bad else "pass",
                          f"{label} length {max(0, size)} m.", frontier, current)
            if current.end_m > frontier.end_m:
                frontier = current


def counterparts(left, right, key_fn):
    left_groups, right_groups = group(left or (), key_fn), group(right or (), key_fn)
    for key in sorted(left_groups.keys() | right_groups.keys()):
        yield key, left_groups.get(key, []), right_groups.get(key, [])


def compare_segments(package: AuditPackage, field: str) -> Iterable[Outcome]:
    for key, left, right in counterparts(package.schedule, package.drawing, lambda row: row.key):
        if len(left) != 1 or len(right) != 1:
            yield outcome(key, "inconclusive", "Expected one matching segment in each source.", *left, *right)
            continue
        schedule, drawing = left[0], right[0]
        if field == "bounds":
            for name in ("start_m", "end_m"):
                yield comparison((*key, name), getattr(schedule, name), getattr(drawing, name),
                                 package.tolerances.chainage_m, f"{name} (m)", schedule, drawing)
            continue
        compare_paved = field == "carriageway_m" and (
            schedule.paved_width_m is not None or drawing.paved_width_m is not None)
        compare_field = not compare_paved or (
            schedule.carriageway_m is not None or drawing.carriageway_m is not None)
        if compare_field:
            yield comparison(key, getattr(schedule, field), getattr(drawing, field),
                             package.tolerances.dimension_m, f"{field} (m)", schedule, drawing)
        if compare_paved:
            paved_key = (*key, "paved_width_m") if compare_field else key
            yield comparison(paved_key, schedule.paved_width_m, drawing.paved_width_m,
                             package.tolerances.dimension_m, "Total paved width (m)", schedule, drawing)


def structure_checks(package: AuditPackage, field: str) -> Iterable[Outcome]:
    for key, left, right in counterparts(
        package.scheduled_structures, package.drawn_structures, lambda row: row.key
    ):
        if field in ("bridge", "culvert") and key[-1] != field:
            continue
        if len(left) > 1 or len(right) > 1:
            yield outcome(key, "inconclusive", "Structure references are ambiguous.", *left, *right)
            continue
        if field == "entries":
            present = bool(left and right)
            both_sources = package.scheduled_structures is not None and package.drawn_structures is not None
            status = "pass" if present else "fail" if both_sources else "inconclusive"
            message = "Structure appears in both sources." if present else "Structure has no counterpart."
            yield outcome(key, status, message, *left, *right)
            continue
        if not left or not right:
            yield outcome(key, "inconclusive", "Structure comparison needs both records.", *left, *right)
            continue
        a, b = left[0], right[0]
        if field == "dimensions":
            for name in ("length_m", "width_m", "height_m"):
                if getattr(a, name) is not None or getattr(b, name) is not None:
                    yield comparison((*key, name), getattr(a, name), getattr(b, name),
                                     package.tolerances.dimension_m, f"{name} (m)", a, b)
            if all(getattr(row, name) is None for row in (a, b) for name in ("length_m", "width_m", "height_m")):
                yield outcome(key, "inconclusive", "Both records lack dimensions.", a, b)
        elif a.structure_id is None or b.structure_id is None:
            yield outcome(key, "inconclusive", "Both structure identifiers are required.", a, b)
        else:
            status = "pass" if a.structure_id == b.structure_id else "fail"
            yield outcome(key, status, f"Structure ID: {a.structure_id} versus {b.structure_id}.", a, b)


def boq_extensions(package: AuditPackage) -> Iterable[Outcome]:
    for row in package.boq_lines or ():
        if row.quantity is None or row.rate is None:
            yield outcome(row.line_key, "inconclusive", "Quantity and rate are required.", row)
            continue
        with localcontext() as context:
            context.prec = 40
            computed = (row.quantity * row.rate).quantize(CENT, rounding=ROUND_HALF_UP)
        yield comparison(row.line_key, row.amount, computed, package.tolerances.money,
                         f"Recorded amount versus {row.quantity} × {row.rate} (INR)", row)


def boq_subtotals(package: AuditPackage) -> Iterable[Outcome]:
    for key, lines, totals in counterparts(
        package.boq_lines, package.boq_subtotals, lambda row: (row.section,)
    ):
        if (not lines or len(totals) != 1 or len({line.line_id for line in lines}) != len(lines)
                or any(line.amount is None for line in lines)):
            yield outcome(key, "inconclusive", "Subtotal needs unique lines, amounts and one stated total.",
                          *lines, *totals)
            continue
        expected = sum(line.amount for line in lines)
        yield comparison(key, totals[0].amount, expected, package.tolerances.money,
                         "Stated subtotal versus sum of line amounts (INR)", *lines, *totals)


def boq_duplicates(package: AuditPackage) -> Iterable[Outcome]:
    for key, lines in group(package.boq_lines or (), lambda row: row.line_key).items():
        yield outcome(key, "fail" if len(lines) > 1 else "pass",
                      f"{len(lines)} BOQ line(s) share this section and line ID.", *lines)


def cross_quantities(package: AuditPackage) -> Iterable[Outcome]:
    # Duplicate line IDs contaminate the comparison even across item codes.
    by_line = group(package.boq_lines or (), lambda row: row.line_key)
    for key, lines, report in counterparts(
        package.boq_lines, package.reported_quantities, lambda row: row.key
    ):
        records = (*lines, *report)
        units = {row.unit.casefold() if row.unit is not None else None for row in records}
        if (not lines or len(report) != 1 or len(units) != 1 or None in units
                or any(row.quantity is None for row in records)
                or any(len(by_line[line.line_key]) != 1 for line in lines)):
            yield outcome(key, "inconclusive", "Quantity comparison needs unique entries and one common unit.",
                          *records)
            continue
        expected = sum(row.quantity for row in lines)
        yield comparison(key, expected, report[0].quantity, package.tolerances.quantity,
                         f"BOQ quantity versus reported quantity ({report[0].unit})", *records)


@dataclass(frozen=True)
class Rule:
    id: str
    title: str
    evaluate: Callable[[AuditPackage], Iterable[Outcome]]
    inputs: tuple[str, ...]
    empty_status: str = "not_applicable"

    def run(self, package: AuditPackage) -> list[Finding]:
        outcomes = list(self.evaluate(package))
        if not outcomes:
            missing = [name for name in self.inputs if getattr(package, name) is None]
            status = "inconclusive" if missing else self.empty_status
            message = f"Missing input: {', '.join(missing)}." if missing else "No eligible records for this check."
            outcomes = [outcome((), status, message)]
        return [
            Finding(rule_id=self.id, key=key, status=status, message=message,
                    evidence=list(dict((ref.model_dump_json(), ref)
                                       for record in records for ref in record.evidence).values()))
            for key, status, message, records in outcomes
        ]


SEGMENTS = ("schedule", "drawing")
STRUCTURES = ("scheduled_structures", "drawn_structures")
RULES = (
    Rule("DPR-01", "Required schedule fields", required_schedule, ("schedule",), "inconclusive"),
    Rule("DPR-02", "Invalid chainage ranges", chainage_ranges, ("schedule",)),
    Rule("DPR-03", "Overlapping chainage ranges", lambda p: continuity(p, gaps=False), ("schedule",)),
    Rule("DPR-04", "Gaps in continuous alignments", lambda p: continuity(p, gaps=True), ("schedule",)),
    Rule("DPR-05", "Conflicting segment bounds", lambda p: compare_segments(p, "bounds"), SEGMENTS),
    Rule("DPR-06", "Carriageway width mismatch", lambda p: compare_segments(p, "carriageway_m"), SEGMENTS),
    Rule("DPR-07", "Shoulder width mismatch", lambda p: compare_segments(p, "shoulder_m"), SEGMENTS),
    Rule("DPR-08", "Bridge ID mismatch", lambda p: structure_checks(p, "bridge"), STRUCTURES),
    Rule("DPR-09", "Culvert ID mismatch", lambda p: structure_checks(p, "culvert"), STRUCTURES),
    Rule("DPR-10", "Structure dimensions", lambda p: structure_checks(p, "dimensions"), STRUCTURES),
    Rule("DPR-11", "Missing structure entries", lambda p: structure_checks(p, "entries"), STRUCTURES),
    Rule("DPR-12", "BOQ line extension", boq_extensions, ("boq_lines",)),
    Rule("DPR-13", "BOQ subtotal", boq_subtotals, ("boq_lines", "boq_subtotals")),
    Rule("DPR-14", "Duplicate BOQ entries", boq_duplicates, ("boq_lines",)),
    Rule("DPR-15", "Cross-document quantities", cross_quantities, ("boq_lines", "reported_quantities")),
)


def validate_package(package: AuditPackage) -> list[Finding]:
    return [finding for rule in RULES for finding in rule.run(package)]
