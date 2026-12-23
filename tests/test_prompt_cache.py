"""Prompt caching end to end: a system prompt that is byte-identical across runs, the breakpoint each provider needs
on it, and cached tokens carried from the provider's usage to the price, the run totals and the trace."""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest

from opspilot.core.errors import ConfigError
from opspilot.llm.anthropic_client import AnthropicClient
from opspilot.llm.base import LLMMessage, LLMRequest, LLMResponse, LLMUsage, ModelDeclinedError
from opspilot.llm.catalog import ModelCatalog
from opspilot.llm.gemini_client import GeminiClient
from opspilot.llm.mock import MockLLM
from opspilot.llm.openai_client import OpenAIClient
from opspilot.settings import Settings
from tests.support import PayloadRecorder, start_case, steps_of
from tests.test_llm_adapters import StubSDK

if TYPE_CHECKING:
    from tests.conftest import ContainerFactory


@pytest.fixture(scope="module")
def catalog(base_settings: Settings) -> ModelCatalog:
    return ModelCatalog.load(base_settings.models_config_path)


def _request(tier: str = "fast") -> LLMRequest:
    return LLMRequest(
        task="plan",
        tier=tier,
        system="Operator instructions.",
        messages=[LLMMessage(role="user", content="This run's data.")],
        metadata={"tenant_id": "tenant-a"},
    )


# ---- the prefix ---------------------------------------------------------------------------------------------------
async def test_the_system_prompt_is_byte_identical_across_runs_of_a_workflow_step(
    make_container: ContainerFactory, cases: dict[str, dict[str, Any]]
) -> None:
    """One changed byte in the prefix and the provider's cache never hits again. Every tenant and workflow runs
    several different requests here: other people, other dates, other documents, attacks included."""
    recorder = PayloadRecorder()
    container = await make_container(observer=recorder)
    prefixes: dict[tuple[str, str, str], set[str]] = defaultdict(set)
    runs: dict[tuple[str, str, str], int] = defaultdict(int)
    by_workflow: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for case in cases.values():
        by_workflow[case["tenant_id"], case["workflow"]].append(case)
    for (tenant_id, workflow), group in by_workflow.items():
        for case in [group[0], group[len(group) // 2], group[-1]]:
            recorder.requests.clear()
            container.mock_state.reset(tenant_id, case.get("fixture_overrides") or {})
            run = await start_case(container, case)
            nonce = run.context["request"]["nonce"]
            for request in recorder.requests:
                key = (tenant_id, workflow, str(request.metadata["step"]))
                prefixes[key].add(request.system)
                runs[key] += 1
                # nothing about the run, and nothing a third party wrote, may sit in the operator's role
                for volatile in (nonce, run.id, case["request"]["as_of_date"], case["request"]["text"]):
                    assert volatile not in request.system
    assert {key: len(texts) for key, texts in prefixes.items()} == dict.fromkeys(prefixes, 1)
    assert min(runs.values()) >= 2
    assert {tenant_id for tenant_id, _, _ in prefixes} == {case["tenant_id"] for case in cases.values()}


async def test_the_operator_role_holds_the_instructions_and_the_user_role_only_data(
    make_container: ContainerFactory, cases: dict[str, dict[str, Any]], recorder: PayloadRecorder
) -> None:
    await start_case(await make_container(observer=recorder), cases["acme-001"])
    operator_blocks = (
        "<workflow_description>",
        "<tenant_guidelines>",
        "<step_instructions>",
        "<available_tools>",
        "<output_contract>",
    )
    assert [request.task for request in recorder.requests] == ["plan", "synthesize"]
    for request in recorder.requests:
        (user,) = request.messages
        for tag in operator_blocks:
            assert tag in request.system
            assert tag not in user.content
        assert "<untrusted_user_request_" in user.content


# ---- request parameters --------------------------------------------------------------------------------------------
async def test_a_tier_without_prompt_cache_sends_plain_strings_and_no_cache_options(
    catalog: ModelCatalog,
) -> None:
    plain = catalog.model_copy(
        update={
            "providers": {
                provider: {
                    tier: entry.model_copy(update={"prompt_cache": False}) for tier, entry in tiers.items()
                }
                for provider, tiers in catalog.providers.items()
            }
        }
    )
    usage = SimpleNamespace(input_tokens=10, output_tokens=5, prompt_tokens=10, completion_tokens=5)
    claude = StubSDK(
        SimpleNamespace(
            content=[SimpleNamespace(type="text", text="{}")],
            model="claude-haiku-5-5",
            stop_reason="end_turn",
            usage=usage,
        )
    )
    await AnthropicClient(plain, client=claude).complete(_request())
    assert claude.calls[0][1]["system"] == "Operator instructions."

    choice = SimpleNamespace(message=SimpleNamespace(content="{}"), finish_reason="stop")
    gpt = StubSDK(SimpleNamespace(choices=[choice], usage=usage))
    await OpenAIClient(plain, client=gpt).complete(_request())
    params = gpt.calls[0][1]
    assert params["messages"][0] == {"role": "system", "content": "Operator instructions."}
    assert "prompt_cache_options" not in params


# ---- usage and prices ------------------------------------------------------------------------------------------------
async def test_anthropic_cache_tokens_are_normalized_and_priced_at_their_own_rates(
    catalog: ModelCatalog,
) -> None:
    usage = SimpleNamespace(
        input_tokens=200,  # Anthropic counts only the uncached part here
        cache_read_input_tokens=1000,
        cache_creation_input_tokens=300,
        output_tokens=50,
        service_tier="standard",
    )
    message = SimpleNamespace(
        content=[SimpleNamespace(type="text", text="{}")],
        model="claude-haiku-5-5",
        stop_reason="end_turn",
        usage=usage,
    )
    response = await AnthropicClient(catalog, client=StubSDK(message)).complete(_request())
    assert response.usage == LLMUsage(
        input_tokens=1500, output_tokens=50, cache_read_tokens=1000, cache_creation_tokens=300
    )
    assert response.usage.uncached_input_tokens == 200
    assert response.cost_usd == pytest.approx((200 * 0.10 + 1000 * 0.01 + 300 * 0.125 + 50 * 0.50) / 1e6)
    assert response.service_tier == "standard"


async def test_openai_cached_and_written_tokens_are_parts_of_the_prompt_total(catalog: ModelCatalog) -> None:
    details = SimpleNamespace(cached_tokens=1200, cache_write_tokens=100)
    completion = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="{}"), finish_reason="stop")],
        usage=SimpleNamespace(prompt_tokens=2000, completion_tokens=80, prompt_tokens_details=details),
        service_tier="default",
    )
    response = await OpenAIClient(catalog, client=StubSDK(completion)).complete(_request("frontier"))
    assert response.usage == LLMUsage(
        input_tokens=2000, output_tokens=80, cache_read_tokens=1200, cache_creation_tokens=100
    )
    assert response.cost_usd == pytest.approx((700 * 2.0 + 1200 * 0.10 + 100 * 2.50 + 80 * 10.0) / 1e6)
    assert response.service_tier == "default"


