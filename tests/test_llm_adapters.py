"""Provider adapters against stubbed SDK clients, checked against the installed SDKs' real signatures (no network);
the one-variable provider switch; and MockLLM determinism."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import anthropic
import openai
import pytest
from google import genai
from google.genai import errors as genai_errors
from google.genai import types as genai_types

from opspilot.core.errors import LLMProviderError
from opspilot.llm.anthropic_client import SERVER_SIDE_FALLBACK_BETA, AnthropicClient
from opspilot.llm.base import LLMClient, LLMMessage, LLMRequest, LLMUsage
from opspilot.llm.catalog import ModelCatalog
from opspilot.llm.factory import provider_client
from opspilot.llm.gemini_client import GeminiClient
from opspilot.llm.mock import MockLLM
from opspilot.llm.openai_client import OpenAIClient
from opspilot.settings import Settings
from tests.support import PayloadRecorder, start_case

if TYPE_CHECKING:
    from tests.conftest import ContainerFactory

ANSWER = '{"decision": "act"}'


@pytest.fixture(scope="module")
def catalog(base_settings: Settings) -> ModelCatalog:
    return ModelCatalog.load(base_settings.models_config_path)


class StubSDK:
    """Stands in for an SDK client: records each create() call and answers from a queue (exceptions are raised)."""

    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.messages = SimpleNamespace(create=self._endpoint("messages"))
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._endpoint("beta.messages")))
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._endpoint("chat.completions")))
        self.aio = SimpleNamespace(
            models=SimpleNamespace(generate_content=self._endpoint("aio.models.generate_content"))
        )

    def _endpoint(self, name: str) -> Callable[..., Awaitable[Any]]:
        async def create(**params: Any) -> Any:
            self.calls.append((name, params))
            answer = self.answers.pop(0)
            if isinstance(answer, BaseException):
                raise answer
            return answer

        return create


class StatusError(Exception):
    """Shaped like the SDKs' API errors: an HTTP status on `status_code` (absent for connection errors)."""

    def __init__(self, status: int | None) -> None:
        super().__init__(f"HTTP {status}")
        if status is not None:
            self.status_code = status


def _request(tier: str, *, schema: dict[str, Any] | None = None, max_output_tokens: int = 4096) -> LLMRequest:
    return LLMRequest(
        task="synthesize",
        tier=tier,
        system="You are OpsPilot.",
        messages=[LLMMessage(role="user", content="Decide.")],
        json_schema=schema,
        max_output_tokens=max_output_tokens,
        metadata={"tenant_id": "tenant-a", "run_id": "run-1"},
    )


def _message(
    *,
    model: str,
    text: str = ANSWER,
    stop_reason: str = "end_turn",
    stop_details: Any = None,
    content: list[Any] | None = None,
    iterations: list[Any] | None = None,
    tokens: tuple[int, int] = (1200, 300),
) -> SimpleNamespace:
    blocks = (
        content
        if content is not None
        else [SimpleNamespace(type="thinking", thinking=""), SimpleNamespace(type="text", text=text)]
    )
    usage = SimpleNamespace(input_tokens=tokens[0], output_tokens=tokens[1], iterations=iterations)
    return SimpleNamespace(
        content=blocks, model=model, stop_reason=stop_reason, stop_details=stop_details, usage=usage
    )


def _completion(text: str = ANSWER, *, finish_reason: str = "stop") -> SimpleNamespace:
    choice = SimpleNamespace(message=SimpleNamespace(content=text), finish_reason=finish_reason)
    return SimpleNamespace(choices=[choice], usage=SimpleNamespace(prompt_tokens=1000, completion_tokens=400))


