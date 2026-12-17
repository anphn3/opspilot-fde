"""Exactly-once execution of side effects against systems that are *not* idempotent themselves.

Protocol (each DB step is its own short transaction; none is held across the downstream call):

1. Claim: `INSERT ... ON CONFLICT DO NOTHING` on (tenant_id, scope, key). The inserter owns the key
   and holds a lease (`locked_until`).
2. Everyone else reads the record:
   * different request fingerprint for the same key -> `IdempotencyKeyConflictError` (key reuse);
   * `completed` -> the stored response is replayed (no second side effect);
   * `failed` -> the stored business rejection is replayed;
   * in progress with a live lease -> poll until it settles;
   * lease expired (owner crashed) or outcome `ambiguous` -> take over with a compare-and-swap on
     `attempts`, then *reconcile first*: look the write up downstream by its reference and adopt it if
     it already happened. Only a provably absent write is retried.
3. Owner finishes: `completed` (+response), `failed` (+error, for 4xx rejections) or `ambiguous`
   (retries exhausted without proof either way; the next caller reconciles).

Concurrent retries, duplicate webhooks, worker crashes and timeouts-after-commit therefore produce
exactly one downstream side effect.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Literal

from sqlalchemy import select, update

from opspilot.core.clock import Clock, SystemClock
from opspilot.core.db import Database, rowcount
from opspilot.core.errors import (
    AmbiguousOutcomeError,
    IdempotencyInProgressError,
    IdempotencyKeyConflictError,
    ToolError,
    ToolRejectedError,
    TransientToolError,
)
from opspilot.core.jsonutil import new_id
from opspilot.core.models import IdempotencyRecord

Operation = Callable[[], Awaitable[dict[str, Any]]]
Reconcile = Callable[[], Awaitable[dict[str, Any] | None]]
Backoff = Callable[[int], Awaitable[None]]


@dataclass(frozen=True)
class IdempotencyOutcome:
    response: dict[str, Any]
    replayed: bool
    reconciled: bool
    attempts: int


@dataclass(frozen=True)
class _Claim:
    kind: Literal["owner", "completed", "failed", "wait"]
    record_id: str | None = None
    attempts: int = 0
    response: dict[str, Any] | None = None
    error: str | None = None
    takeover: bool = False


async def _no_backoff(_attempt: int) -> None:
    return None


class IdempotencyStore:
    def __init__(
        self,
        db: Database,
        *,
        clock: Clock | None = None,
        lease_seconds: float = 30.0,
        poll_interval: float = 0.05,
        wait_timeout: float = 60.0,
    ) -> None:
        self._db = db
        self._clock = clock or SystemClock()
        self.lease_seconds = lease_seconds
        self.poll_interval = poll_interval
        self.wait_timeout = wait_timeout

    async def execute(
        self,
        *,
        tenant_id: str,
        scope: str,
        key: str,
        request_hash: str,
        operation: Operation,
        reconcile: Reconcile | None = None,
        max_attempts: int = 3,
        backoff: Backoff = _no_backoff,
    ) -> IdempotencyOutcome:
        deadline = time.monotonic() + self.wait_timeout
        while True:
            claim = await self._claim(tenant_id, scope, key, request_hash)
            if claim.kind == "completed":
                return IdempotencyOutcome(
                    claim.response or {}, replayed=True, reconciled=False, attempts=claim.attempts
                )
            if claim.kind == "failed":
                raise ToolRejectedError(
                    claim.error or "previous attempt was rejected", details={"replayed": True}
                )
            if claim.kind == "owner":
                break
            if time.monotonic() > deadline:
                raise IdempotencyInProgressError(f"operation {scope}/{key} is still in progress")
            await asyncio.sleep(self.poll_interval)

        assert claim.record_id is not None
        record_id = claim.record_id
        if claim.takeover and reconcile is not None:
            found = await self._reconcile(record_id, reconcile)
            if found is not None:
                await self._finish(record_id, "completed", response=found)
                return IdempotencyOutcome(found, replayed=False, reconciled=True, attempts=claim.attempts)

        for attempt in range(1, max_attempts + 1):
            try:
                response = await operation()
            except AmbiguousOutcomeError:
                if reconcile is not None:
                    found = await self._reconcile(record_id, reconcile)
                    if found is not None:
                        await self._finish(record_id, "completed", response=found)
                        return IdempotencyOutcome(
                            found, replayed=False, reconciled=True, attempts=claim.attempts + attempt - 1
                        )
                if attempt < max_attempts and reconcile is not None:
                    await backoff(attempt)
                    continue
                await self._finish(record_id, "ambiguous", error="outcome unknown after retries")
                raise
            except TransientToolError as exc:  # provably not applied (e.g. connect error / 429)
                if attempt < max_attempts:
                    await backoff(attempt)
                    continue
                await self._finish(record_id, "ambiguous", error=exc.message)
                raise
            except ToolError as exc:  # business rejection / not found: permanent, replayed to retries
                await self._finish(record_id, "failed", error=exc.message)
                raise
            await self._finish(record_id, "completed", response=response)
            return IdempotencyOutcome(
                response, replayed=False, reconciled=False, attempts=claim.attempts + attempt - 1
            )
        raise AssertionError("unreachable")  # pragma: no cover

    async def _reconcile(self, record_id: str, reconcile: Reconcile) -> dict[str, Any] | None:
        try:
            return await reconcile()
        except ToolError as exc:
            # The system of record cannot even be asked whether the write landed (it is down). Release the
            # record as ambiguous - the next attempt reconciles first - instead of holding the lease until it
            # expires and stalling every recovery attempt behind it.
            await self._finish(record_id, "ambiguous", error=f"reconciliation lookup failed: {exc.message}")
            raise

    async def status(self, tenant_id: str, scope: str, key: str) -> str | None:
        """State of the record for this key (in_progress / completed / failed / ambiguous), None if unused."""
        async with self._db.read_session() as session:
            found: str | None = (
                await session.execute(
                    select(IdempotencyRecord.status).where(
                        IdempotencyRecord.tenant_id == tenant_id,
                        IdempotencyRecord.scope == scope,
                        IdempotencyRecord.key == key,
                    )
                )
            ).scalar_one_or_none()
        return found

    async def _claim(self, tenant_id: str, scope: str, key: str, request_hash: str) -> _Claim:
        now = self._clock.now()
        lease_until = now + timedelta(seconds=self.lease_seconds)
        async with self._db.session() as session:
            inserted = await session.execute(
                self._db.insert_ignore(
                    IdempotencyRecord,
                    {
                        "id": new_id(),
                        "tenant_id": tenant_id,
                        "scope": scope,
                        "key": key,
                        "request_hash": request_hash,
                        "status": "in_progress",
                        "attempts": 1,
                        "locked_until": lease_until,
                        "created_at": now,
                        "updated_at": now,
                    },
                    ["tenant_id", "scope", "key"],
                )
            )
            record = (
                await session.execute(
                    select(IdempotencyRecord).where(
                        IdempotencyRecord.tenant_id == tenant_id,
                        IdempotencyRecord.scope == scope,
                        IdempotencyRecord.key == key,
                    )
                )
            ).scalar_one()
            if rowcount(inserted) == 1:
                return _Claim("owner", record_id=record.id, attempts=1)
            if record.request_hash != request_hash:
                raise IdempotencyKeyConflictError(
                    f"idempotency key {key!r} was already used for a different {scope} request",
                    details={"scope": scope},
                )
            if record.status == "completed":
                return _Claim(
                    "completed", record_id=record.id, attempts=record.attempts, response=record.response
                )
            if record.status == "failed":
                return _Claim("failed", record_id=record.id, attempts=record.attempts, error=record.error)
            lease_expired = record.locked_until is None or record.locked_until <= now
            if record.status == "ambiguous" or lease_expired:
                taken = await session.execute(
                    update(IdempotencyRecord)
                    .where(IdempotencyRecord.id == record.id, IdempotencyRecord.attempts == record.attempts)
                    .values(
                        status="in_progress",
                        attempts=record.attempts + 1,
                        locked_until=lease_until,
                        updated_at=now,
                    )
                )
                if rowcount(taken) == 1:
                    return _Claim("owner", record_id=record.id, attempts=record.attempts + 1, takeover=True)
            return _Claim("wait", record_id=record.id, attempts=record.attempts)

    async def _finish(
        self,
        record_id: str,
        status: Literal["completed", "failed", "ambiguous"],
        *,
        response: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> None:
        now = self._clock.now()
        async with self._db.session() as session:
            await session.execute(
                update(IdempotencyRecord)
                .where(IdempotencyRecord.id == record_id)
                .values(
                    status=status,
                    response=response,
                    error=error,
                    locked_until=None if status != "ambiguous" else now,
                    updated_at=now,
                )
            )
