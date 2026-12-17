"""Mandatory test 2 - exactly-once side effects against systems of record that are NOT idempotent themselves.

The mock ERP/ITSM ignore Idempotency-Key headers (like many legacy systems), so every duplicate that got
through would show up as a second ledger entry. Concurrency, retries, crashes, timeouts after commit and
duplicate webhooks must still produce exactly one.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import pytest

from opspilot.agent.states import RunState
from opspilot.core.clock import ManualClock
from opspilot.core.errors import (
    ConflictError,
    IdempotencyInProgressError,
    IdempotencyKeyConflictError,
    IdempotencyKeyRequiredError,
    SideEffectNotPermittedError,
)
from opspilot.core.models import AuditEvent, IdempotencyRecord
from opspilot.mock_enterprise.state import FaultRule
from opspilot.services import Container
from opspilot.tools.connectors import ConnectorTuning
from opspilot.tools.executor import ToolCallRequest, ToolResult
from tests.support import (
    approval_id_of,
    find_runs,
    principal,
    rows,
    side_effects,
    start_case,
    step_keys,
)

if TYPE_CHECKING:
    from tests.conftest import ContainerFactory

ACME = "acme-finops"
REFUND = {
    "invoice_id": "INV-1001",
    "amount": 45.0,
    "reason": "duplicate_charge",
    "destination_account": "pm_visa_4417_brightline",
    "memo": "duplicate charge on INV-1001",
}


def _call(key: str | None, **changes: Any) -> ToolCallRequest:
    return ToolCallRequest(tool="issue_refund", args={**REFUND, **changes}, idempotency_key=key)


async def _execute(container: Container, call: ToolCallRequest) -> ToolResult:
    return await container.executor.execute(container.registry.get(ACME), call, allow_side_effects=True)


def _refunds(container: Container) -> list[dict[str, Any]]:
    return list(container.mock_state.ledger(ACME)["refunds"])


def _requests(container: Container, method: str) -> list[dict[str, Any]]:
    return [
        r
        for r in container.mock_state.ledger(ACME)["requests"]
        if r["method"] == method and r["path"].endswith("/refunds")
    ]


def _fault(
    container: Container, kind: str, *, remaining: int = 1, hang_seconds: float = 5.0, latency_ms: float = 0.0
) -> None:
    container.mock_state.add_fault(
        FaultRule(
            tenant_id=ACME,
            system="erp",
            method="POST",
            path_pattern=r"/refunds$",
            kind=kind,
            remaining=remaining,
            hang_seconds=hang_seconds,  # type: ignore[arg-type]
            latency_ms=latency_ms,
        )
    )


async def _eventually(predicate: Callable[[], bool], within_s: float = 10.0) -> None:
    deadline = time.monotonic() + within_s
    while not predicate():
        assert time.monotonic() < deadline, "condition not reached in time"
        await asyncio.sleep(0.01)


async def test_store_runs_an_operation_once_under_concurrency(container: Container) -> None:
    calls = 0

    async def operation() -> dict[str, Any]:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return {"call": calls}

    outcomes = await asyncio.gather(
        *(
            container.idempotency.execute(
                tenant_id=ACME, scope="test", key="k-1", request_hash="h", operation=operation
            )
            for _ in range(10)
        )
    )
    assert calls == 1
    assert [outcome.response for outcome in outcomes] == [{"call": 1}] * 10
    assert sorted(outcome.replayed for outcome in outcomes) == [False] + [True] * 9


async def test_ten_concurrent_retries_issue_exactly_one_refund(container: Container) -> None:
    results = await asyncio.gather(*(_execute(container, _call("retry-storm-1")) for _ in range(10)))

    assert all(result.ok for result in results)
    assert sorted(result.replayed for result in results) == [False] + [True] * 9
    assert len({result.output["refund_id"] for result in results if result.output}) == 1
    refunds = _refunds(container)
    assert len(refunds) == 1
    assert refunds[0]["reference"] == "retry-storm-1"
    assert len(_requests(container, "POST")) == 1
    (record,) = await rows(container, IdempotencyRecord, key="retry-storm-1")
    assert (record.status, record.attempts) == ("completed", 1)


async def test_late_duplicate_delivery_replays_the_stored_receipt(container: Container) -> None:
    first = await _execute(container, _call("webhook-42"))
    duplicate = await _execute(
        container, _call("webhook-42", amount=45)
    )  # same request, different JSON spelling
    assert first.ok
    assert duplicate.ok
    assert duplicate.replayed
    assert duplicate.output == first.output
    assert len(_refunds(container)) == 1
    assert len(_requests(container, "POST")) == 1


async def test_reusing_a_key_for_a_different_request_is_refused(container: Container) -> None:
    assert (await _execute(container, _call("reused-key"))).ok
    with pytest.raises(IdempotencyKeyConflictError):
        await _execute(container, _call("reused-key", amount=44.0))
    assert len(_refunds(container)) == 1


@pytest.mark.parametrize(
    ("kind", "committed"),
    [("commit_then_500", True), ("commit_then_timeout", True), ("error_500", False), ("timeout", False)],
)
async def test_ambiguous_write_outcomes_are_reconciled_not_repeated(
    container: Container, kind: str, committed: bool
) -> None:
    """A 5xx or timeout on a write says nothing about whether it committed: the executor looks the write up
    by its reference before deciding to retry."""
    _fault(container, kind)
    result = await _execute(container, _call("ambiguous-1"))

    assert result.ok
    assert result.reconciled is committed
    refunds = _refunds(container)
    assert len(refunds) == 1
    assert refunds[0]["reference"] == "ambiguous-1"
    assert len(_requests(container, "POST")) == (1 if committed else 2)
    assert len(_requests(container, "GET")) == 1  # one reconciliation lookup before any retry


async def test_unresolved_outage_leaves_an_ambiguous_record_that_the_next_attempt_reconciles(
    container: Container,
) -> None:
    _fault(container, "error_500", remaining=10)
    first = await _execute(container, _call("outage-1"))
    assert (first.ok, first.retryable, first.error_code) == (False, True, "tool_ambiguous_outcome")
    (record,) = await rows(container, IdempotencyRecord, key="outage-1")
    assert record.status == "ambiguous"
    assert _refunds(container) == []

    container.mock_state.clear_faults()
    second = await _execute(container, _call("outage-1"))
    assert second.ok
    assert not second.replayed
    assert len(_refunds(container)) == 1


async def test_business_rejections_are_recorded_and_replayed_without_a_second_call(
    container: Container,
) -> None:
    first = await _execute(container, _call("too-much", amount=500.0))
    second = await _execute(container, _call("too-much", amount=500.0))

    for result in (first, second):
        assert (result.ok, result.error_code, result.retryable) == (False, "tool_rejected", False)
        assert "exceeds_refundable_balance" in (result.error or "")
    assert len(_requests(container, "POST")) == 1
    assert _refunds(container) == []
    (record,) = await rows(container, IdempotencyRecord, key="too-much")
    assert record.status == "failed"


@pytest.mark.parametrize("committed", [False, True])
async def test_crashed_owner_is_taken_over_after_its_lease_without_a_second_write(
    make_container: ContainerFactory, committed: bool
) -> None:
    """A worker dies holding the key - before the downstream commit (latency fault) or after it (hang after
    commit). Retries inside the lease wait; after expiry the next caller reconciles first."""
    clock = ManualClock()
    container = await make_container(
        clock=clock,
        idempotency_lease_seconds=5.0,
        tuning=ConnectorTuning(backoff_scale=0.0, timeout_scale=10.0, seed=7),
    )
    if committed:
        _fault(container, "commit_then_timeout", hang_seconds=60.0)
    else:
        _fault(container, "latency", latency_ms=60_000)

    worker = asyncio.create_task(_execute(container, _call("lease-1")))
    if committed:
        await _eventually(lambda: len(_refunds(container)) == 1)
    else:
        await _eventually(lambda: len(_requests(container, "POST")) == 1)
    worker.cancel()  # the process dies mid-call
    with pytest.raises(asyncio.CancelledError):
        await worker
    (record,) = await rows(container, IdempotencyRecord, key="lease-1")
    assert record.status == "in_progress"

    container.idempotency.wait_timeout = 0.3
    with pytest.raises(IdempotencyInProgressError):  # live lease: wait, never execute concurrently
        await _execute(container, _call("lease-1"))
    container.idempotency.wait_timeout = 60.0

    clock.advance(6)
    result = await _execute(container, _call("lease-1"))
    assert result.ok
    assert result.reconciled is committed
    assert not result.replayed
    assert len(_refunds(container)) == 1
    assert len(_requests(container, "POST")) == (1 if committed else 2)
    (record,) = await rows(container, IdempotencyRecord, key="lease-1")
    assert (record.status, record.attempts) == ("completed", 2)


async def test_side_effects_require_the_commit_path_and_a_key(container: Container) -> None:
    tenant = container.registry.get(ACME)
    with pytest.raises(SideEffectNotPermittedError):
        await container.executor.execute(tenant, _call("k"), allow_side_effects=False)
    for key in (None, ""):
        with pytest.raises(IdempotencyKeyRequiredError):
            await container.executor.execute(tenant, _call(key), allow_side_effects=True)
    assert container.mock_state.requests == []


async def test_duplicate_run_requests_create_one_run(
    container: Container, cases: dict[str, dict[str, Any]]
) -> None:
    case = cases["acme-001"]  # $45 duplicate charge: auto-approved, executes a refund
    container.mock_state.reset(ACME, case["fixture_overrides"])
    runs = await asyncio.gather(
        *(start_case(container, case, request_key="delivery-7", reset=False) for _ in range(10))
    )

    assert len({run.id for run in runs}) == 1
    final = await container.engine.get_run(ACME, runs[0].id)
    assert (final.status, final.outcome) == (RunState.COMPLETED, "action_executed")
    assert [run.id for run in await find_runs(container, ACME)] == [final.id]
    assert len(side_effects(container, ACME)) == 1
    assert len(await rows(container, AuditEvent, action="run.created")) == 1

    again = await start_case(container, case, request_key="delivery-7", reset=False)
    assert (again.id, again.version) == (final.id, final.version)
    assert len(side_effects(container, ACME)) == 1


async def test_ten_concurrent_identical_approvals_execute_once(
    container: Container, cases: dict[str, dict[str, Any]]
) -> None:
    run = await start_case(container, cases["acme-023"])  # $480 refund: needs a finance manager
    assert run.status == RunState.AWAITING_APPROVAL
    approval_id = approval_id_of(run)
    manager = principal(container, ACME, "u-fm-01")

    results = await asyncio.gather(
        *(
            container.approvals.decide(manager, approval_id, decision="approve", channel="slack")
            for _ in range(10)
        )
    )

    assert {approval.status for approval, _ in results} == {"approved"}
    final = await container.engine.get_run(ACME, run.id)
    assert (final.status, final.outcome) == (RunState.COMPLETED, "action_executed")
    assert len(side_effects(container, ACME, run.id)) == 1
    keys = await step_keys(container, final)
    assert keys.count("approval_decision") == 1
    assert keys.count("commit") == 1
    decided = [
        event
        for event in await rows(container, AuditEvent, run_id=run.id)
        if event.action == "approval.decided"
    ]
    assert len(decided) == 1

    approval, replayed = await container.approvals.decide(
        manager, approval_id, decision="approve"
    )  # late duplicate
    assert approval.status == "approved"
    assert replayed.version == final.version
    assert len(side_effects(container, ACME, run.id)) == 1


async def test_duplicate_decision_that_races_the_winner_replays_instead_of_failing(
    container: Container, cases: dict[str, dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deterministic version of the race above: the winning decision commits exactly between the duplicate's
    read of the approval (still pending) and its read of the run (already moved on)."""
    run = await start_case(container, cases["acme-023"])
    approval_id = approval_id_of(run)
    manager = principal(container, ACME, "u-fm-01")
    read_run = container.engine.get_run
    raced = False

    async def get_run_after_the_winner_commits(tenant_id: str, run_id: str) -> Any:
        nonlocal raced
        if not raced:
            raced = True
            await container.approvals.decide(manager, approval_id, decision="approve")
        return await read_run(tenant_id, run_id)

    monkeypatch.setattr(container.engine, "get_run", get_run_after_the_winner_commits)
    approval, final = await container.approvals.decide(manager, approval_id, decision="approve")

    assert raced
    assert approval.status == "approved"
    assert final.status == RunState.COMPLETED
    assert len(side_effects(container, ACME, run.id)) == 1


