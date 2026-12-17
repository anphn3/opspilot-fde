"""Citation verification: a citation is kept only if its quote really occurs in a retrieved chunk."""

from __future__ import annotations

from typing import Any

from opspilot.agent.outputs import Citation
from opspilot.core.injection import canonical_text
from opspilot.core.pii import PIIVault
from opspilot.retrieval.search import RetrievedChunk


def _normalize(text: str) -> str:
    # The model saw escaped text (entities, invisible characters removed, brackets folded): compare quotes and
    # chunks in the same canonical form so a faithful quote of messy source text still verifies.
    return canonical_text(text)


async def verify_citations(
    citations: list[Citation],
    refs: list[tuple[str, RetrievedChunk]],
    vault: PIIVault,
    tenant_id: str,
) -> tuple[list[dict[str, Any]], int]:
    """Returns (verified citations enriched with chunk ids, number rejected)."""
    verified: list[dict[str, Any]] = []
    rejected = 0
    by_ref = dict(refs)
    for item in citations:
        quote = _normalize(await vault.detokenize_text(tenant_id, item.quote))
        candidates = (
            [by_ref[item.ref]] if item.ref in by_ref and by_ref[item.ref].doc_id == item.doc_id else []
        )
        candidates += [chunk for _, chunk in refs if chunk.doc_id == item.doc_id and chunk not in candidates]
        match = next((chunk for chunk in candidates if quote and quote in _normalize(chunk.content)), None)
        if match is None:
            rejected += 1
            continue
        verified.append(
            {
                "doc_id": match.doc_id,
                "doc_title": match.doc_title,
                "page": match.page_number,
                "section": match.section,
                "chunk_id": match.chunk_id,
                "quote": item.quote,
                "version_status": match.version_status,
            }
        )
    return verified, rejected
