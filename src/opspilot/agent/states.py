"""Run states and the only legal transitions between them."""

from __future__ import annotations

from enum import StrEnum

from opspilot.core.errors import ConflictError


class RunState(StrEnum):
    PENDING = "PENDING"
    PLANNING = "PLANNING"
    RETRIEVING = "RETRIEVING"
    TOOL_EXECUTION = "TOOL_EXECUTION"
    POLICY_CHECK = "POLICY_CHECK"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    RESUMING = "RESUMING"
    COMPLETED = "COMPLETED"
    REJECTED = "REJECTED"
    FAILED = "FAILED"


TERMINAL: frozenset[RunState] = frozenset({RunState.COMPLETED, RunState.REJECTED, RunState.FAILED})

TRANSITIONS: dict[RunState, frozenset[RunState]] = {
    RunState.PENDING: frozenset({RunState.PLANNING, RunState.REJECTED, RunState.FAILED}),
    RunState.PLANNING: frozenset({RunState.RETRIEVING, RunState.FAILED}),
    RunState.RETRIEVING: frozenset({RunState.TOOL_EXECUTION, RunState.FAILED}),
    # TOOL_EXECUTION covers read-only evidence calls and the synthesis of a proposal.
    RunState.TOOL_EXECUTION: frozenset(
        {
            RunState.TOOL_EXECUTION,
            RunState.POLICY_CHECK,
            RunState.COMPLETED,
            RunState.REJECTED,
            RunState.FAILED,
        }
    ),
    # POLICY_CHECK decides, and for AUTO_APPROVE also commits the side effect.
    RunState.POLICY_CHECK: frozenset(
        {
            RunState.POLICY_CHECK,
            RunState.AWAITING_APPROVAL,
            RunState.COMPLETED,
            RunState.REJECTED,
            RunState.FAILED,
        }
    ),
    RunState.AWAITING_APPROVAL: frozenset({RunState.RESUMING, RunState.REJECTED, RunState.FAILED}),
    # RESUMING -> REJECTED: the system of record changed after approval, so the action is not executed.
    RunState.RESUMING: frozenset({RunState.RESUMING, RunState.COMPLETED, RunState.REJECTED, RunState.FAILED}),
    RunState.COMPLETED: frozenset(),
    RunState.REJECTED: frozenset(),
    RunState.FAILED: frozenset(),
}


def ensure_transition(current: RunState, target: RunState) -> None:
    if target not in TRANSITIONS[current]:
        raise ConflictError(f"illegal run transition {current} -> {target}")
