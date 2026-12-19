"""Pluggable rerankers applied to the fused candidate pool (RERANKER_PROVIDER=keyword|cross_encoder|none).

* `KeywordCoverageReranker` is a cheap, deterministic heuristic: it blends the fused RRF score with query-term
  coverage and exact identifier hits (invoice numbers, service names). It keeps CI reproducible, but it only
  sees shared words.
* `CrossEncoderReranker` is a real cross-encoder (`Xenova/ms-marco-MiniLM-L-6-v2`, an ONNX export of the
  MS MARCO MiniLM-L6 reranker) run locally on CPU by `fastembed`: it reads query and passage together and
  scores relevance, which is what lets paraphrased questions find their passage. Optional extra
  (`pip install opspilot[neural]`), imported lazily, weights (~80 MB) downloaded on first use.

Rerankers only reorder the candidates that the RBAC-filtered retrieval already returned; they never widen it.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Protocol, TypeVar

from opspilot.core.errors import ConfigError
from opspilot.retrieval.tokenize import content_terms, normalize, raw_tokens

DEFAULT_CROSS_ENCODER_MODEL = "Xenova/ms-marco-MiniLM-L-6-v2"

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


class CrossEncoderReranker:
    """Scores every (query, candidate) pair with a cross-encoder and sorts by that score.

    `max_candidates` bounds CPU cost: only the best candidates by fused RRF are scored, the rest keep their RRF
    order behind them. The model loads lazily under a lock; a preloaded model object with fastembed's
    `rerank(query, documents)` interface can be injected (tests use a stub).
    """

    def __init__(
        self,
        model_name: str = DEFAULT_CROSS_ENCODER_MODEL,
        *,
        cache_dir: Path | None = None,
        threads: int | None = None,
        max_candidates: int = 50,
        model: Any | None = None,
    ) -> None:
        if max_candidates < 1:
            raise ValueError("max_candidates must be at least 1")
        self._model_name = model_name
        self._cache_dir = cache_dir
        self._threads = threads
        self._max_candidates = max_candidates
        self._model = model
        self._lock = threading.Lock()

    @property
    def name(self) -> str:
        return f"cross-encoder:{self._model_name}"

    def _load(self) -> Any:
        if self._model is not None:
            return self._model
        with self._lock:
            if self._model is None:
                try:
                    from fastembed.rerank.cross_encoder import TextCrossEncoder
                except ImportError as exc:
                    raise ConfigError(
                        "RERANKER_PROVIDER=cross_encoder requires the neural extra: "
                        "pip install 'opspilot[neural]' (fastembed + ONNX Runtime)"
                    ) from exc
                supported = {m["model"] for m in TextCrossEncoder.list_supported_models()}
                if self._model_name not in supported:
                    raise ConfigError(f"fastembed does not provide cross-encoder {self._model_name!r}")
                self._model = TextCrossEncoder(
                    model_name=self._model_name,
                    cache_dir=str(self._cache_dir) if self._cache_dir else None,
                    threads=self._threads,
                )
        return self._model

    def rerank(self, query: str, items: Sequence[R]) -> list[R]:
        if not items:
            return []
        by_rrf = sorted(items, key=lambda item: -item.rrf_score)
        head, tail = by_rrf[: self._max_candidates], by_rrf[self._max_candidates :]
        scores = [float(score) for score in self._load().rerank(query, [i.text_for_ranking for i in head])]
        if len(scores) != len(head):
            raise ConfigError(f"{self.name} returned {len(scores)} scores for {len(head)} candidates")
        for item, score in zip(head, scores, strict=True):
            item.rerank_score = score
        head.sort(key=lambda item: (-(item.rerank_score or 0.0), -item.rrf_score))
        return head + tail
