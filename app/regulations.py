"""Versioned clause retrieval inspired by the RBI Regulations Tracking RAG project."""

from collections import Counter, defaultdict
from datetime import date
from math import sqrt
import re
from typing import Self

from pydantic import Field, model_validator
from rank_bm25 import BM25Okapi

from app.package_models import EvidenceRef, Input, Name


class Clause(Input):
    clause_id: Name
    version: Name
    scope: Name
    effective_from: date
    effective_until: date | None = None
    supersedes: list[tuple[Name, Name]] = Field(default_factory=list)
    rule_ids: list[Name] = Field(default_factory=list)
    title: Name
    standard_code: str | None = None
    verified_by: Name | None = None
    source: EvidenceRef

    @property
    def key(self) -> tuple[str, str]:
        return self.clause_id, self.version

    @model_validator(mode="after")
    def validate_source(self) -> Self:
        if not self.source.text or not self.source.text.strip() or self.source.page is None:
            raise ValueError("A clause needs verbatim text and a source page.")
        if self.effective_until is not None and self.effective_until <= self.effective_from:
            raise ValueError("The exclusive end of applicability must follow the start.")
        return self


class Corpus(Input):
    name: Name
    clauses: list[Clause] = Field(max_length=5000)

    @model_validator(mode="after")
    def validate_versions(self) -> Self:
        versions = {clause.key: clause for clause in self.clauses}
        if len(versions) != len(self.clauses):
            raise ValueError("Clause/version pairs must be unique.")
        for clause in self.clauses:
            for key in clause.supersedes:
                prev = versions.get(key)
                if (prev is None or prev.scope != clause.scope
                        or prev.effective_from >= clause.effective_from):
                    raise ValueError(f"Invalid supersession from {clause.key} to {key}.")
        return self


class Citation(Input):
    clause_id: str
    version: str
    title: str
    effective_from: date
    quote: str
    standard_code: str | None = None
    verified_by: str | None = None
    source: EvidenceRef


def words(text: str) -> list[str]:
    return re.findall(r"\w+", text.casefold())


def trigrams(tokens: list[str]) -> Counter:
    text = " ".join(tokens)
    return Counter(text[i:i + 3] for i in range(len(text) - 2))


def cosine(a: Counter, b: Counter) -> float:
    if not a or not b:
        return 0.0
    dot = sum(count * b[gram] for gram, count in a.items())
    return dot / sqrt(sum(count ** 2 for count in a.values()) * sum(count ** 2 for count in b.values()))


def active_clauses(corpus: Corpus, as_of: date, scope: str) -> list[Clause]:
    eligible = [c for c in corpus.clauses if c.scope == scope and c.effective_from <= as_of]
    superseded = {key for clause in eligible for key in clause.supersedes}
    applicable = [c for c in eligible if c.key not in superseded
                  and (c.effective_until is None or as_of < c.effective_until)]
    counts = Counter(c.clause_id for c in applicable)
    return sorted((c for c in applicable if counts[c.clause_id] == 1), key=lambda c: c.key)


def verify_quote(clause: Clause, quote: str) -> bool:
    return bool(quote.strip() and quote in clause.source.text)


def citation(clause: Clause) -> Citation:
    quote = clause.source.text.strip()
    if not verify_quote(clause, quote):
        raise ValueError("Citation could not be verified against the configured source.")
    return Citation(clause_id=clause.clause_id, version=clause.version, title=clause.title,
                    effective_from=clause.effective_from, quote=quote, source=clause.source,
                    standard_code=clause.standard_code, verified_by=clause.verified_by)


def search(corpus: Corpus, query: str, as_of: date, scope: str, *, rule_id: str | None = None,
           limit: int = 5) -> list[Citation]:
    clauses = [c for c in active_clauses(corpus, as_of, scope)
               if rule_id is None or rule_id in c.rule_ids]
    tokens = words(query)
    if not clauses or not tokens:
        return []
    documents = [words(f"{c.title} {c.source.text}") for c in clauses]
    # BM25 can score a common query term at zero or below in a small corpus.
    # Retain actual term matches, then combine their ranks with trigram similarity.
    candidates = [i for i, document in enumerate(documents) if set(tokens).intersection(document)]
    lexical = BM25Okapi(documents).get_scores(tokens)
    query_grams = trigrams(tokens)
    fuzzy = {i: cosine(query_grams, trigrams(document)) for i, document in enumerate(documents)}
    rankings = (
        sorted(candidates, key=lambda i: (-lexical[i], i)),
        sorted((i for i, score in fuzzy.items() if score >= 0.17), key=lambda i: (-fuzzy[i], i)),
    )
    fused: dict[int, float] = defaultdict(float)
    for ranking in rankings:
        for rank, index in enumerate(ranking, start=1):
            fused[index] += 1 / (60 + rank)
    return [citation(clauses[i]) for i in sorted(fused, key=lambda i: (-fused[i], i))[:limit]]
