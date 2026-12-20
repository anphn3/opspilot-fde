"""Text normalization shared by BM25, the hashing embedder, rerankers and the Postgres tsquery builder."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterator

_TOKEN = re.compile(r"[a-z0-9]+(?:[-_.'/][a-z0-9]+)*")
_SPLIT = re.compile(r"[-_.'/]")

STOPWORDS: frozenset[str] = frozenset(
    """
    a about above after again against all am an and any are as at be because been before being below between
    both but by can could did do does doing down during each few for from further had has have having he her
    here hers herself him himself his how i if in into is it its itself just me more most my myself no nor not
    now of off on once only or other our ours ourselves out over own same she should so some such than that the
    their theirs them themselves then there these they this those through to too under until up very was we
    were what when where which while who whom why will with would you your yours yourself yourselves s t
    """.split()
)


def normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


def raw_tokens(text: str) -> list[str]:
    """Lower-cased word tokens; identifiers like `INV-1001` or `checkout-api` stay intact."""
    return _TOKEN.findall(normalize(text))


def stem(token: str) -> str:
    """Deliberately light suffix stripping (no dependency, predictable, good enough for policy text)."""
    if len(token) <= 3 or not token.isalpha():
        return token
    if token.endswith("ies") and len(token) > 4:
        return token[:-3] + "y"
    if token.endswith("ation") and len(token) > 7:
        token = token[:-5] + "at"
    elif token.endswith("ments") and len(token) > 8:
        token = token[:-5]
    elif token.endswith("ment") and len(token) > 7:
        token = token[:-4]
    elif token.endswith("ing") and len(token) > 5:
        token = token[:-3]
    elif token.endswith("ed") and len(token) > 4:
        token = token[:-2]
    elif token.endswith("s") and not token.endswith("ss") and len(token) > 3:
        token = token[:-1]
    if token.endswith("e") and len(token) > 4:
        token = token[:-1]
    return token


def identifier_parts(token: str) -> list[str]:
    """The alphanumeric parts of a compound token (`vinv-3307` -> vinv, 3307); empty for a plain word."""
    return [part for part in _SPLIT.split(token) if part] if _SPLIT.search(token) else []


def _expand(token: str) -> Iterator[str]:
    yield token
    for part in identifier_parts(token):
        if len(part) >= 2:
            yield part


def tokenize(text: str, *, keep_stopwords: bool = False) -> list[str]:
    """Stemmed tokens; compound identifiers also emit their parts (`payments-db` -> payment, db)."""
    tokens: list[str] = []
    for token in raw_tokens(text):
        for part in _expand(token):
            if not keep_stopwords and part in STOPWORDS:
                continue
            tokens.append(stem(part))
    return tokens


def content_terms(text: str) -> list[str]:
    """Unique stemmed content terms in first-seen order (used for coverage-style scoring)."""
    seen: dict[str, None] = {}
    for token in tokenize(text):
        seen.setdefault(token, None)
    return list(seen)
