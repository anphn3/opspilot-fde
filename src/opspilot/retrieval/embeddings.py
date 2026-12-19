"""Embedding providers (EMBEDDER_PROVIDER=hashing|fastembed).

* `HashingEmbedder` is a deterministic, dependency-free dense encoder (signed feature hashing of stemmed
  unigrams, bigrams and character trigrams, L2-normalized). It keeps CI and offline demos reproducible, but it
  is lexical at heart: it has no notion that "reimbursement" and "refund" mean the same thing.
* `FastEmbedEmbedder` is a real neural sentence encoder (`BAAI/bge-small-en-v1.5`, 384 dimensions, so it fills
  the same `vector(384)` column) run locally on CPU through ONNX Runtime by `fastembed`: no PyTorch, no API
  calls. It is an optional extra (`pip install opspilot[neural]`), imported lazily, and its weights (~67 MB)
  download on first use into the model cache directory.

Vectors from different embedders live in different spaces and must never be compared. Every chunk records the
`name` of the embedder that produced its vector; retrieval only scores chunks of the active embedder, and
startup refuses to serve a corpus indexed with another one (see `opspilot.retrieval.spaces`).
"""

from __future__ import annotations

import hashlib
import itertools
import math
import threading
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Protocol

from opspilot.core.errors import ConfigError
from opspilot.core.models import EMBEDDING_DIM
from opspilot.retrieval.tokenize import tokenize

DEFAULT_FASTEMBED_MODEL = "BAAI/bge-small-en-v1.5"
# BGE English v1.5 models are trained to embed short retrieval queries with this instruction (passages without
# it); see the model card. Applied by `embed_query` only.
BGE_QUERY_INSTRUCTION = "Represent this sentence for searching relevant passages: "


class Embedder(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def dim(self) -> int: ...

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """Passage vectors (what gets indexed)."""
        ...

    def embed_query(self, text: str) -> list[float]:
        """A query vector, comparable with `embed` output (asymmetric models encode queries differently)."""
        ...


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

    def embed_query(self, text: str) -> list[float]:
        return self.embed_one(text)


class FastEmbedEmbedder:
    """Local neural embeddings through `fastembed` (ONNX Runtime on CPU).

    The model loads on first use, not at construction, so building a container (or a test) never downloads
    weights; loading is guarded by a lock because the indexer embeds from worker threads. A preloaded model
    object can be injected (tests use a stub with fastembed's `embed` interface).
    """

    def __init__(
        self,
        model_name: str = DEFAULT_FASTEMBED_MODEL,
        *,
        cache_dir: Path | None = None,
        threads: int | None = None,
        batch_size: int = 64,
        query_instruction: str | None = None,
        model: Any | None = None,
    ) -> None:
        self._model_name = model_name
        self._cache_dir = cache_dir
        self._threads = threads
        self._batch_size = batch_size
        if query_instruction is None:
            query_instruction = BGE_QUERY_INSTRUCTION if model_name.startswith("BAAI/bge-") else ""
        self._query_instruction = query_instruction
        self._model = model
        self._lock = threading.Lock()

    @property
    def name(self) -> str:
        return f"fastembed:{self._model_name}"

    @property
    def dim(self) -> int:
        return EMBEDDING_DIM

    @property
    def model_name(self) -> str:
        return self._model_name

    def _load(self) -> Any:
        if self._model is not None:
            return self._model
        with self._lock:
            if self._model is None:
                fastembed = _import_fastembed("EMBEDDER_PROVIDER=fastembed")
                supported = {m["model"]: m for m in fastembed.TextEmbedding.list_supported_models()}
                spec = supported.get(self._model_name)
                if spec is None:
                    raise ConfigError(f"fastembed does not provide embedding model {self._model_name!r}")
                if int(spec["dim"]) != EMBEDDING_DIM:
                    raise ConfigError(
                        f"embedding model {self._model_name!r} has {spec['dim']} dimensions; "
                        f"the chunks.embedding column holds {EMBEDDING_DIM}"
                    )
                self._model = fastembed.TextEmbedding(
                    model_name=self._model_name,
                    cache_dir=str(self._cache_dir) if self._cache_dir else None,
                    threads=self._threads,
                )
        return self._model

    def _encode(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        vectors = [
            _unit([float(value) for value in vector])
            for vector in self._load().embed(list(texts), batch_size=self._batch_size)
        ]
        if any(len(vector) != EMBEDDING_DIM for vector in vectors):
            raise ConfigError(f"{self.name} returned vectors that are not {EMBEDDING_DIM}-dimensional")
        return vectors

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        return self._encode(texts)

    def embed_query(self, text: str) -> list[float]:
        return self._encode([self._query_instruction + text])[0]


def _unit(vector: list[float]) -> list[float]:
    norm = math.sqrt(sum(value * value for value in vector))
    return vector if norm == 0 else [value / norm for value in vector]


def _import_fastembed(feature: str) -> Any:
    try:
        import fastembed
    except ImportError as exc:
        raise ConfigError(
            f"{feature} requires the neural extra: pip install 'opspilot[neural]' (fastembed + ONNX Runtime)"
        ) from exc
    return fastembed


def cosine(left: Sequence[float], right: Sequence[float]) -> float:
    """Cosine similarity for already L2-normalized vectors (a dot product)."""
    return sum(a * b for a, b in zip(left, right, strict=True))
