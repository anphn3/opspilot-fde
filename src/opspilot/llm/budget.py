"""A hard ceiling on what a live provider can be made to spend (LLM_BUDGET_USD).

`MeteredLLMClient` wraps a provider client directly, beneath the PII redactor and the router, so every billable
request passes it: plans, syntheses, schema repairs, fallbacks and judge verdicts alike.

* Before a request leaves, its worst case (a deliberately high prompt estimate at the dearest input rate, plus the
  whole output budget) is reserved. If the ceiling cannot cover it, the request is not sent.
* Afterwards the reservation is replaced by the billed amount. An HTTP error costs nothing. When the outcome is
  unknown (a dropped connection, a timeout, a killed process) the provider may have billed it, so the reservation
  stands.
* The ledger is an append-only JSONL file: the ceiling holds across restarts and across processes sharing the file
  (checking the balance and reserving against it happen under one file lock). It records token counts and prices,
  never prompts, answers or credentials.

Retries live here rather than in the SDK (which would hide billable attempts): each one takes its own reservation.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import sys
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from opspilot.core.errors import LLMBudgetExceededError, LLMProviderError
from opspilot.core.jsonutil import new_id
from opspilot.llm.base import LLMClient, LLMRequest, LLMResponse, ModelDeclinedError
from opspilot.llm.catalog import ModelCatalog

# Real prompts run at three to four characters per token; two leaves room for JSON, ids and dense tokenizers.
CHARS_PER_TOKEN = 2
MAX_ATTEMPTS = 4
MAX_BACKOFF_S = 30.0


class SpendEntry(BaseModel):
    """One ledger line. A call is `reserved` when it may be sent and `settled` once its price is known."""

    id: str
    event: Literal["reserved", "settled"]
    at: datetime
    provider: str
    tier: str
    model: str
    task: str
    run_id: str = ""
    usd: float
    # settled only
    outcome: Literal["", "ok", "declined", "not_billed"] = ""
    usd_without_cache: float = 0.0
    service_tier: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0


class SpendLedger:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._offset = 0
        self._open: dict[str, SpendEntry] = {}
        self._settled: dict[str, float] = {}

    def settled_usd(self, provider: str) -> float:
        """What the provider has billed, by its published prices."""
        self._sync()
        return self._settled.get(provider, 0.0)

    def unresolved(self, provider: str) -> list[SpendEntry]:
        """Reservations whose outcome is unknown: in flight, or lost with their connection or process."""
        self._sync()
        return [entry for entry in self._open.values() if entry.provider == provider]

    def committed_usd(self, provider: str) -> float:
        """What counts against the ceiling: everything billed plus everything that might have been."""
        return self.settled_usd(provider) + sum(entry.usd for entry in self.unresolved(provider))

    def reserve(self, entry: SpendEntry, *, ceiling_usd: float) -> float | None:
        """Record the reservation if it fits under the ceiling. Returns None, or the amount left when it does not."""
        with self._locked():
            remaining = ceiling_usd - self.committed_usd(entry.provider)
            if entry.usd > remaining:
                return remaining
            self._append(entry)
            return None

    def settle(self, entry: SpendEntry) -> None:
        with self._locked():
            self._append(entry)

    def _append(self, entry: SpendEntry) -> None:
        line = json.dumps(entry.model_dump(mode="json", exclude_defaults=True), sort_keys=True) + "\n"
        with self.path.open("ab") as handle:
            handle.write(line.encode())
            handle.flush()
            os.fsync(handle.fileno())  # a reservation must outlive the process that made it

    @contextmanager
    def _locked(self) -> Iterator[None]:
        """One writer at a time, across processes. The operating system frees the lock if its holder dies."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.with_suffix(".lock").open("ab") as handle:
            if sys.platform == "win32":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                if sys.platform == "win32":
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(handle, fcntl.LOCK_UN)

    def _sync(self) -> None:
        """Apply the lines written since the last look, by this process or another one."""
        if not self.path.is_file():
            return
        with self.path.open("rb") as handle:
            handle.seek(self._offset)
            data = handle.read()
        complete = data[: data.rfind(b"\n") + 1]  # another process may be halfway through a line
        self._offset += len(complete)
        for line in complete.splitlines():
            entry = SpendEntry.model_validate_json(line)
            if entry.event == "reserved":
                self._open[entry.id] = entry
            else:
                self._open.pop(entry.id, None)
                self._settled[entry.provider] = self._settled.get(entry.provider, 0.0) + entry.usd