def _generation(
    text: str = ANSWER,
    *,
    model: str | None = "gemini-3.8-flash",
    finish_reason: genai_types.FinishReason = genai_types.FinishReason.STOP,
    block_reason: genai_types.BlockedReason | None = None,
    tokens: tuple[int, int, int] = (1500, 200, 600),
) -> genai_types.GenerateContentResponse:
    """A real SDK response object, so the attribute names the adapter reads are the SDK's own."""
    parts = [genai_types.Part(text="weighing the evidence", thought=True), genai_types.Part(text=text)]
    return genai_types.GenerateContentResponse(
        candidates=[]
        if block_reason
        else [
            genai_types.Candidate(
                content=genai_types.Content(role="model", parts=parts), finish_reason=finish_reason
            )
        ],
        prompt_feedback=genai_types.GenerateContentResponsePromptFeedback(block_reason=block_reason)
        if block_reason
        else None,
        usage_metadata=genai_types.GenerateContentResponseUsageMetadata(
            prompt_token_count=tokens[0], candidates_token_count=tokens[1], thoughts_token_count=tokens[2]
        ),
        model_version=model,
    )


# ---- Anthropic --------------------------------------------------------------------------------------------------
async def test_fast_tier_is_a_plain_messages_call(catalog: ModelCatalog) -> None:
    sdk = StubSDK(_message(model="claude-haiku-5-5"))
    response = await AnthropicClient(catalog, client=sdk).complete(_request("fast"))

    # exactly these parameters: no sampling parameters, no thinking override (adaptive by default), no fallbacks
    # (this model has none), no routing metadata, and standard processing asked for by name (never `speed`)
    assert sdk.calls == [
        (
            "messages",
            {
                "model": "claude-haiku-5-5",
                "max_tokens": 4096,
                "system": [
                    {"type": "text", "text": "You are OpsPilot.", "cache_control": {"type": "ephemeral"}}
                ],
                "messages": [{"role": "user", "content": "Decide."}],
                "service_tier": "standard_only",
                "output_config": {"effort": "low"},
            },
        )
    ]
    assert response.text == ANSWER  # thinking blocks are not part of the answer
    assert (response.provider, response.model, response.tier, response.served_by_fallback) == (
        "anthropic",
        "claude-haiku-5-5",
        "fast",
        False,
    )
    assert response.usage == LLMUsage(input_tokens=1200, output_tokens=300)
    assert response.cost_usd == pytest.approx((1200 * 0.10 + 300 * 0.50) / 1e6)


async def test_frontier_tier_opts_into_server_side_refusal_fallbacks(catalog: ModelCatalog) -> None:
    iterations = [
        SimpleNamespace(type="message", model="claude-opus-5-5", input_tokens=1200, output_tokens=300)
    ]
    sdk = StubSDK(_message(model="claude-opus-5-5", iterations=iterations))
    response = await AnthropicClient(catalog, client=sdk).complete(
        _request("frontier", max_output_tokens=64_000)
    )

    endpoint, params = sdk.calls[0]
    assert endpoint == "beta.messages"
    assert params["betas"] == [SERVER_SIDE_FALLBACK_BETA] == ["server-side-fallback-2026-07-01"]
    assert params["fallbacks"] == "default"
    assert (params["model"], params["output_config"], params["max_tokens"]) == (
        "claude-opus-5-5",
        {"effort": "medium"},
        16000,
    )  # capped by the catalog
    assert response.served_by_fallback is False
    assert response.cost_usd == pytest.approx((1200 * 4.0 + 300 * 20.0) / 1e6)


@pytest.mark.parametrize("sticky", [False, True], ids=["declined-then-fallback", "sticky-served"])
async def test_a_fallback_served_response_is_reported_and_priced_at_the_serving_model(
    catalog: ModelCatalog, sticky: bool
) -> None:
    served = SimpleNamespace(
        type="fallback_message", model="claude-opus-4-8", input_tokens=1200, output_tokens=300
    )
    if sticky:  # routed straight to the fallback model: no fallback block in the content
        content, iterations = [SimpleNamespace(type="text", text=ANSWER)], [served]
    else:
        switch = SimpleNamespace(
            type="fallback",
            from_=SimpleNamespace(model="claude-opus-5-5"),
            to=SimpleNamespace(model="claude-opus-4-8"),
        )
        declined = SimpleNamespace(
            type="message", model="claude-opus-5-5", input_tokens=1200, output_tokens=0
        )
        content, iterations = [switch, SimpleNamespace(type="text", text=ANSWER)], [declined, served]
    sdk = StubSDK(_message(model="claude-opus-4-8", content=content, iterations=iterations))
    response = await AnthropicClient(catalog, client=sdk).complete(_request("frontier"))
    assert response.served_by_fallback
    assert response.model == "claude-opus-4-8"
    assert response.text == ANSWER
    assert response.cost_usd == pytest.approx((1200 * 5.0 + 300 * 25.0) / 1e6)


