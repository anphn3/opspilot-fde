"""Legacy-integration safety: retry semantics per request class, the per-tenant circuit breaker, and what an ERP
outage does to runs - they park and recover; they never pile onto a down system or act on missing evidence."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

import httpx
import pytest

from opspilot.agent.states import RunState
from opspilot.core.clock import ManualClock
from opspilot.core.config import ConnectorSpec
from opspilot.core.errors import (
    AmbiguousOutcomeError,
    CircuitOpenError,
    ToolNotFoundError,
    ToolRejectedError,
    TransientToolError,
)
from opspilot.mock_enterprise.state import FaultRule
from opspilot.services import load_registry
from opspilot.settings import Settings
from opspilot.tools.connectors import CircuitBreaker, ConnectorTuning, HttpConnector
from tests.support import side_effects, start_case

if TYPE_CHECKING:
    from tests.conftest import ContainerFactory

ACME = "acme-finops"


class Downstream:
    """A scripted system of record: each request gets the next scripted answer (then 200 OK)."""

    def __init__(self, *answers: int | str) -> None:
        self.answers = list(answers)
        self.requests: list[httpx.Request] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.answers.pop(0) if self.answers else 200
        if answer == "hang":
            await asyncio.sleep(3600)
        if answer == "refuse":
            raise httpx.ConnectError("connection refused", request=request)
        assert isinstance(answer, int)
        return httpx.Response(answer, json={"error": f"status {answer}"} if answer >= 400 else {"ok": True})


@pytest.fixture(scope="module")
def erp_spec(base_settings: Settings) -> ConnectorSpec:
    spec = load_registry(base_settings.tenants_dir).get(ACME).connectors["erp"]
    assert (spec.retry.max_attempts, spec.circuit_breaker.failure_threshold) == (4, 8)
    return spec


@asynccontextmanager
async def _connector(
    spec: ConnectorSpec, downstream: Downstream, clock: ManualClock, *, timeout_scale: float = 0.01
) -> AsyncIterator[HttpConnector]:
    async with httpx.AsyncClient(transport=httpx.MockTransport(downstream)) as client:
        tuning = ConnectorTuning(backoff_scale=0.0, timeout_scale=timeout_scale, seed=7)
        yield HttpConnector(f"{ACME}/erp", spec, client, clock=clock, tuning=tuning)


async def _until(condition: Callable[[], bool], within_s: float = 5.0) -> None:
    deadline = time.monotonic() + within_s
    while not condition():
        assert time.monotonic() < deadline, "condition not reached in time"
        await asyncio.sleep(0.005)


# ---- retry semantics differ by request class ----------------------------------------------------------------------
@pytest.mark.parametrize(
    ("method", "answers", "error", "sent"),
    [
        ("GET", [500, 500, 200], None, 3),  # reads retry transient failures ...
        ("GET", [429, 200], None, 2),
        ("GET", [500] * 4, TransientToolError, 4),  # ... a bounded number of times
        ("GET", [404], ToolNotFoundError, 1),  # an answer is an answer: never retried
        ("GET", [422], ToolRejectedError, 1),
        ("POST", [500], AmbiguousOutcomeError, 1),  # a write may have committed: never retried blindly
        ("POST", ["hang"], AmbiguousOutcomeError, 1),
        ("POST", ["refuse"], TransientToolError, 1),  # never reached the server: safe to retry higher up
        ("POST", [429], TransientToolError, 1),
        ("POST", [422], ToolRejectedError, 1),
    ],
)
async def test_retry_semantics_follow_the_request_class(
    erp_spec: ConnectorSpec, method: str, answers: list[Any], error: type[Exception] | None, sent: int
) -> None:
    downstream = Downstream(*answers)
    async with _connector(erp_spec, downstream, ManualClock()) as erp:
        call = erp.request(
            method,
            "/refunds" if method == "POST" else "/invoices/INV-1",
            mutating=method == "POST",
            json_body={"amount": 1} if method == "POST" else None,
            idempotency_key="k-1" if method == "POST" else None,
        )
        if error is None:
            assert (await call).status == 200
        else:
            with pytest.raises(error):
                await call
    assert len(downstream.requests) == sent


# ---- the circuit breaker --------------------------------------------------------------------------------------------
def test_the_breaker_opens_fails_fast_and_probes_with_a_single_trial() -> None:
    clock = ManualClock()
    breaker = CircuitBreaker(failure_threshold=3, reset_timeout_s=30, clock=clock)
    for _ in range(3):
        breaker.before_call("erp")
        breaker.record_failure()
    with pytest.raises(CircuitOpenError, match="circuit open"):
        breaker.before_call("erp")
    clock.advance(31)
    breaker.before_call("erp")  # half-open: exactly one trial request goes through
    with pytest.raises(CircuitOpenError, match="trial request in flight"):
        breaker.before_call("erp")
    breaker.record_failure()  # the trial failed: open for another reset period
    with pytest.raises(CircuitOpenError, match="circuit open"):
        breaker.before_call("erp")
    clock.advance(31)
    breaker.before_call("erp")
    breaker.record_success()  # the trial succeeded: closed
    breaker.before_call("erp")
    breaker.before_call("erp")
    assert breaker.failures == 0
    assert breaker.opened_at is None


async def test_a_cancelled_trial_request_does_not_wedge_the_circuit(erp_spec: ConnectorSpec) -> None:
    clock = ManualClock()
    downstream = Downstream(*([500] * 8), "hang")
    async with _connector(erp_spec, downstream, clock, timeout_scale=10.0) as erp:
        for _ in range(2):  # two reads x 4 attempts = 8 failures: the circuit opens
            with pytest.raises(TransientToolError):
                await erp.request("GET", "/invoices/INV-1")
        with pytest.raises(CircuitOpenError):
            await erp.request("GET", "/invoices/INV-1")
        assert len(downstream.requests) == 8  # the open circuit sent nothing

        clock.advance(31)
        trial = asyncio.create_task(erp.request("GET", "/invoices/INV-1"))
        await _until(lambda: len(downstream.requests) == 9)
        trial.cancel()  # e.g. the caller went away mid-request
        with pytest.raises(asyncio.CancelledError):
            await trial

        response = await erp.request("GET", "/invoices/INV-1")  # the next call may probe again ...
    assert response.status == 200
    assert erp.breaker.opened_at is None  # ... and its success closes the circuit


# ---- an ERP outage, end to end ------------------------------------------------------------------------------------
async def test_an_erp_outage_parks_runs_fails_fast_and_recovers_exactly_once(
    make_container: ContainerFactory, cases: dict[str, dict[str, Any]]
) -> None:
    clock = ManualClock()
    container = await make_container(clock=clock)
    container.mock_state.reset(ACME)
    container.mock_state.add_fault(
        FaultRule(tenant_id=ACME, system="erp", method="GET", kind="error_500", remaining=10_000)
    )
    runs = [
        await start_case(container, cases[case_id], reset=False)
        for case_id in ("acme-001", "acme-003", "acme-004")
    ]

    assert [run.status for run in runs] == [RunState.TOOL_EXECUTION] * 3  # parked, not failed, not guessed
    assert all("get_invoice unavailable" in (run.error or "") for run in runs)
    assert "circuit open" in (runs[2].error or "")
    erp_requests = [r for r in container.mock_state.ledger(ACME)["requests"] if r["system"] == "erp"]
    assert len(erp_requests) == 8  # two runs opened the circuit; the third sent nothing to the failing ERP
    assert side_effects(container, ACME) == []

    nova = await start_case(container, cases["nova-001"])  # the breaker is per tenant and connector
    assert nova.status == cases["nova-001"]["expected"]["status"]

    container.mock_state.clear_faults()  # the ERP is back
    clock.advance(31)  # past the breaker's reset timeout: the first resumed run is its trial request
    assert sorted(await container.engine.recover_stale(older_than_s=0)) == sorted(run.id for run in runs)
    for run in runs:
        done = await container.engine.get_run(ACME, run.id)
        assert (done.status, done.outcome, done.error) == (RunState.COMPLETED, "action_executed", None)
        assert len(side_effects(container, ACME, run.id)) == 1
