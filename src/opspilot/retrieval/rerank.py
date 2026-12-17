"""Pluggable rerankers applied to the fused candidate pool.

`KeywordCoverageReranker` is a cheap, deterministic stand-in for a cross-encoder: it blends the fused
RRF score with query-term coverage and exact identifier hits (invoice numbers, service names), which
is exactly where pure embedding similarity is weakest. Swap in a hosted cross-encoder by implementing
`Reranker`.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Protocol, TypeVar

from opspilot.retrieval.tokenize import content_terms, normalize, raw_tokens

_IDENTIFIER = re.compile(r"^(?=.*\d)(?=.*[a-z])[a-z0-9]+(?:[-_.][a-z0-9]+)+$|^[a-z]+(?:-[a-z]+)+$")


class Rankable(Protocol):
    @property
    def text_for_ranking(self) -> str: ...

    rrf_score: float
    rerank_score: float | None


R = TypeVar("R", bound=Rankable)


class Reranker(Protocol):
    @property
    def name(self) -> str: ...

    def rerank(self, query: str, items: Sequence[R]) -> list[R]: ...


def identifiers(text: str) -> set[str]:
    """Tokens that look like record identifiers (`inv-1001`, `vinv-3307`, `checkout-api`)."""
    return {token for token in raw_tokens(text) if _IDENTIFIER.match(token)}


class KeywordCoverageReranker:
    def __init__(
        self, *, rrf_weight: float = 0.55, coverage_weight: float = 0.35, identifier_weight: float = 0.10
    ) -> None:
        self._weights = (rrf_weight, coverage_weight, identifier_weight)

    @property
    def name(self) -> str:
        return "keyword-coverage-v1"

    def rerank(self, query: str, items: Sequence[R]) -> list[R]:
        if not items:
            return []
        query_terms = set(content_terms(query))
        query_ids = identifiers(query)
        top_rrf = max(item.rrf_score for item in items) or 1.0
        rrf_w, cov_w, id_w = self._weights
        for item in items:
            text = item.text_for_ranking
            terms = set(content_terms(text))
            coverage = len(query_terms & terms) / len(query_terms) if query_terms else 0.0
            id_hit = 1.0 if query_ids and query_ids & identifiers(normalize(text)) else 0.0
            item.rerank_score = rrf_w * (item.rrf_score / top_rrf) + cov_w * coverage + id_w * id_hit
        return sorted(items, key=lambda item: (-(item.rerank_score or 0.0), -item.rrf_score))