async def test_gemini_implicit_cache_reads_are_recorded_at_the_input_rate_until_one_is_published(
    catalog: ModelCatalog,
) -> None:
    part = SimpleNamespace(text="{}", thought=False)
    generation = SimpleNamespace(
        prompt_feedback=None,
        candidates=[SimpleNamespace(content=SimpleNamespace(parts=[part]), finish_reason="STOP")],
        usage_metadata=SimpleNamespace(
            prompt_token_count=1000, candidates_token_count=10, cached_content_token_count=600
        ),
        model_version="gemini-3.8-flash",
    )
    response = await GeminiClient(catalog, client=StubSDK(generation)).complete(_request())
    assert (response.usage.input_tokens, response.usage.cache_read_tokens) == (1000, 600)
    assert response.cost_usd == pytest.approx((1000 * 1.50 + 10 * 7.50) / 1e6)


def test_a_long_prompt_is_billed_on_its_own_rate_card(catalog: ModelCatalog) -> None:
    at_limit = LLMUsage(input_tokens=100_000, output_tokens=1000, cache_read_tokens=50_000)
    over = at_limit.model_copy(update={"input_tokens": 100_001})
    assert catalog.cost_usd("claude-haiku-5-5", at_limit) == pytest.approx(
        (50_000 * 0.10 + 50_000 * 0.01 + 1000 * 0.50) / 1e6
    )
    # the whole request moves to the higher rates, cache hits included
    assert catalog.cost_usd("claude-haiku-5-5", over) == pytest.approx(
        (50_001 * 0.50 + 50_000 * 0.05 + 1000 * 2.50) / 1e6
    )


def test_savings_are_net_of_the_write_surcharge(catalog: ModelCatalog) -> None:
    first = LLMUsage(input_tokens=5000, cache_creation_tokens=2000)
    later = LLMUsage(input_tokens=5000, cache_read_tokens=2000)
    model = "claude-opus-5-5"
    assert catalog.cost_usd(model, first) > catalog.cost_without_cache_usd(
        model, first
    )  # a write costs extra
    both = catalog.cost_usd(model, first) + catalog.cost_usd(model, later)
    without = 2 * catalog.cost_without_cache_usd(model, first)
    assert without - both == pytest.approx(2000 * ((4.0 - 0.20) - (5.0 - 4.0)) / 1e6)


