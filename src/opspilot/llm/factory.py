"""One env var switches providers: LLM_PROVIDER=mock|anthropic|openai|gemini. A second one, LLM_BUDGET_USD, puts a
hard spend ceiling around a live one."""

from __future__ import annotations

from collections.abc import Callable

from pydantic import SecretStr

from opspilot.core.config import PIISpec
from opspilot.core.pii import PIIRedactor
from opspilot.llm.anthropic_client import AnthropicClient
from opspilot.llm.base import LLMClient
from opspilot.llm.budget import MeteredLLMClient, SpendLedger
from opspilot.llm.catalog import ModelCatalog
from opspilot.llm.gemini_client import GeminiClient
from opspilot.llm.mock import MockLLM
from opspilot.llm.openai_client import OpenAIClient
from opspilot.llm.redacting import PayloadObserver, RedactingLLMClient
from opspilot.settings import Settings


def provider_client(settings: Settings, catalog: ModelCatalog) -> LLMClient:
    if settings.llm_provider == "mock":
        return MockLLM(
            catalog, behavior=settings.mock_llm_behavior, sleep_scale=settings.mock_llm_sleep_scale
        )
    if settings.llm_budget_usd is None:
        return _live_client(settings, catalog, max_retries=2)
    # Under a ceiling the meter does the retrying: an SDK retry would be a billable request it never sees.
    return MeteredLLMClient(
        _live_client(settings, catalog, max_retries=0),
        catalog,
        SpendLedger(settings.llm_ledger_path),
        ceiling_usd=settings.llm_budget_usd,
    )


def _live_client(settings: Settings, catalog: ModelCatalog, *, max_retries: int) -> LLMClient:
    if settings.llm_provider == "anthropic":
        return AnthropicClient(catalog, api_key=_secret(settings.anthropic_api_key), max_retries=max_retries)
    if settings.llm_provider == "openai":
        return OpenAIClient(catalog, api_key=_secret(settings.openai_api_key), max_retries=max_retries)
    return GeminiClient(catalog, api_key=_secret(settings.gemini_api_key), max_retries=max_retries)


def _secret(value: SecretStr | None) -> str | None:
    return value.get_secret_value() if value else None


def guarded_client(
    inner: LLMClient,
    redactor: PIIRedactor,
    pii_spec_for: Callable[[str], PIISpec],
    observer: PayloadObserver | None = None,
) -> RedactingLLMClient:
    return RedactingLLMClient(inner, redactor, pii_spec_for, observer=observer)
