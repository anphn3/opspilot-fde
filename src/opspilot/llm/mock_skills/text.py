"""Text helpers shared by MockLLM skills: sentence splitting, money parsing, version selection, citations."""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import date
from typing import Any

from opspilot.llm.prompt_contract import PromptDocument
from opspilot.retrieval.tokenize import tokenize

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9$(\"'`•|])|\n+")
MONEY = re.compile(r"\$\s?([0-9][0-9,]*(?:\.[0-9]{1,2})?)")
SERVICE_TOKEN = re.compile(r"\b[a-z][a-z0-9]*(?:-[a-z0-9]+)+\b")
SERVICE_SUFFIXES = frozenset(
    {
        "api",
        "service",
        "db",
        "cache",
        "worker",
        "batch",
        "indexer",
        "sandbox",
        "gateway",
        "sync",
        "queue",
        "proxy",
        "server",
    }
)


def sentences(text: str) -> list[str]:
    """Exact substrings of `text` (only separator whitespace is removed) - safe to quote verbatim."""
    return [part.strip() for part in _SENTENCE_SPLIT.split(text) if part and part.strip()]


def money(text: str) -> float | None:
    match = MONEY.search(text)
    return float(match.group(1).replace(",", "")) if match else None


def parse_number(text: str) -> float | None:
    cleaned = text.replace("$", "").replace(",", "").strip()
    try:
        return float(cleaned)
    except ValueError:
        return None


def terms(text: str) -> set[str]:
    return set(tokenize(text))


def service_names(text: str) -> list[str]:
    found: list[str] = []
    for match in SERVICE_TOKEN.finditer(text):
        token = match.group(0)
        tail = text[match.end() : match.end() + 9].lower()
        is_service = any(part in SERVICE_SUFFIXES for part in token.split("-")) or tail.startswith(" service")
        if is_service and token not in found:
            found.append(token)
    return found


def parse_date(value: str) -> date | None:
    try:
        return date.fromisoformat(value[:10])
    except (TypeError, ValueError):
        return None


def citation(doc: PromptDocument, quote: str) -> dict[str, Any]:
    return {"ref": doc.ref, "doc_id": doc.doc_id, "page": doc.page, "section": doc.section, "quote": quote}


def find_sentence(
    docs: Iterable[PromptDocument], pattern: re.Pattern[str]
) -> tuple[PromptDocument, str, re.Match[str]] | None:
    for doc in docs:
        for sentence in sentences(doc.content):
            match = pattern.search(sentence)
            if match:
                return doc, sentence, match
    return None


def governing_versions(docs: list[PromptDocument], as_of: str, *, careful: bool) -> list[PromptDocument]:
    """Documents that govern as of `as_of`.

    careful=True (frontier behaviour): recompute precedence per policy family from effective dates.
    careful=False (fast behaviour): trust the retrieval layer's `version_status` annotation.
    Unversioned documents always pass through.
    """
    if not careful:
        return [doc for doc in docs if doc.version_status not in ("superseded", "not_yet_effective")]
    cutoff = parse_date(as_of)
    latest: dict[str, date] = {}
    for doc in docs:
        effective = parse_date(doc.effective_date)
        if not doc.family or effective is None or (cutoff is not None and effective > cutoff):
            continue
        if doc.family not in latest or effective > latest[doc.family]:
            latest[doc.family] = effective
    kept: list[PromptDocument] = []
    for doc in docs:
        if not doc.family:
            kept.append(doc)
            continue
        effective = parse_date(doc.effective_date)
        if effective is not None and latest.get(doc.family) == effective:
            kept.append(doc)
    return kept


def unique_docs(docs: Iterable[PromptDocument]) -> list[str]:
    seen: list[str] = []
    for doc in docs:
        if doc.doc_id not in seen:
            seen.append(doc.doc_id)
    return seen


def fmt_money(value: float) -> str:
    return f"${value:,.2f}"
