"""Tamper evidence for run checkpoints and issued audit packets.

Every step is sealed when it is written: an HMAC over its content and the seal before it, with a key the database
does not hold. Editing, reordering, inserting or removing a stored step - by hand, in a migration, by anyone who can
write to the database but does not hold the key - breaks the seals from there on. The run keeps the last seal, so a
history that was cut short is noticed as well. The record that an audit packet was issued carries a seal of its own:
a row written into the audit trail does not make a forged packet a genuine one.
"""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Sequence
from typing import Literal

from pydantic import BaseModel

from opspilot.core.jsonutil import canonical_json
from opspilot.core.models import AgentStep

# Stored seals were computed over exactly these fields: to seal another one, add a version, do not extend this list.
_VERSION = "1"
_FIELDS = (
    "run_id", "tenant_id", "seq", "step_key", "state", "step_type", "status", "prompt_version", "model_tier", "model",
    "provider", "input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens", "llm_calls",
    "fallback_used", "schema_repairs", "citations", "tool_io", "policy_decision", "redactions_applied", "approver_id",
    "route_reason", "output", "error", "started_at", "finished_at",
)  # fmt: skip
_FLOATS = ("latency_ms", "cost_usd")  # an int assigned to a float column comes back as a float


class ChainCheck(BaseModel):
    status: Literal["intact", "broken", "unsealed"]  # unsealed: written before steps were sealed
    steps: int
    broken_at: str | None = None  # the first step whose seal does not hold


def _same(stored: object, expected: str) -> bool:
    """Bytes, because `compare_digest` raises on text that is not ASCII, and `stored` may be anything."""
    return hmac.compare_digest(str(stored).encode(), expected.encode())


class StepSeal:
    def __init__(self, key: bytes) -> None:
        self._key = key

    def next(self, previous: str | None, step: AgentStep) -> str:
        content = {name: getattr(step, name) for name in _FIELDS}
        content |= {name: float(getattr(step, name)) for name in _FLOATS}
        message = f"{_VERSION}\n{previous or ''}\n{canonical_json(content)}"
        return hmac.new(self._key, message.encode(), hashlib.sha256).hexdigest()

    def of_export(self, run_id: str, checksum: str) -> str:
        """The seal of the record that this system issued a packet of `run_id` with this checksum."""
        message = f"audit-packet\n{run_id}\n{checksum}"
        return hmac.new(self._key, message.encode(), hashlib.sha256).hexdigest()

    def is_export(self, seal: object, run_id: str, checksum: str) -> bool:
        return _same(seal, self.of_export(run_id, checksum))

    def check(self, steps: Sequence[AgentStep], head: str | None) -> ChainCheck:
        """Recompute the chain over a run's steps, in order, up to the seal the run holds."""
        if head is None and all(step.seal is None for step in steps):
            return ChainCheck(status="unsealed", steps=len(steps))
        previous: str | None = None
        for step in steps:
            expected = self.next(previous, step)
            if not _same(step.seal, expected):
                return ChainCheck(status="broken", steps=len(steps), broken_at=step.step_key)
            previous = step.seal
        if previous != head:
            return ChainCheck(status="broken", steps=len(steps), broken_at="end of the history")
        return ChainCheck(status="intact", steps=len(steps))
