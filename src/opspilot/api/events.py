"""A run as server-sent events.

The checkpoints in the database are the event log. A step is sent only once the transaction that wrote it has
committed, its sequence number is the event id, and a client that reconnects with `Last-Event-ID` gets exactly the
steps it missed, from any worker. Waiting is woken by the engine when the run advances in this process, and by a
version check every so often when another worker holds it.

Events
* `step` (id = sequence number): one checkpoint, shaped like a step of the trace endpoint;
* `run`: the run itself, after every change and once at the start;
* `end`: the run is finished and nothing more will come.

A stream ends without `end` after `MAX_STREAM_S`, so that no connection outlives its authorization for long; clients
reconnect. While a run waits for an approver the stream stays open and shows the decision when it is made.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

from opspilot.agent.states import TERMINAL, RunState
from opspilot.api.views import run_view, step_views
from opspilot.core.auth import Principal
from opspilot.services import Container

CHECK_EVERY_S = 0.5
CHECK_EVERY_PAUSED_S = 2.0
HEARTBEAT_S = 15.0  # below the idle timeout of common proxies; also how a vanished client is noticed
MAX_STREAM_S = 300.0


async def run_events(
    container: Container, principal: Principal, run_id: str, *, after: int = 0
) -> AsyncIterator[str]:
    engine, now = container.engine, asyncio.get_running_loop().time
    closes_at, last_sent = now() + MAX_STREAM_S, now()
    version: int | None = None
    paused = False
    with engine.s.signal.watch(run_id) as moved:
        while now() < closes_at:
            moved.clear()  # before reading: a checkpoint committed from here on wakes the wait below
            current = await engine.run_version(principal.tenant_id, run_id)
            if current != version:
                run = await engine.get_run(principal.tenant_id, run_id)
                steps = await engine.list_steps(principal.tenant_id, run_id, after=after)
                for step in await step_views(container, principal, run_id, steps):
                    yield _event("step", step.model_dump_json(), step.seq)
                    after = step.seq
                yield _event("run", (await run_view(container, principal, run)).model_dump_json())
                version, last_sent = run.version, now()
                paused = run.status == RunState.AWAITING_APPROVAL
                if RunState(run.status) in TERMINAL:
                    yield _event("end", "{}")
                    return
            elif now() - last_sent >= HEARTBEAT_S:
                yield ": still here\n\n"
                last_sent = now()
            try:
                await asyncio.wait_for(moved.wait(), CHECK_EVERY_PAUSED_S if paused else CHECK_EVERY_S)
            except TimeoutError:
                continue


def _event(name: str, data: str, event_id: int | None = None) -> str:
    """`data` is JSON on one line, so it needs no splitting."""
    return (f"id: {event_id}\n" if event_id is not None else "") + f"event: {name}\ndata: {data}\n\n"
