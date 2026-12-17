"""Okapi BM25 over an already-authorized candidate set.

Collection statistics (document frequency, average length) are computed over the caller's
authorized corpus only, so term statistics of documents a user cannot see never influence ranking
(a subtle side channel in shared-index designs).
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Sequence


class BM25:
    def __init__(self, documents: Sequence[Sequence[str]], *, k1: float = 1.5, b: float = 0.75) -> None:
        self._k1 = k1
        self._b = b
        self._freqs = [Counter(doc) for doc in documents]
        self._lengths = [len(doc) for doc in documents]
        self._avg_length = (sum(self._lengths) / len(self._lengths)) if self._lengths else 0.0
        document_frequency: Counter[str] = Counter()
        for freqs in self._freqs:
            document_frequency.update(freqs.keys())
        total = len(documents)
        self._idf = {
            term: math.log(1 + (total - df + 0.5) / (df + 0.5)) for term, df in document_frequency.items()
        }

    def scores(self, query: Sequence[str]) -> list[float]:
        terms = list(dict.fromkeys(query))
        results: list[float] = []
        for freqs, length in zip(self._freqs, self._lengths, strict=True):
            score = 0.0
            norm = self._k1 * (
                1 - self._b + self._b * (length / self._avg_length if self._avg_length else 0.0)
            )
            for term in terms:
                tf = freqs.get(term)
                if not tf:
                    continue
                score += self._idf[term] * (tf * (self._k1 + 1)) / (tf + norm)
            results.append(score)
        return results
