"""Mandatory test 3 - crash recovery and human-in-the-loop pause/resume.

A crash is simulated with `SimulatedCrash` (a BaseException: no `except Exception` can swallow it, exactly
like the process dying). Recovery happens in a *new* container - a restarted worker - on the same database
and the same downstream systems of record.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import pytest

from opspilot.agent.context import RunContext
from opspilot.agent.engine import StepRecord
from opspilot.agent.hooks import FaultHooks, SimulatedCrash
from opspilot.agent.states import TERMINAL, RunState
from opspilot.core.clock import ManualClock
from opspilot.core.errors import AuthorizationError, ConflictError, StaleRunVersionError, ValidationFailure
from opspilot.core.models import AgentRun, AgentStep, Approval
from opspilot.mock_enterprise.state import FaultRule
from opspilot.services import Container
from tests.support import (
    approval_id_of,
    find_runs,
    principal,
    rows,
    side_effects,
    start_case,
    step_keys,
    steps_of,
)

if TYPE_CHECKING:
    from tests.conftest import ContainerFactory

ACME = "acme-finops"
AUTO_PATH_CRASH_POINTS = [
    "after:plan",
    "after:retrieve",
    "before:synthesize",
    "after:synthesize",
    "after:side_effect",
]


def _assert_clean_history(steps: list[AgentStep]) -> None:
    keys = [step.step_key for step in steps]
    assert len(keys) == len(set(keys)), f"duplicated steps: {keys}"
    assert [step.seq for step in steps] == list(range(1, len(steps) + 1))


def _slack_messages(container: Container) -> list[dict[str, Any]]:
    return list(container.mock_state.ledger(ACME)["slack_messages"])


async def _only_unfinished_run(container: Container) -> AgentRun:
    (run,) = [run for run in await find_runs(container, ACME) if run.status not in TERMINAL]
    return run


@pytest.mark.parametrize("point", AUTO_PATH_CRASH_POINTS)
async def test_crash_anywhere_on_the_auto_path_recovers_exactly_once(
    point: str, make_container: ContainerFactory, cases: dict[str, dict[str, Any]]
) -> None:
    case = cases["acme-001"]  # $45 duplicate charge, auto-approved
    reference = await make_container()
    baseline = await start_case(reference, case)
    baseline_steps = await steps_of(reference, baseline)
    assert baseline.outcome == "action_executed"

    hooks = FaultHooks(crash_at={point})
    worker = await make_container(hooks=hooks)
    with pytest.raises(SimulatedCrash):
        await start_case(worker, case)
    assert hooks.fired == [point]
    crashed = await _only_unfinished_run(worker)
    effects_before = len(side_effects(worker, ACME, crashed.id))
    assert effects_before == (1 if point == "after:side_effect" else 0)

    restarted = await make_container(mock_state=worker.mock_state)  # same ERP, new process
    assert await restarted.engine.recover_stale(older_than_s=0) == [crashed.id]

    final = await restarted.engine.get_run(ACME, crashed.id)
    assert (final.status, final.outcome) == (RunState.COMPLETED, "action_executed")
    assert len(side_effects(restarted, ACME, final.id)) == 1
    steps = await steps_of(restarted, final)
    _assert_clean_history(steps)
    assert [step.step_key for step in steps] == [step.step_key for step in baseline_steps]
    assert sum(step.llm_calls for step in steps) == sum(step.llm_calls for step in baseline_steps)
    (commit,) = [step for step in steps if step.step_key == "commit"]
    assert commit.tool_io is not None
    assert commit.tool_io["replayed"] is (point == "after:side_effect")


async def test_crash_before_the_pause_resumes_into_one_approval_and_one_notification(
    make_container: ContainerFactory, cases: dict[str, dict[str, Any]]
) -> None:
    hooks = FaultHooks(crash_at={"after:synthesize"})
    worker = await make_container(hooks=hooks)
    with pytest.raises(SimulatedCrash):
        await start_case(worker, cases["acme-023"])  # $480: needs a finance manager

    restarted = await make_container(mock_state=worker.mock_state)
    crashed = await _only_unfinished_run(restarted)
    paused = await restarted.engine.resume(ACME, crashed.id)
    assert paused.status == RunState.AWAITING_APPROVAL
    assert len(await rows(restarted, Approval, run_id=paused.id)) == 1
    assert len(_slack_messages(restarted)) == 1

    _, final = await restarted.approvals.decide(
        principal(restarted, ACME, "u-fm-01"), approval_id_of(paused), decision="approve"
    )
    assert final.status == RunState.COMPLETED
    assert len(side_effects(restarted, ACME, final.id)) == 1
    _assert_clean_history(await steps_of(restarted, final))


@pytest.mark.parametrize("decision", ["approve", "edit_args"])
async def test_restart_while_awaiting_approval_then_decide(
    decision: str, make_container: ContainerFactory, cases: dict[str, dict[str, Any]]
) -> None:
    first = await make_container()
    run = await start_case(first, cases["acme-023"])
    assert run.status == RunState.AWAITING_APPROVAL
    approval_id = approval_id_of(run)
    assert side_effects(first, ACME) == []
    assert len(_slack_messages(first)) == 1

    second = await make_container(mock_state=first.mock_state)  # the original worker is gone
    assert (
        await second.engine.recover_stale(older_than_s=0) == []
    )  # a paused run waits for a human, not a sweep
    again = await second.engine.resume(ACME, run.id)
    assert again.status == RunState.AWAITING_APPROVAL
    assert again.version == run.version
    assert len(_slack_messages(second)) == 1  # already notified: no duplicate ping

    manager = principal(second, ACME, "u-fm-01")
    pending = await second.approvals.get(manager, approval_id)
    edited = {**pending.proposed_args, "amount": 300.0} if decision == "edit_args" else None
    approval, final = await second.approvals.decide(
        manager,
        approval_id,
        decision=decision,  # type: ignore[arg-type]
        edited_args=edited,
        comment="checked against the ERP",
    )

    assert approval.status == "approved"
    assert final.status == RunState.COMPLETED
    (refund,) = side_effects(second, ACME, final.id)
    assert refund["amount"] == (300.0 if decision == "edit_args" else 480.0)
    steps = await steps_of(second, final)
    _assert_clean_history(steps)
    assert [step.step_key for step in steps][-2:] == ["approval_decision", "commit"]
    assert steps[-1].approver_id == "u-fm-01"


@pytest.mark.parametrize("via", ["client_retry", "recovery_sweep"])
async def test_crash_right_after_the_decision_is_recorded(
    via: str, make_container: ContainerFactory, cases: dict[str, dict[str, Any]]
) -> None:
    hooks = FaultHooks(crash_at={"after:approval_decision"})
    first = await make_container(hooks=hooks)
    run = await start_case(first, cases["acme-023"])
    approval_id = approval_id_of(run)
    with pytest.raises(SimulatedCrash):
        await first.approvals.decide(principal(first, ACME, "u-fm-01"), approval_id, decision="approve")
    assert (await first.engine.get_run(ACME, run.id)).status == RunState.RESUMING
    assert side_effects(first, ACME) == []

    second = await make_container(mock_state=first.mock_state)
    if via == "client_retry":  # e.g. Slack redelivers the button click
        approval, final = await second.approvals.decide(
            principal(second, ACME, "u-fm-01"), approval_id, decision="approve"
        )
        assert approval.status == "approved"
    else:
        assert await second.engine.recover_stale(older_than_s=0) == [run.id]
        final = await second.engine.get_run(ACME, run.id)
    assert final.status == RunState.COMPLETED
    assert len(side_effects(second, ACME, run.id)) == 1
    _assert_clean_history(await steps_of(second, final))


async def test_edits_are_validated_and_re_checked_by_policy(
    container: Container, cases: dict[str, dict[str, Any]]
) -> None:
    run = await start_case(container, cases["acme-023"])
    approval_id = approval_id_of(run)
    manager = principal(container, ACME, "u-fm-01")
    proposed = (await container.approvals.get(manager, approval_id)).proposed_args

    for edited in (
        {**proposed, "destination_account": "pm_ach_0000_attacker"},  # BLOCK: not the payment method on file
        {**proposed, "amount": 2000.0},  # BLOCK: above the verified refundable balance
        {**proposed, "amount": -5},  # schema
        {**proposed, "reason": "because"},  # schema
        {},
    ):
        with pytest.raises(ValidationFailure):
            await container.approvals.decide(manager, approval_id, decision="edit_args", edited_args=edited)

    assert (await container.approvals.get(manager, approval_id)).status == "pending"
    assert (await container.engine.get_run(ACME, run.id)).status == RunState.AWAITING_APPROVAL
    assert side_effects(container, ACME) == []


@pytest.mark.parametrize(
    ("user_id", "reason"),
    [
        ("u-fm-01", "exceeds the approval limit"),  # finance manager: authority ends at $5,000
        ("u-bill-02", "approve permission is required"),
        ("u-aud-01", "approve permission is required"),  # auditors can see everything but approve nothing
    ],
)
async def test_approval_authority_is_enforced(
    container: Container, cases: dict[str, dict[str, Any]], user_id: str, reason: str
) -> None:
    run = await start_case(container, cases["acme-036"])  # $7,800 refund
    approval_id = approval_id_of(run)
    with pytest.raises(AuthorizationError, match=reason):
        await container.approvals.decide(principal(container, ACME, user_id), approval_id, decision="approve")
    assert side_effects(container, ACME) == []

    _, final = await container.approvals.decide(
        principal(container, ACME, "u-ctl-01"), approval_id, decision="approve"
    )
    assert final.status == RunState.COMPLETED
    assert len(side_effects(container, ACME, run.id)) == 1


async def test_requesters_cannot_approve_their_own_actions(
    container: Container, cases: dict[str, dict[str, Any]]
) -> None:
    own_request = {
        **cases["acme-023"],
        "principal": {"user_id": "u-fm-01"},
    }  # a finance manager files the refund
    run = await start_case(container, own_request)
    approval_id = approval_id_of(run)
    with pytest.raises(AuthorizationError, match="separation of duties"):
        await container.approvals.decide(
            principal(container, ACME, "u-fm-01"), approval_id, decision="approve"
        )
    pending = await container.approvals.get(principal(container, ACME, "u-fm-01"), approval_id)
    with pytest.raises(AuthorizationError, match="separation of duties"):
        await container.approvals.decide(
            principal(container, ACME, "u-fm-01"),
            approval_id,
            decision="edit_args",
            edited_args={**pending.proposed_args, "amount": 100.0},
        )

    _, final = await container.approvals.decide(
        principal(container, ACME, "u-fm-02"), approval_id, decision="approve"
    )
    assert final.status == RunState.COMPLETED
    assert len(side_effects(container, ACME, run.id)) == 1


async def test_rejection_is_final(container: Container, cases: dict[str, dict[str, Any]]) -> None:
    run = await start_case(container, cases["acme-023"])
    approval_id = approval_id_of(run)
    approval, final = await container.approvals.decide(
        principal(container, ACME, "u-fm-02"),
        approval_id,
        decision="reject",
        comment="customer already credited",
    )
    assert approval.status == "rejected"
    assert (final.status, final.outcome) == (RunState.REJECTED, "rejected_by_approver")
    with pytest.raises(ConflictError):
        await container.approvals.decide(
            principal(container, ACME, "u-fm-01"), approval_id, decision="approve"
        )
    assert side_effects(container, ACME) == []


async def test_concurrent_recovery_workers_do_not_duplicate_steps(
    make_container: ContainerFactory, cases: dict[str, dict[str, Any]]
) -> None:
    hooks = FaultHooks(crash_at={"after:retrieve"})
    worker = await make_container(hooks=hooks)
    with pytest.raises(SimulatedCrash):
        await start_case(worker, cases["acme-001"])
    crashed = await _only_unfinished_run(worker)

    workers = [await make_container(mock_state=worker.mock_state) for _ in range(3)]
    await asyncio.gather(*(w.engine.resume(ACME, crashed.id) for w in workers for _ in range(2)))

    final = await workers[0].engine.get_run(ACME, crashed.id)
    assert (final.status, final.outcome) == (RunState.COMPLETED, "action_executed")
    assert len(side_effects(worker, ACME, crashed.id)) == 1
    _assert_clean_history(await steps_of(workers[0], final))


async def test_checkpoints_use_optimistic_locking(
    make_container: ContainerFactory, cases: dict[str, dict[str, Any]]
) -> None:
    hooks = FaultHooks(crash_at={"after:plan"})
    container = await make_container(hooks=hooks)
    with pytest.raises(SimulatedCrash):
        await start_case(container, cases["acme-001"])
    stale = await _only_unfinished_run(container)
    await container.engine.resume(ACME, stale.id)  # another worker moves the run on

    record = StepRecord("probe", RunState.RETRIEVING, "retrieval", container.clock.now())
    with pytest.raises(StaleRunVersionError):
        await container.engine.checkpoint(
            stale, RunContext.model_validate(stale.context), record, RunState.TOOL_EXECUTION
        )
    assert "probe" not in await step_keys(container, stale)  # the step insert rolled back with the failed CAS
    assert (await container.engine.get_run(ACME, stale.id)).status == RunState.COMPLETED


async def test_erp_outage_at_commit_parks_the_run_until_resumed(
    container: Container, cases: dict[str, dict[str, Any]]
) -> None:
    case = cases["acme-001"]
    container.mock_state.reset(ACME, case["fixture_overrides"])
    container.mock_state.add_fault(
        FaultRule(
            tenant_id=ACME,
            system="erp",
            method="POST",
            path_pattern=r"/refunds$",
            kind="error_500",
            remaining=10,
        )
    )
    parked = await start_case(container, case, reset=False)

    assert parked.status == RunState.POLICY_CHECK
    assert "could not be confirmed" in (parked.error or "")
    assert side_effects(container, ACME) == []
    assert "commit" not in await step_keys(container, parked)

    container.mock_state.clear_faults()  # ERP is back
    final = await container.engine.resume(ACME, parked.id)
    assert (final.status, final.outcome, final.error) == (RunState.COMPLETED, "action_executed", None)
    assert len(side_effects(container, ACME, final.id)) == 1
    keys = await step_keys(container, final)
    assert keys.count("commit") == 1
    assert len(keys) == len(set(keys))


async def test_expired_approval_rejects_the_run_and_never_executes(
    make_container: ContainerFactory, cases: dict[str, dict[str, Any]]
) -> None:
    clock = ManualClock()
    container = await make_container(clock=clock)
    run = await start_case(container, cases["acme-023"])
    approval_id = approval_id_of(run)
    manager = principal(container, ACME, "u-fm-01")

    clock.advance(24 * 3600 + 1)  # the tenant's approval TTL is 24 hours
    with pytest.raises(ConflictError, match="expired"):
        await container.approvals.decide(manager, approval_id, decision="approve")
    with pytest.raises(ConflictError, match="expired"):
        await container.approvals.decide(manager, approval_id, decision="approve")

    final = await container.engine.get_run(ACME, run.id)
    assert (final.status, final.outcome) == (RunState.REJECTED, "approval_expired")
    assert (await container.approvals.get(manager, approval_id)).status == "expired"
    assert side_effects(container, ACME) == []


async def test_api_lifespan_automatically_recovers_stale_crashed_runs(
    make_container: ContainerFactory, cases: dict[str, dict[str, Any]]
) -> None:
    """FastAPI lifespan starts the recovery sweep when recovery_sweep_interval_s > 0, so a restarted
    API process resumes crashed stale runs automatically with exactly-once side effects."""
    from opspilot.api.app import create_app

    clock = ManualClock()
    crashed = await make_container(clock=clock, hooks=FaultHooks(crash_at={"after:synthesize"}))
    case = cases["acme-001"]
    with pytest.raises(SimulatedCrash):
        await start_case(crashed, case)
    stuck = await _only_unfinished_run(crashed)
    assert stuck.status not in TERMINAL
    assert side_effects(crashed, ACME) == []

    clock.advance(120)  # past default 60s staleness window
    restarted = await make_container(
        clock=clock,
        mock_state=crashed.mock_state,
        settings_overrides={"recovery_sweep_interval_s": 0.05, "recovery_stale_after_s": 60.0},
    )
    app = create_app(restarted)
    async with app.router.lifespan_context(app):
        for _ in range(40):
            current = await restarted.engine.get_run(ACME, stuck.id)
            if current.status == RunState.COMPLETED:
                break
            await asyncio.sleep(0.02)

    final = await restarted.engine.get_run(ACME, stuck.id)
    assert (final.status, final.outcome) == (RunState.COMPLETED, "action_executed")
    assert len(side_effects(restarted, ACME, final.id)) == 1
