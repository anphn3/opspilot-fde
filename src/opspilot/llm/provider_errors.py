"""One classification of SDK failures for every adapter: by HTTP status, never by message text.

Provider messages reach `run.error`, traces and eval reports, and some echo part of the credential they rejected
("Incorrect API key provided: sk-proj-...abcd"), so anything shaped like a key is masked before it is kept.
"""

from __future__ import annotations

import re

from opspilot.core.errors import LLMProviderError

# sk-..., sk-ant-..., sk-proj-... (also partly starred out by the provider), Google's AIza... keys, bearer tokens
_CREDENTIAL = re.compile(
    r"\b(?:sk-[A-Za-z0-9_*.\-]{4,}|AIza[A-Za-z0-9_*\-]{4,})|(?i:\bbearer\s+)[A-Za-z0-9_.\-]{8,}"
)
MASK = "[credential removed]"
MAX_MESSAGE = 500


def scrub(text: str) -> str:
    return _CREDENTIAL.sub(MASK, text)


def provider_error(provider: str, exc: Exception) -> LLMProviderError:
    """Wrap an SDK exception. Retryable: no HTTP status (connection error, timeout), 408, 409, 429 and 5xx."""
    status = getattr(exc, "status_code", None)
    if status is None:  # google.genai.errors.APIError carries the HTTP status on `code`
        code = getattr(exc, "code", None)
        status = code if isinstance(code, int) else None
    retryable = status is None or status in (408, 409, 429) or (isinstance(status, int) and status >= 500)
    error = LLMProviderError(
        scrub(f"{provider} {type(exc).__name__}: {exc}")[:MAX_MESSAGE],
        details={"status": status, "retryable": retryable, "retry_after_s": _retry_after(exc)},
    )
    error.retryable = retryable
    return error


def _retry_after(exc: Exception) -> float | None:
    headers = getattr(getattr(exc, "response", None), "headers", None) or {}
    try:
        return max(0.0, float(headers["retry-after"]))
    except (KeyError, TypeError, ValueError):  # absent, or an HTTP date: the caller's own backoff decides
        return None
