"""Embedding providers.

`HashingEmbedder` is a deterministic, dependency-free dense encoder (signed feature hashing of stemmed
unigrams, bigrams and character trigrams, L2-normalized). It keeps CI and offline demos reproducible
and is a drop-in for a hosted embedding model: anything implementing `Embedder` can replace it, as long
as `dim` matches the `vector(384)` column.
"""

from __future__ import annotations

import hashlib
import itertools
import math
from collections.abc import Sequence
from typing import Protocol

from opspilot.core.models import EMBEDDING_DIM
from opspilot.retrieval.tokenize import tokenize


class Embedder(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def dim(self) -> int: ...

    def embed(self, texts: Sequence[str]) -> list[list[float]]: ...


class HashingEmbedder:
    def __init__(self, dim: int = EMBEDDING_DIM) -> None:
        self._dim = dim

    @property
    def name(self) -> str:
        return f"hashing-v1-{self._dim}"

    @property
    def dim(self) -> int:
        return self._dim

    def _add(self, vector: list[float], feature: str, weight: float) -> None:
        digest = hashlib.blake2b(feature.encode(), digest_size=8).digest()
        index = int.from_bytes(digest[:4], "big") % self._dim
        vector[index] += weight if digest[4] & 1 else -weight

    def embed_one(self, text: str) -> list[float]:
        vector = [0.0] * self._dim
        tokens = tokenize(text)
        for token in tokens:
            self._add(vector, "u:" + token, 1.0)
            padded = f"#{token}#"
            for start in range(len(padded) - 2):
                self._add(vector, "c:" + padded[start : start + 3], 0.25)
        for left, right in itertools.pairwise(tokens):
            self._add(vector, f"b:{left} {right}", 0.5)
        norm = math.sqrt(sum(value * value for value in vector))
        if norm == 0:
            return vector
        return [value / norm for value in vector]

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return [self.embed_one(text) for text in texts]


def cosine(left: Sequence[float], right: Sequence[float]) -> float:
    """Cosine similarity for already L2-normalized vectors (a dot product)."""
    return sum(a * b for a, b in zip(left, right, strict=True))
