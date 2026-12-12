"""Validate authorized clause submissions before making them available to retrieval."""
from datetime import date
from pathlib import Path
from typing import Literal

from pydantic import ConfigDict, Field, model_validator

from app.package_models import Input, Name
from app.regulations import Corpus
from app.rules import RULES


class VerifiedClause(Input):
    model_config = ConfigDict(strict=True, extra="forbid")

    standard_code: Literal["IRC", "MoRTH", "NHAI"]
    clause_number: Name
    effective_date: date
    version: Name
    source_document: Name
    verified_by: Name
    source_page: int = Field(strict=True, ge=1)
    text: str = Field(min_length=1, max_length=8000)
    title: Name
    scope: Name
    rule_ids: list[Name] = Field(default_factory=list)
    effective_until: date | None = None
    supersedes: list[tuple[Name, Name]] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_metadata(self):
        if self.scope.casefold() == "synthetic-demo":
            raise ValueError("The synthetic demo scope is reserved.")
        if set(self.rule_ids) - {rule.id for rule in RULES}:
            raise ValueError("Unknown engineering rule ID.")
        return self


class VerifiedCorpus(Input):
    name: Name
    clauses: list[VerifiedClause] = Field(min_length=1, max_length=5000)

    def index(self) -> Corpus:
        return Corpus.model_validate({
            "name": self.name,
            "clauses": [{
                "clause_id": f"{item.standard_code}:{item.clause_number}",
                "version": item.version, "scope": item.scope, "title": item.title,
                "standard_code": item.standard_code, "verified_by": item.verified_by,
                "effective_from": item.effective_date, "effective_until": item.effective_until,
                "rule_ids": item.rule_ids, "supersedes": item.supersedes,
                "source": {"document": item.source_document, "page": item.source_page, "text": item.text},
            } for item in self.clauses],
        })


def load_verified(path: Path) -> VerifiedCorpus:
    corpus = VerifiedCorpus.model_validate_json(path.read_bytes())
    corpus.index()  # Check version relationships, date ranges and exact quote availability.
    return corpus
