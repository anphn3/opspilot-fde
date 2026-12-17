"""Entity leases: verify-then-act made atomic across runs and workers.

Idempotency keys make one run's side effect happen exactly once. They cannot stop two *different* runs from
acting on the same record: a customer who reports one duplicate charge twice produces two refund runs that both
read the invoice before either refund lands, and the ERP accepts both because the legitimate payment is still
"refundable". So before a side effect the engine takes a lease on every system-of-record entry the tool's policy
rules read, re-reads those entries under the lease, and executes only if nothing changed. The second run then
sees the first run's effect and is refused as stale instead of paying twice.

A lease is a row with an expiry, unique per (tenant, entity). If its holder crashes, the lease lapses; it is
re-entrant, so a resumed run re-acquires its own lease. Leases are taken in a global (sorted) order, so two
runs that need the same set cannot deadlock.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any

from sqlalchemy import delete, or_, update

from opspilot.core.clock import Clock
from opspilot.core.db import Database, rowcount
from opspilot.core.errors import EntityBusyError
from opspilot.core.jsonutil import canonical_json, new_id, sha256_hex
from opspilot.core.models import EntityLease

_MAX_KEY = 300


def lease_key(tool: str, args: dict[str, Any]) -> str:
    """The entity a read-only tool call identifies, e.g. `get_invoice:{"invoice_id":"INV-1001"}`."""
    key = f"{tool}:{canonical_json(args)}"
    return key if len(key) <= _MAX_KEY else f"{tool}:sha256:{sha256_hex(key)}"


class EntityLeases:
    def __init__(
        self, db: Database, clock: Clock, *, ttl_s: float = 120.0, wait_s: float = 10.0, poll_s: float = 0.02
    ) -> None:
        # The TTL must outlast the slowest side effect (timeouts plus reconciliation), or a second holder
        # could take over while the first is still acting.
        self._db = db
        self._clock = clock
        self._ttl = timedelta(seconds=ttl_s)
        self._wait_s = wait_s
        self._poll_s = poll_s

    async def try_acquire(self, tenant_id: str, key: str, holder: str) -> bool:
        now = self._clock.now()
        async with self._db.session() as session:
            inserted = await session.execute(
                self._db.insert_ignore(
                    EntityLease,
                    {
                        "id": new_id(),
                        "tenant_id": tenant_id,
                        "lease_key": key,
                        "holder": holder,
                        "expires_at": now + self._ttl,
                        "created_at": now,
                    },
                    ["tenant_id", "lease_key"],
                )
            )
            if rowcount(inserted) == 1:
                return True
            # Re-entry by the holder, or takeover of a lease whose holder crashed and let it lapse.
            taken = await session.execute(
                update(EntityLease)
                .where(
                    EntityLease.tenant_id == tenant_id,
                    EntityLease.lease_key == key,
                    or_(EntityLease.holder == holder, EntityLease.expires_at <= now),
                )
                .values(holder=holder, expires_at=now + self._ttl)
            )
            return rowcount(taken) == 1

    async def release(self, tenant_id: str, key: str, holder: str) -> None:
        async with self._db.session() as session:
            await session.execute(
                delete(EntityLease).where(
                    EntityLease.tenant_id == tenant_id,
                    EntityLease.lease_key == key,
                    EntityLease.holder == holder,
                )
            )

    async def _acquire(self, tenant_id: str, key: str, holder: str) -> None:
        deadline = time.monotonic() + self._wait_s
        while not await self.try_acquire(tenant_id, key, holder):
            if time.monotonic() >= deadline:
                raise EntityBusyError(f"another run is acting on {key}; this run resumes once it finishes")
            await asyncio.sleep(self._poll_s)

    @asynccontextmanager
    async def hold(self, tenant_id: str, keys: Iterable[str], holder: str) -> AsyncIterator[None]:
        held: list[str] = []
        try:
            for key in sorted(set(keys)):
                await self._acquire(tenant_id, key, holder)
                held.append(key)
            yield
        finally:
            for key in reversed(held):
                await self.release(tenant_id, key, holder)