@pytest.mark.parametrize("stop_details", [SimpleNamespace(category="cyber", explanation="declined"), None])
async def test_a_refusal_is_a_provider_error_that_retrying_cannot_fix(
    catalog: ModelCatalog, stop_details: Any
) -> None:
    sdk = StubSDK(
        _message(model="claude-opus-5-5", stop_reason="refusal", stop_details=stop_details, content=[])
    )
    with pytest.raises(LLMProviderError, match="refusal") as error:
        await AnthropicClient(catalog, client=sdk).complete(_request("frontier"))
    assert error.value.retryable is False
    assert error.value.details["category"] == (stop_details.category if stop_details else None)


STATUSES = [
    (None, True),
    (408, True),
    (429, True),
    (500, True),
    (529, True),
    (400, False),
    (401, False),
    (413, False),
]


@pytest.mark.parametrize("adapter", [AnthropicClient, OpenAIClient, GeminiClient])
@pytest.mark.parametrize(("status", "retryable"), STATUSES)
async def test_sdk_errors_are_classified_for_the_router(
    catalog: ModelCatalog,
    adapter: type[AnthropicClient] | type[OpenAIClient] | type[GeminiClient],
    status: int | None,
    retryable: bool,
) -> None:
    client: LLMClient = adapter(catalog, client=StubSDK(StatusError(status)))
    with pytest.raises(LLMProviderError) as error:
        await client.complete(_request("fast"))
    assert error.value.retryable is retryable
    assert error.value.details["status"] == status


@pytest.mark.parametrize(("tier", "endpoint"), [("fast", "messages"), ("frontier", "beta.messages")])
async def test_every_parameter_sent_exists_in_the_installed_anthropic_sdk(
    catalog: ModelCatalog, tier: str, endpoint: str
) -> None:
    stub = StubSDK(_message(model="claude-opus-5-5"))
    await AnthropicClient(catalog, client=stub).complete(_request(tier, schema={"type": "object"}))
    real = anthropic.AsyncAnthropic(
        api_key="sk-ant-offline-signature-check"
    )  # constructing a client sends nothing
    try:
        method = real.beta.messages.create if endpoint == "beta.messages" else real.messages.create
        called, params = stub.calls[0]
        assert called == endpoint
        assert set(params) <= set(inspect.signature(method).parameters)
    finally:
        await real.close()


# ---- OpenAI -------------------------------------------------------------------------------------------------------
async def test_openai_adapter_maps_tiers_and_json_mode(catalog: ModelCatalog) -> None:
    sdk = StubSDK(_completion())
    response = await OpenAIClient(catalog, client=sdk).complete(
        _request("frontier", schema={"type": "object"})
    )
    assert sdk.calls == [
        (
            "chat.completions",
            {
                "model": "gpt-6.2-sol",
                "messages": [
                    {
                        "role": "system",
                        "content": [
                            {
                                "type": "text",
                                "text": "You are OpsPilot.",
                                "prompt_cache_breakpoint": {"mode": "explicit"},
                            }
                        ],
                    },
                    {"role": "user", "content": "Decide."},
                ],
                "max_completion_tokens": 4096,
                "service_tier": "default",  # never `auto`, which may bill at priority rates
                "prompt_cache_options": {"mode": "explicit"},
                "reasoning_effort": "medium",
                "response_format": {"type": "json_object"},
            },
        )
    ]
    assert (response.text, response.model, response.usage.output_tokens) == (ANSWER, "gpt-6.2-sol", 400)
    assert response.cost_usd == pytest.approx((1000 * 2.0 + 400 * 10.0) / 1e6)

    real = openai.AsyncOpenAI(api_key="sk-offline-signature-check")
    try:
        assert set(sdk.calls[0][1]) <= set(inspect.signature(real.chat.completions.create).parameters)
    finally:
        await real.close()


