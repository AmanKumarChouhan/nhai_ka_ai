"""Normalized inputs and evidence for a DPR package audit."""

from datetime import date
from decimal import Decimal
import re
from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StringConstraints, field_validator, model_validator

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=180)]
Measure = Annotated[Decimal, Field(ge=0, max_digits=18, decimal_places=6)]
Money = Annotated[Decimal, Field(ge=0, max_digits=24, decimal_places=2)]


def parse_chainage(value: object) -> object:
    if isinstance(value, str):
        match = re.fullmatch(r"(?:KM\s+)?(\d+)\+(\d{3})", value.strip(), re.IGNORECASE)
        if match:
            return 1000 * int(match[1]) + int(match[2])
    return value


Chainage = Annotated[int, Field(strict=True, ge=0, le=100_000_000), BeforeValidator(parse_chainage)]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class EvidenceRef(Input):
    document: Name
    page: int | None = Field(default=None, ge=1)
    # left, top, right, bottom in page points from the upper-left.
    box: tuple[float, float, float, float] | None = None
    text: str | None = Field(default=None, max_length=8000)

    @model_validator(mode="after")
    def check_box(self):
        if self.box is not None:
            left, top, right, bottom = self.box
            if self.page is None or not (0 <= left < right < float("inf")
                                         and 0 <= top < bottom < float("inf")):
                raise ValueError("A source box needs a page and finite, ordered coordinates.")
        return self


class Sourced(Input):
    evidence: list[EvidenceRef] = Field(default_factory=list, max_length=20)


class Segment(Sourced):
    alignment: Name
    segment_id: Name
    start_m: Chainage | None = None
    end_m: Chainage | None = None
    carriageway_m: Measure | None = None
    shoulder_m: Measure | None = None
    paved_width_m: Measure | None = None

    @property
    def key(self) -> tuple[str, str]:
        return self.alignment, self.segment_id


class Structure(Sourced):
    alignment: Name
    # A stable schedule/drawing reference, independent of the identifier being checked.
    location_id: Name
    kind: Literal["bridge", "culvert"]
    structure_id: Name | None = None
    length_m: Measure | None = None
    width_m: Measure | None = None
    height_m: Measure | None = None

    @property
    def key(self) -> tuple[str, str, str]:
        return self.alignment, self.location_id, self.kind


class Quantity(Sourced):
    section: Name
    item_code: Name
    unit: Name | None = None
    quantity: Measure | None = None

    @property
    def key(self) -> tuple[str, str]:
        return self.section, self.item_code


class BoqLine(Quantity):
    line_id: Name
    rate: Measure | None = None
    amount: Money | None = None

    @property
    def line_key(self) -> tuple[str, str]:
        return self.section, self.line_id


class BoqSubtotal(Sourced):
    section: Name
    amount: Money | None = None


class Tolerances(Input):
    chainage_m: Chainage = 0
    dimension_m: Measure = Decimal("0")
    quantity: Measure = Decimal("0")
    money: Money = Decimal("0")


class AuditPackage(Input):
    name: Name
    schedule: list[Segment] | None = None
    drawing: list[Segment] | None = None
    scheduled_structures: list[Structure] | None = None
    drawn_structures: list[Structure] | None = None
    boq_lines: list[BoqLine] | None = None
    boq_subtotals: list[BoqSubtotal] | None = None
    reported_quantities: list[Quantity] | None = None
    continuous_alignments: list[Name] = Field(default_factory=list)
    tolerances: Tolerances = Field(default_factory=Tolerances)
    applicable_on: date | None = None
    regulatory_scope: Name | None = None

    @field_validator("continuous_alignments")
    @classmethod
    def unique_alignments(cls, alignments: list[str]) -> list[str]:
        return list(dict.fromkeys(alignments))


class Finding(BaseModel):
    rule_id: str
    key: tuple[str, ...]
    status: Literal["pass", "fail", "inconclusive", "not_applicable"]
    message: str
    evidence: list[EvidenceRef]