def test_every_model_a_fallback_can_reach_must_have_a_price(base_settings: Settings, tmp_path: Path) -> None:
    text = base_settings.models_config_path.read_text(encoding="utf-8")
    broken = tmp_path / "models.yaml"
    broken.write_text(
        text.replace("fallback_targets: [claude-opus-5,", "fallback_targets: [claude-unpriced,")
    )
    with pytest.raises(ConfigError, match="no price for anthropic/frontier model 'claude-unpriced'"):
        ModelCatalog.load(broken)


# ---- refusals ----------------------------------------------------------------------------------------------------------
def _attempt(model: str, *, output: int, kind: str = "message") -> SimpleNamespace:
    return SimpleNamespace(type=kind, model=model, input_tokens=1000, output_tokens=output)


@pytest.mark.parametrize(
    ("category", "partial_output", "declined_cost"),
    [
        ("cyber", 0, 0.0),  # declined before any output, in a category that is not billed
        (None, 0, 0.0),
        ("frontier_llm", 0, 1000 * 4.0),  # ... in one that is
        ("cyber", 40, 1000 * 4.0 + 40 * 20.0),  # declined partway: always billed
    ],
)
async def test_each_attempt_of_a_fallback_chain_is_billed_by_the_published_rules(
    catalog: ModelCatalog, category: str | None, partial_output: int, declined_cost: float
) -> None:
    served = _attempt("claude-opus-5", output=200, kind="fallback_message")
    message = SimpleNamespace(
        content=[
            SimpleNamespace(type="fallback", trigger=SimpleNamespace(category=category)),
            SimpleNamespace(type="text", text="{}"),
        ],
        model="claude-opus-5",
        stop_reason="end_turn",
        usage=SimpleNamespace(
            input_tokens=1000,
            output_tokens=200,
            iterations=[_attempt("claude-opus-5-5", output=partial_output), served],
        ),
    )
    response = await AnthropicClient(catalog, client=StubSDK(message)).complete(_request("frontier"))
    assert response.served_by_fallback
    assert response.cost_usd == pytest.approx((declined_cost + 1000 * 5.0 + 200 * 25.0) / 1e6)


@pytest.mark.parametrize(("category", "input_billed"), [("bio", 1000), ("cyber", 0), (None, 0)])
async def test_a_refusal_carries_its_usage_and_what_it_cost(
    catalog: ModelCatalog, category: str | None, input_billed: int
) -> None:
    message = SimpleNamespace(
        content=[],
        model="claude-haiku-5-5",
        stop_reason="refusal",
        stop_details=SimpleNamespace(category=category),
        usage=SimpleNamespace(input_tokens=1000, output_tokens=0),
    )
    with pytest.raises(ModelDeclinedError) as error:
        await AnthropicClient(catalog, client=StubSDK(message)).complete(_request())
    assert error.value.response.usage.input_tokens == 1000
    assert error.value.response.cost_usd == pytest.approx(input_billed * 0.10 / 1e6)


# ---- telemetry -----------------------------------------------------------------------------------------------------------
class _CachingLLM:
    """MockLLM behind a provider that caches system prompts: the first call per tier writes, later ones read."""

    provider = "mock"

    def __init__(self, inner: MockLLM) -> None:
        self.inner = inner
        self.warm: set[tuple[str, str]] = set()

    async def complete(self, request: LLMRequest) -> LLMResponse:
        response = await self.inner.complete(request)
        prefix = len(request.system) // 4
        key = (request.tier, request.system)
        cached = {"cache_read_tokens" if key in self.warm else "cache_creation_tokens": prefix}
        self.warm.add(key)
        return response.model_copy(update={"usage": response.usage.model_copy(update=cached)})


async def test_cache_tokens_reach_the_step_the_run_and_the_trace(
    make_container: ContainerFactory, catalog: ModelCatalog, cases: dict[str, dict[str, Any]]
) -> None:
    container = await make_container(provider=_CachingLLM(MockLLM(catalog)))
    cold = await start_case(container, cases["acme-001"])
    container.mock_state.reset(cold.tenant_id)
    warm = await start_case(container, cases["acme-001"])

    assert cold.total_cache_creation_tokens > 0
    assert cold.total_cache_read_tokens == 0
    assert (warm.total_cache_creation_tokens, warm.total_cache_read_tokens) == (
        0,
        cold.total_cache_creation_tokens,
    )
    steps = [step for step in await steps_of(container, warm) if step.step_type == "llm"]
    assert [step.step_key for step in steps] == ["plan", "synthesize"]
    assert sum(step.cache_read_tokens for step in steps) == warm.total_cache_read_tokens
    assert all(0 < step.cache_read_tokens < step.input_tokens for step in steps)