async def test_openai_content_filter_is_a_provider_error_that_retrying_cannot_fix(
    catalog: ModelCatalog,
) -> None:
    sdk = StubSDK(_completion("", finish_reason="content_filter"))
    with pytest.raises(LLMProviderError, match="content filter") as error:
        await OpenAIClient(catalog, client=sdk).complete(_request("fast"))
    assert error.value.retryable is False


# ---- Gemini -------------------------------------------------------------------------------------------------------
def _assert_valid_gemini_call(params: dict[str, Any]) -> None:
    """Every argument exists on the installed SDK's generate_content, and contents/config validate against its
    pydantic models (which forbid unknown fields), so a misspelt or retired parameter fails here, offline."""
    real = genai.Client(api_key="offline-signature-check")  # constructing a client sends nothing
    assert set(params) <= set(inspect.signature(real.aio.models.generate_content).parameters)
    genai_types.GenerateContentConfig.model_validate(params["config"])
    for content in params["contents"]:
        genai_types.Content.model_validate(content)


async def test_gemini_fast_tier_maps_roles_thinking_level_and_thought_tokens(catalog: ModelCatalog) -> None:
    sdk = StubSDK(_generation())
    request = _request("fast").model_copy(
        update={
            "messages": [
                LLMMessage(role="user", content="Decide."),
                LLMMessage(role="assistant", content="Need the invoice."),
                LLMMessage(role="user", content="Here it is."),
            ]
        }
    )
    response = await GeminiClient(catalog, client=sdk).complete(request)

    # exactly these parameters: no sampling parameters, no JSON mode without a schema, no routing metadata
    assert sdk.calls == [
        (
            "aio.models.generate_content",
            {
                "model": "gemini-3.8-flash",
                "contents": [
                    {"role": "user", "parts": [{"text": "Decide."}]},
                    {"role": "model", "parts": [{"text": "Need the invoice."}]},
                    {"role": "user", "parts": [{"text": "Here it is."}]},
                ],
                "config": {
                    "system_instruction": "You are OpsPilot.",
                    "max_output_tokens": 4096,
                    "thinking_config": {"thinking_level": "LOW"},
                },
            },
        )
    ]
    _assert_valid_gemini_call(sdk.calls[0][1])
    assert response.text == ANSWER  # thought parts are not part of the answer
    assert (response.provider, response.model, response.tier, response.stop_reason) == (
        "gemini",
        "gemini-3.8-flash",
        "fast",
        "stop",
    )
    # thinking is reported apart from the answer and billed at the output rate
    assert response.usage == LLMUsage(input_tokens=1500, output_tokens=200, reasoning_tokens=600)
    assert response.cost_usd == pytest.approx((1500 * 1.50 + (200 + 600) * 7.50) / 1e6)


async def test_gemini_frontier_tier_constrains_output_to_the_json_schema(catalog: ModelCatalog) -> None:
    schema = {"type": "object", "properties": {"decision": {"type": "string"}}, "required": ["decision"]}
    sdk = StubSDK(_generation(model=None))  # no model_version echoed: priced at the requested model
    response = await GeminiClient(catalog, client=sdk).complete(
        _request("frontier", schema=schema, max_output_tokens=64_000)
    )
    params = sdk.calls[0][1]
    assert params["model"] == "gemini-4-carbon"
    assert params["config"] == {
        "system_instruction": "You are OpsPilot.",
        "max_output_tokens": 16000,  # capped by the catalog
        "thinking_config": {"thinking_level": "MEDIUM"},
        "response_mime_type": "application/json",
        "response_json_schema": schema,
    }
    _assert_valid_gemini_call(params)
    assert (response.model, response.text) == ("gemini-4-carbon", ANSWER)
    assert response.cost_usd == pytest.approx((1500 * 4.0 + 800 * 20.0) / 1e6)


@pytest.mark.parametrize(
    "answer",
    [
        _generation("", finish_reason=genai_types.FinishReason.SAFETY),
        _generation("", finish_reason=genai_types.FinishReason.PROHIBITED_CONTENT),
        _generation("", block_reason=genai_types.BlockedReason.SAFETY),
        _generation("", block_reason=genai_types.BlockedReason.JAILBREAK),
    ],
    ids=["candidate-safety", "candidate-prohibited", "prompt-safety", "prompt-jailbreak"],
)
async def test_a_gemini_safety_block_is_a_provider_error_that_retrying_cannot_fix(
    catalog: ModelCatalog, answer: genai_types.GenerateContentResponse
) -> None:
    with pytest.raises(LLMProviderError, match=r"gemini (blocked|declined)") as error:
        await GeminiClient(catalog, client=StubSDK(answer)).complete(_request("frontier"))
    assert error.value.retryable is False
    assert error.value.details["model"] == "gemini-4-carbon"


