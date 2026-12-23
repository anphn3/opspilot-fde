"""The hard spend ceiling around live providers, the cost of calls that fail, and credentials staying out of errors."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from cryptography.fernet import Fernet

from evals.generate_datasets import load_cases
from evals.harness import ARMS, EvalHarness
from evals.run_eval import (
    GATES,
    _stratified_sample,
    check_gates,
    failed_case_ids,
    main,
    missing_cases,
    render_markdown,
    spend_report,
    summarize,
    with_ceiling,
)
from opspilot.agent.states import RunState
from opspilot.core.errors import LLMBudgetExceededError, LLMProviderError
from opspilot.llm.anthropic_client import AnthropicClient
from opspilot.llm.base import LLMMessage, LLMRequest, LLMResponse, LLMUsage, ModelDeclinedError
from opspilot.llm.budget import MAX_ATTEMPTS, MeteredLLMClient, SpendLedger
from opspilot.llm.catalog import ModelCatalog
from opspilot.llm.factory import provider_client
from opspilot.llm.mock import MockLLM
from opspilot.llm.openai_client import OpenAIClient
from opspilot.llm.provider_errors import MASK, provider_error
from opspilot.services import build_container
from opspilot.settings import PROJECT_ROOT, Settings
from tests.support import ScriptedLLM, start_case, steps_of

if TYPE_CHECKING:
    from tests.conftest import ContainerFactory

SECRET_PROMPT = "the quarterly acquisition target is Initech"


@pytest.fixture(scope="module")
def catalog(base_settings: Settings) -> ModelCatalog:
    return ModelCatalog.load(base_settings.models_config_path)


class LiveStub:
    """A live provider stand-in: priced from the real catalog, answering from a script (exceptions are raised)."""

    provider = "openai"

    def __init__(self, catalog: ModelCatalog, *script: Exception | None, delay_s: float = 0.0) -> None:
        self.catalog = catalog
        self.script = list(script)
        self.delay_s = delay_s
        self.sent: list[LLMRequest] = []

    async def complete(self, request: LLMRequest) -> LLMResponse:
        self.sent.append(request)
        await asyncio.sleep(self.delay_s)
        failure = self.script.pop(0) if self.script else None
        if failure is not None:
            raise failure
        return self.answer(request)

    def answer(self, request: LLMRequest, stop_reason: str = "stop") -> LLMResponse:
        model = self.catalog.model_for(self.provider, request.tier).model
        usage = LLMUsage(input_tokens=1000, output_tokens=200, cache_read_tokens=600)
        return LLMResponse(
            text='{"ok": true}',
            provider=self.provider,
            model=model,
            tier=request.tier,
            usage=usage,
            latency_ms=1.0,
            cost_usd=self.catalog.cost_usd(model, usage),
            stop_reason=stop_reason,
            service_tier="default",
        )


def _request(tier: str = "frontier", *, max_output_tokens: int = 1000) -> LLMRequest:
    return LLMRequest(
        task="synthesize",
        tier=tier,
        system="Operator instructions.",
        messages=[LLMMessage(role="user", content=SECRET_PROMPT)],
        max_output_tokens=max_output_tokens,
        metadata={"tenant_id": "tenant-a", "run_id": "run-1"},
    )


def _http_error(status: int | None, *, retry_after_s: float | None = None) -> LLMProviderError:
    error = LLMProviderError(f"HTTP {status}", details={"status": status, "retry_after_s": retry_after_s})
    error.retryable = status is None or status >= 429
    return error


def _meter(
    catalog: ModelCatalog, path: Path, stub: LiveStub, *, ceiling_usd: float = 1.0
) -> tuple[MeteredLLMClient, list[float]]:
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    return MeteredLLMClient(stub, catalog, SpendLedger(path), ceiling_usd=ceiling_usd, sleep=sleep), slept


CALL_USD = (400 * 2.00 + 600 * 0.10 + 200 * 10.00) / 1e6  # one LiveStub answer on gpt-6.2-sol


# ---- the ceiling ----------------------------------------------------------------------------------------------------
async def test_a_request_whose_worst_case_does_not_fit_is_never_sent(
    catalog: ModelCatalog, tmp_path: Path
) -> None:
    stub = LiveStub(catalog)
    meter, _ = _meter(catalog, tmp_path / "ledger.jsonl", stub, ceiling_usd=0.009)
    with pytest.raises(LLMBudgetExceededError, match=r"\$0.01 ceiling for openai") as error:
        await meter.complete(_request())  # 1,000 output tokens alone could cost $0.01
    assert stub.sent == []
    assert error.value.retryable  # nothing is wrong with the run: it can go on once the ceiling is raised
    assert (meter.refused, meter.ledger.committed_usd("openai")) == (1, 0.0)

    await meter.complete(_request(max_output_tokens=100))  # a request that fits still goes out
    assert len(stub.sent) == 1


async def test_the_billed_amount_replaces_the_reservation(catalog: ModelCatalog, tmp_path: Path) -> None:
    meter, _ = _meter(catalog, tmp_path / "ledger.jsonl", LiveStub(catalog))
    response = await meter.complete(_request())
    assert response.cost_usd == pytest.approx(CALL_USD)
    assert response.cost_usd < meter.worst_case_usd(_request())
    assert meter.ledger.settled_usd("openai") == pytest.approx(CALL_USD)
    assert meter.ledger.unresolved("openai") == []
    assert meter.remaining_usd == pytest.approx(1.0 - CALL_USD)
    (entry,) = meter.settled
    assert (entry.outcome, entry.service_tier, entry.cache_read_tokens) == ("ok", "default", 600)
    assert entry.usd_without_cache == pytest.approx((1000 * 2.00 + 200 * 10.00) / 1e6)


async def test_concurrent_requests_cannot_overshoot_together(catalog: ModelCatalog, tmp_path: Path) -> None:
    probe, _ = _meter(catalog, tmp_path / "probe.jsonl", LiveStub(catalog))
    worst_case = probe.worst_case_usd(_request())
    stub = LiveStub(catalog, delay_s=0.02)  # every request is in flight before the first one settles
    path = tmp_path / "ledger.jsonl"
    # two meters on one ledger file: two worker processes as far as the ledger can tell
    meters = [_meter(catalog, path, stub, ceiling_usd=worst_case * 3.5)[0] for _ in range(2)]
    results = await asyncio.gather(
        *(meters[i % 2].complete(_request()) for i in range(10)), return_exceptions=True
    )
    assert len(stub.sent) == 3
    assert sum(isinstance(result, LLMBudgetExceededError) for result in results) == 7


async def test_the_ledger_survives_restarts_and_holds_no_prompt_text(
    catalog: ModelCatalog, tmp_path: Path
) -> None:
    path = tmp_path / "ledger.jsonl"
    first, _ = _meter(catalog, path, LiveStub(catalog))
    await first.complete(_request())
    restarted, _ = _meter(catalog, path, LiveStub(catalog), ceiling_usd=CALL_USD + 0.001)
    assert restarted.ledger.settled_usd("openai") == pytest.approx(CALL_USD)
    with pytest.raises(LLMBudgetExceededError):
        await restarted.complete(_request())
    assert restarted.ledger.settled_usd("anthropic") == 0.0  # each provider has its own balance
    text = path.read_text(encoding="utf-8")
    assert SECRET_PROMPT not in text
    assert "Operator instructions" not in text
    assert [json.loads(line)["event"] for line in text.splitlines()] == ["reserved", "settled"]


# ---- failures and retries -----------------------------------------------------------------------------------------
async def test_an_http_error_costs_nothing_and_is_retried_with_backoff(
    catalog: ModelCatalog, tmp_path: Path
) -> None:
    stub = LiveStub(catalog, _http_error(429, retry_after_s=7), _http_error(503))
    meter, slept = _meter(catalog, tmp_path / "ledger.jsonl", stub)
    await meter.complete(_request())
    assert len(stub.sent) == 3
    assert slept == [7.0, 4.0]  # the provider's own hint, then exponential
    assert meter.ledger.committed_usd("openai") == pytest.approx(CALL_USD)
    assert [entry.outcome for entry in meter.settled] == ["not_billed", "not_billed", "ok"]


async def test_an_unknown_outcome_keeps_its_reservation(catalog: ModelCatalog, tmp_path: Path) -> None:
    """A dropped connection says nothing about whether the provider did the work and billed it."""
    stub = LiveStub(catalog, *[_http_error(None)] * MAX_ATTEMPTS)
    meter, _ = _meter(catalog, tmp_path / "ledger.jsonl", stub)
    with pytest.raises(LLMProviderError):
        await meter.complete(_request())
    assert len(stub.sent) == MAX_ATTEMPTS
    assert meter.ledger.settled_usd("openai") == 0.0
    assert meter.ledger.committed_usd("openai") == pytest.approx(
        MAX_ATTEMPTS * meter.worst_case_usd(_request())
    )


async def test_a_cancelled_request_keeps_its_reservation(catalog: ModelCatalog, tmp_path: Path) -> None:
    meter, _ = _meter(catalog, tmp_path / "ledger.jsonl", LiveStub(catalog, delay_s=30))
    task = asyncio.create_task(meter.complete(_request()))
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(meter.ledger.unresolved("openai")) == 1


async def test_a_rejected_request_is_not_retried(catalog: ModelCatalog, tmp_path: Path) -> None:
    stub = LiveStub(catalog, _http_error(400))
    meter, slept = _meter(catalog, tmp_path / "ledger.jsonl", stub)
    with pytest.raises(LLMProviderError):
        await meter.complete(_request())
    assert (len(stub.sent), slept, meter.ledger.committed_usd("openai")) == (1, [], 0.0)


async def test_a_billed_refusal_is_settled_at_its_price(catalog: ModelCatalog, tmp_path: Path) -> None:
    stub = LiveStub(catalog)
    stub.script = [
        ModelDeclinedError("declined", response=stub.answer(_request(), "content_filter"), details={})
    ]
    meter, _ = _meter(catalog, tmp_path / "ledger.jsonl", stub)
    with pytest.raises(ModelDeclinedError):
        await meter.complete(_request())
    assert [entry.outcome for entry in meter.settled] == ["declined"]
    assert meter.ledger.settled_usd("openai") == pytest.approx(CALL_USD)


# ---- wiring ---------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize(("budget", "sdk_retries"), [(None, 2), (0.5, 0)])
@pytest.mark.parametrize("provider", ["anthropic", "openai"])
def test_one_setting_puts_the_ceiling_around_a_live_provider(
    catalog: ModelCatalog, tmp_path: Path, provider: str, budget: float | None, sdk_retries: int
) -> None:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        llm_provider=provider,  # type: ignore[arg-type]
        anthropic_api_key="sk-ant-test-not-a-real-key",  # type: ignore[arg-type]
        openai_api_key="sk-test-not-a-real-key",  # type: ignore[arg-type]
        llm_budget_usd=budget,
        llm_ledger_path=tmp_path / "ledger.jsonl",
    )
    client = provider_client(settings, catalog)
    assert isinstance(client, MeteredLLMClient) == (budget is not None)
    adapter: Any = client.inner if isinstance(client, MeteredLLMClient) else client
    assert isinstance(adapter, AnthropicClient | OpenAIClient)
    # under a ceiling the meter does the retrying: an SDK retry would be a billable request it never sees
    assert adapter._client.max_retries == sdk_retries


def test_the_shipped_env_example_is_a_working_configuration(base_settings: Settings, tmp_path: Path) -> None:
    """Blank values in .env (`PII_VAULT_KEY=`) mean "not set": copying the example must give a running app."""
    settings = Settings(_env_file=PROJECT_ROOT / ".env.example")  # type: ignore[call-arg]
    assert (settings.llm_provider, settings.pii_vault_key, settings.openai_api_key) == ("mock", None, None)
    Fernet(settings.vault_fernet_key())
    database = f"sqlite+aiosqlite:///{(tmp_path / 'example.db').as_posix()}"
    assert build_container(settings.model_copy(update={"database_url": database})).router.provider == "mock"


# ---- runs ------------------------------------------------------------------------------------------------------------
class _Priced:
    """MockLLM answers sold at live prices, so the engine and the eval harness meet a real ceiling."""

    provider = "openai"

    def __init__(self, catalog: ModelCatalog) -> None:
        self.catalog = catalog
        self.inner = MockLLM(catalog)

    async def complete(self, request: LLMRequest) -> LLMResponse:
        response = await self.inner.complete(request)
        model = self.catalog.model_for(self.provider, request.tier).model
        return response.model_copy(
            update={
                "provider": self.provider,
                "model": model,
                "cost_usd": self.catalog.cost_usd(model, response.usage),
            }
        )


async def test_a_run_waits_at_its_checkpoint_when_the_ceiling_is_reached(
    make_container: ContainerFactory, catalog: ModelCatalog, tmp_path: Path, cases: dict[str, dict[str, Any]]
) -> None:
    meter = MeteredLLMClient(
        _Priced(catalog), catalog, SpendLedger(tmp_path / "ledger.jsonl"), ceiling_usd=0.0001
    )
    container = await make_container(provider=meter)
    run = await start_case(container, cases["acme-001"])
    assert run.status == RunState.PLANNING
    assert "ceiling for openai" in (run.error or "")
    meter.ceiling_usd = 1.0
    done = await container.engine.resume(run.tenant_id, run.id)
    assert (done.status, done.error) == (RunState.COMPLETED, None)
    assert done.total_cost_usd == pytest.approx(meter.ledger.settled_usd("openai"), abs=1e-7)


async def test_what_a_failed_attempt_spent_stays_on_the_run(
    make_container: ContainerFactory, catalog: ModelCatalog, cases: dict[str, dict[str, Any]]
) -> None:
    """Repairs that never validate and refusals are billed. The run they belong to has to show it."""
    declined = LiveStub(catalog).answer(_request("fast"), "content_filter")
    outage = LLMProviderError("overloaded")
    model = ScriptedLLM(
        MockLLM(catalog),
        {"plan": [ModelDeclinedError("declined", response=declined, details={}), outage]},
    )
    container = await make_container(provider=model)
    parked = await start_case(container, cases["acme-001"])
    assert parked.status == RunState.PLANNING
    assert parked.total_cost_usd == pytest.approx(declined.cost_usd)
    assert (parked.total_input_tokens, parked.total_cache_read_tokens, parked.llm_calls) == (1000, 600, 2)

    done = await container.engine.resume(parked.tenant_id, parked.id)
    assert done.status == RunState.COMPLETED
    steps_usd = sum(step.cost_usd for step in await steps_of(container, done))
    assert done.total_cost_usd == pytest.approx(steps_usd + declined.cost_usd)


async def test_a_run_that_fails_for_good_records_what_the_failing_step_spent(
    make_container: ContainerFactory, catalog: ModelCatalog, cases: dict[str, dict[str, Any]]
) -> None:
    stub = LiveStub(catalog)
    refusals = [
        ModelDeclinedError("declined", response=stub.answer(_request(tier), "content_filter"), details={})
        for tier in ("fast", "frontier")
    ]
    container = await make_container(provider=ScriptedLLM(MockLLM(catalog), {"plan": list(refusals)}))
    run = await start_case(container, cases["acme-001"])
    assert run.status == RunState.FAILED
    failure = (await steps_of(container, run))[-1]
    assert (failure.step_type, failure.llm_calls, failure.input_tokens) == ("failure", 2, 2000)
    assert failure.cost_usd == pytest.approx(sum(item.response.cost_usd for item in refusals))
    assert run.total_cost_usd == pytest.approx(failure.cost_usd)


# ---- the eval runner ------------------------------------------------------------------------------------------------
async def test_a_live_arm_stops_at_the_ceiling_without_scoring_the_case_it_cut_short(
    make_container: ContainerFactory, catalog: ModelCatalog, tmp_path: Path
) -> None:
    subset = _stratified_sample(load_cases(), 9)
    # Room for the fast tier but never for a frontier call (8,192 output tokens could cost $0.08). Each tenant's first
    # case is fast-only, so however the tenants interleave, some cases finish and the first frontier one stops the arm.
    ceiling = 0.06
    meter = MeteredLLMClient(
        _Priced(catalog), catalog, SpendLedger(tmp_path / "ledger.jsonl"), ceiling_usd=ceiling
    )
    harness = EvalHarness(await make_container(provider=meter), judge=False, traces_dir=tmp_path / "traces")
    results = await harness.run_arm(subset, ARMS["routed"])
    assert 0 < len(results) < len(subset)
    assert all(result.error is None for result in results)
    order = [case["case_id"] for case in subset]
    assert [r.case_id for r in results] == sorted((r.case_id for r in results), key=order.index)
    assert meter.refused >= 1
    assert "gpt-6.2-sol" not in {entry.model for entry in meter.settled}
    assert meter.ledger.committed_usd("openai") <= ceiling

    spend = spend_report(meter)
    assert spend["billed_usd"] >= round(sum(result.cost_usd for result in results), 6)
    assert [row["model"] for row in spend["by_model"]] == ["gpt-6-luna"]
    missing = missing_cases(subset, ARMS["routed"], results)
    assert sorted([*missing, *(result.case_id for result in results)]) == sorted(order)
    summary = summarize(results, ARMS["routed"]) | {"not_run": missing}
    assert summary["cases"] == len(results)
    assert f"routed: {len(missing)} of 9 cases were not run" in check_gates(summary, GATES)
    markdown = render_markdown(
        {
            "generated_at": "test",
            "llm_provider": "openai",
            "cases": 9,
            "cases_by_tenant": {},
            "arms": {"routed": summary},
            "gate": {"passed": False, "failures": []},
            "wall_time_s": 1.0,
        }
    )
    assert f"stopped `routed` after {len(results)} of 9 cases. Not run: {', '.join(missing)}." in markdown
    traces = {path.name for path in (tmp_path / "traces").iterdir()}
    assert {f"routed.{result.case_id}.json" for result in results} <= traces


def test_the_lowest_ceiling_wins(tmp_path: Path) -> None:
    ledger = tmp_path / "ledger.jsonl"
    entry = {"id": "1", "event": "settled", "at": "2026-01-01T00:00:00Z", "provider": "openai"}
    ledger.write_text(json.dumps({**entry, "tier": "fast", "model": "m", "task": "plan", "usd": 0.4}) + "\n")
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        llm_provider="openai",
        llm_ledger_path=ledger,
    )
    capped = settings.model_copy(update={"llm_budget_usd": 0.45})
    assert with_ceiling(settings, max_budget_usd=0.2, max_total_usd=None).llm_budget_usd == pytest.approx(0.6)
    assert with_ceiling(settings, max_budget_usd=0.2, max_total_usd=0.5).llm_budget_usd == 0.5
    assert with_ceiling(capped, max_budget_usd=0.2, max_total_usd=0.5).llm_budget_usd == 0.45


def test_a_live_eval_refuses_to_start_without_a_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    live = Settings(_env_file=None, llm_provider="openai")  # type: ignore[call-arg]
    monkeypatch.setattr("evals.run_eval.get_settings", lambda: live)
    with pytest.raises(SystemExit, match="is billed: pass --max-budget-usd"):
        main(["--mode", "routed", "--limit", "1", "--out", "evals/reports/live/openai"])


def test_a_live_eval_never_replaces_the_reports_of_the_deterministic_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`--compare` on a live model would have written its results over the committed benchmark, and over the decisions
    that the policy simulator replays."""
    live = Settings(_env_file=None, llm_provider="openai")  # type: ignore[call-arg]
    monkeypatch.setattr("evals.run_eval.get_settings", lambda: live)
    for where in ([], ["--out", str(live.reports_dir)], ["--stem", "live"]):
        with pytest.raises(SystemExit, match=r"would overwrite the reports .* pass --out"):
            main(["--compare", "--max-budget-usd", "1", *where])


