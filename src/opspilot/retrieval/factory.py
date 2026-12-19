"""Two env vars choose the retrieval models: EMBEDDER_PROVIDER=hashing|fastembed and
RERANKER_PROVIDER=keyword|cross_encoder|none. Defaults (hashing + keyword) need no model download, which keeps
tests and CI offline and deterministic; the neural providers need `pip install opspilot[neural]`."""

from __future__ import annotations

from opspilot.retrieval.embeddings import Embedder, FastEmbedEmbedder, HashingEmbedder
from opspilot.retrieval.rerank import CrossEncoderReranker, KeywordCoverageReranker, Reranker
from opspilot.settings import Settings


def build_embedder(settings: Settings) -> Embedder:
    if settings.embedder_provider == "fastembed":
        return FastEmbedEmbedder(settings.embedder_model, cache_dir=settings.model_cache_dir)
    return HashingEmbedder()


def build_reranker(settings: Settings) -> Reranker | None:
    if settings.reranker_provider == "cross_encoder":
        return CrossEncoderReranker(settings.reranker_model, cache_dir=settings.model_cache_dir)
    if settings.reranker_provider == "keyword":
        return KeywordCoverageReranker()
    return None