async def test_conflicting_concurrent_decisions_have_exactly_one_winner(
    container: Container, cases: dict[str, dict[str, Any]]
) -> None:
    run = await start_case(container, cases["acme-023"])
    approval_id = approval_id_of(run)
    approver, rejecter = principal(container, ACME, "u-fm-01"), principal(container, ACME, "u-fm-02")
    decisions = ["approve" if i % 2 == 0 else "reject" for i in range(10)]

    results = await asyncio.gather(
        *(
            container.approvals.decide(approver if d == "approve" else rejecter, approval_id, decision=d)  # type: ignore[arg-type]
            for d in decisions
        ),
        return_exceptions=True,
    )

    final_approval = await container.approvals.get(approver, approval_id)
    winner = final_approval.decision
    assert winner in ("approve", "reject")
    for decision, result in zip(decisions, results, strict=True):
        if decision == winner:
            assert not isinstance(result, BaseException), result
            assert result[0].status == final_approval.status
        else:
            assert isinstance(result, ConflictError), result
    final = await container.engine.get_run(ACME, run.id)
    effects = side_effects(container, ACME, run.id)
    if winner == "approve":
        assert final.status == RunState.COMPLETED
        assert len(effects) == 1
    else:
        assert final.status == RunState.REJECTED
        assert effects == []