def test_failed_cases_are_read_back_for_a_targeted_rerun(tmp_path: Path) -> None:
    path = tmp_path / "run.cases.jsonl"
    rows = [("acme-002", False), ("acme-001", True), ("nova-003", False), ("acme-002", False)]
    path.write_text("".join(json.dumps({"case_id": c, "passed": p}) + "\n" for c, p in rows))
    assert failed_case_ids(path) == ["acme-002", "nova-003"]
    path.write_text(json.dumps({"case_id": "acme-001", "passed": True}) + "\n")
    assert main(["--mode", "routed", "--failed-from", str(path)]) == 0  # nothing failed: nothing to run


# ---- credentials ------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "message",
    [
        "Incorrect API key provided: sk-proj-AbC123***********************xYz9. You can find your key at ...",
        "invalid x-api-key: sk-ant-api03-Zm9vYmFyYmF6cXV4-AA",
        "API key not valid: AIzaSyD-ThisIsNotARealKey1234567890",
        "request failed with headers {'Authorization': 'Bearer eyJhbGciOi.payload.signature'}",
    ],
)
def test_provider_errors_never_carry_a_credential(message: str) -> None:
    error = provider_error("openai", ValueError(message))
    assert MASK in error.message
    for fragment in ("AbC123", "xYz9", "Zm9v", "SyD", "eyJ"):
        assert fragment not in error.message


@pytest.mark.parametrize(
    ("headers", "expected"), [({"retry-after": "3"}, 3.0), ({"retry-after": "Wed, 21 Oct"}, None), ({}, None)]
)
def test_the_providers_retry_hint_is_kept(headers: dict[str, str], expected: float | None) -> None:
    exc = ValueError("slow down")
    exc.response = SimpleNamespace(headers=headers)  # type: ignore[attr-defined]
    assert provider_error("openai", exc).details["retry_after_s"] == expected
