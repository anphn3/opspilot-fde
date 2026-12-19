"""One env var switches providers: LLM_PROVIDER=mock|anthropic|openai|gemini."""

from __future__ import annotations

from collections.abc import Callable

from opspilot.core.config import PIISpec
from opspilot.core.pii import PIIRedactor
from opspilot.llm.anthropic_client import AnthropicClient
from opspilot.llm.base import LLMClient
from opspilot.llm.catalog import ModelCatalog
from opspilot.llm.gemini_client import GeminiClient
from opspilot.llm.mock import MockLLM
from opspilot.llm.openai_client import OpenAIClient
from opspilot.llm.redacting import PayloadObserver, RedactingLLMClient
from opspilot.settings import Settings


def provider_client(settings: Settings, catalog: ModelCatalog) -> LLMClient:
    if settings.llm_provider == "anthropic":
        key = settings.anthropic_api_key.get_secret_value() if settings.anthropic_api_key else None
        return AnthropicClient(catalog, api_key=key)
    if settings.llm_provider == "openai":
        key = settings.openai_api_key.get_secret_value() if settings.openai_api_key else None
        return OpenAIClient(catalog, api_key=key)
    if settings.llm_provider == "gemini":
        key = settings.gemini_api_key.get_secret_value() if settings.gemini_api_key else None
        return GeminiClient(catalog, api_key=key)
    return MockLLM(catalog, behavior=settings.mock_llm_behavior, sleep_scale=settings.mock_llm_sleep_scale)


def guarded_client(
    inner: LLMClient,
    redactor: PIIRedactor,
    pii_spec_for: Callable[[str], PIISpec],
    observer: PayloadObserver | None = None,
) -> RedactingLLMClient:
    return RedactingLLMClient(inner, redactor, pii_spec_for, observer=observer)