class MeteredLLMClient:
    def __init__(
        self,
        inner: LLMClient,
        catalog: ModelCatalog,
        ledger: SpendLedger,
        *,
        ceiling_usd: float,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.inner = inner
        self.provider = inner.provider
        self.ledger = ledger
        self.ceiling_usd = ceiling_usd
        self.settled: list[SpendEntry] = []  # calls billed through this client, for reports
        self.refused = 0  # requests not sent because the ceiling could not cover them
        self.refused_runs: set[str] = set()
        self._catalog = catalog
        self._sleep = sleep

    @property
    def remaining_usd(self) -> float:
        return self.ceiling_usd - self.ledger.committed_usd(self.provider)

    async def complete(self, request: LLMRequest) -> LLMResponse:
        attempt = 1
        while True:
            reservation = self._reserve(request)
            try:
                response = await self.inner.complete(request)
            except ModelDeclinedError as exc:
                self._settle(reservation, exc.response, "declined")
                raise
            except LLMProviderError as exc:
                if exc.details.get("status") is not None:  # the provider answered with an error: not billed
                    self._settle(reservation, None, "not_billed")
                if not exc.retryable or attempt == MAX_ATTEMPTS:
                    raise
                await self._sleep(_backoff_s(attempt, exc.details.get("retry_after_s")))
                attempt += 1
                continue
            self._settle(reservation, response, "ok")
            return response

    def worst_case_usd(self, request: LLMRequest) -> float:
        entry = self._catalog.model_for(self.provider, request.tier)
        return self._catalog.worst_case_usd(
            self.provider,
            request.tier,
            input_tokens=math.ceil(len(request.payload_text()) / CHARS_PER_TOKEN),
            output_tokens=min(request.max_output_tokens, entry.max_tokens),
        )

    def _reserve(self, request: LLMRequest) -> SpendEntry:
        worst_case = self.worst_case_usd(request)
        reservation = SpendEntry(
            id=new_id(),
            event="reserved",
            at=datetime.now(UTC),
            provider=self.provider,
            tier=request.tier,
            model=self._catalog.model_for(self.provider, request.tier).model,
            task=request.task,
            run_id=str(request.metadata.get("run_id", "")),
            usd=round(worst_case, 8),
        )
        remaining = self.ledger.reserve(reservation, ceiling_usd=self.ceiling_usd)
        if remaining is not None:
            self.refused += 1
            self.refused_runs.add(reservation.run_id)
            raise LLMBudgetExceededError(
                f"the next {request.task} call could cost ${worst_case:.4f} and ${max(remaining, 0):.4f} is left "
                f"of the ${self.ceiling_usd:.2f} ceiling for {self.provider}",
                details={"worst_case_usd": worst_case, "remaining_usd": remaining},
            )
        return reservation

    def _settle(
        self,
        reservation: SpendEntry,
        response: LLMResponse | None,
        outcome: Literal["ok", "declined", "not_billed"],
    ) -> None:
        update: dict[str, object] = {
            "event": "settled",
            "at": datetime.now(UTC),
            "usd": 0.0,
            "outcome": outcome,
        }
        if response is not None:
            usage = response.usage
            priced = response.model if response.model in self._catalog.pricing else reservation.model
            saved = self._catalog.cost_without_cache_usd(priced, usage) - self._catalog.cost_usd(
                priced, usage
            )
            update |= {
                "model": response.model,
                "usd": response.cost_usd,
                "usd_without_cache": response.cost_usd + saved,
                "service_tier": response.service_tier,
                "input_tokens": usage.input_tokens,
                "output_tokens": usage.billable_output_tokens,
                "cache_read_tokens": usage.cache_read_tokens,
                "cache_creation_tokens": usage.cache_creation_tokens,
            }
        entry = reservation.model_copy(update=update)
        self.ledger.settle(entry)
        self.settled.append(entry)


def _backoff_s(attempt: int, retry_after_s: object) -> float:
    if isinstance(retry_after_s, int | float):
        return min(float(retry_after_s), 2 * MAX_BACKOFF_S)
    return min(2.0**attempt, MAX_BACKOFF_S)
