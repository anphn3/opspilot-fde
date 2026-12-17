"""Fault-injection hooks for crash-recovery tests and chaos drills.

`SimulatedCrash` derives from BaseException so no `except Exception` in the engine can swallow it - it
behaves like the process dying at that exact point (after the last committed checkpoint).
"""

from __future__ import annotations

from dataclasses import dataclass, field


class SimulatedCrash(BaseException):
    def __init__(self, point: str) -> None:
        super().__init__(f"simulated crash at {point}")
        self.point = point


@dataclass
class FaultHooks:
    crash_at: set[str] = field(default_factory=set)
    fired: list[str] = field(default_factory=list)

    def check(self, point: str) -> None:
        if point in self.crash_at:
            self.crash_at.discard(point)  # crash once; the recovered process continues normally
            self.fired.append(point)
            raise SimulatedCrash(point)