async def test_a_truncated_gemini_answer_is_returned_for_the_router_to_repair(catalog: ModelCatalog) -> None:
    sdk = StubSDK(_generation('{"decision": "ac', finish_reason=genai_types.FinishReason.MAX_TOKENS))
    response = await GeminiClient(catalog, client=sdk).complete(_request("fast"))
    assert (response.text, response.stop_reason) == ('{"decision": "ac', "max_tokens")


@pytest.mark.parametrize(("status", "retryable"), [entry for entry in STATUSES if entry[0] is not None])
async def test_real_gemini_sdk_errors_are_classified_by_their_http_code(
    catalog: ModelCatalog, status: int, retryable: bool
) -> None:
    exc = genai_errors.APIError(status, {"error": {"code": status, "message": "boom", "status": "X"}})
    with pytest.raises(LLMProviderError) as error:
        await GeminiClient(catalog, client=StubSDK(exc)).complete(_request("fast"))
    assert (error.value.retryable, error.value.details["status"]) == (retryable, status)


def test_gemini_without_credentials_fails_with_a_provider_error(
    monkeypatch: pytest.MonkeyPatch, catalog: ModelCatalog
) -> None:
    for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "GOOGLE_GENAI_USE_VERTEXAI"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(LLMProviderError, match="LLM_PROVIDER=gemini"):
        GeminiClient(catalog)


# ---- the provider switch ------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("provider", "adapter"),
    [("mock", MockLLM), ("anthropic", AnthropicClient), ("openai", OpenAIClient), ("gemini", GeminiClient)],
)
def test_one_environment_variable_switches_the_provider(
    monkeypatch: pytest.MonkeyPatch, catalog: ModelCatalog, provider: str, adapter: type[Any]
) -> None:
    monkeypatch.setenv("LLM_PROVIDER", provider)
    monkeypatch.setenv("MOCK_LLM_BEHAVIOR", "gullible")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-not-a-real-key")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-a-real-key")
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-test-not-a-real-key")
    client = provider_client(Settings(_env_file=None), catalog)  # type: ignore[call-arg]
    assert isinstance(client, adapter)
    assert client.provider == provider
    if isinstance(client, MockLLM):
        assert client.behavior == "gullible"


# ---- MockLLM ------------------------------------------------------------------------------------------------------
async def test_mock_llm_is_deterministic_and_prices_tiers_like_the_models_it_simulates(
    make_container: ContainerFactory, catalog: ModelCatalog, cases: dict[str, dict[str, Any]]
) -> None:
    first, second = PayloadRecorder(), PayloadRecorder()
    await start_case(await make_container(observer=first), cases["acme-001"])
    await start_case(await make_container(observer=second), cases["acme-001"])
    assert [request.task for request in first.requests] == ["plan", "synthesize"]

    model = MockLLM(catalog)
    for original, repeat in zip(first.requests, second.requests, strict=True):
        assert original.payload_text() != repeat.payload_text()  # fresh delimiter nonces per run ...
        a, b = await model.complete(original), await model.complete(repeat)
        assert (a.text, a.usage, a.latency_ms, a.cost_usd) == (
            b.text,
            b.usage,
            b.latency_ms,
            b.cost_usd,
        )  # ... same run

        fast = await model.complete(original.model_copy(update={"tier": "fast"}))
        frontier = await model.complete(original.model_copy(update={"tier": "frontier"}))
        assert (fast.model, frontier.model) == ("mock-fast", "mock-frontier")
        assert frontier.latency_ms > fast.latency_ms
        assert frontier.cost_usd > 10 * fast.cost_usd
        assert fast.usage.reasoning_tokens > 0
        assert fast.cost_usd == catalog.cost_usd("mock-fast", fast.usage)
