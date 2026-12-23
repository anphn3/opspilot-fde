"""Background stale-run recovery loop and standalone CLI worker.

Runs `AgentEngine.recover_stale()` on startup and periodically so runs interrupted by a worker crash or
parked during a transient downstream/model outage resume automatically without manual intervention.

Embedded mode: started automatically inside FastAPI's `lifespan` when `RECOVERY_SWEEP_INTERVAL_S > 0`.
Standalone mode: `python -m opspilot.worker [--once] [--interval 30] [--stale-after 60]`.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from collections.abc import Sequence

from opspilot.agent.engine import AgentEngine
from opspilot.services import build_container

logger = logging.getLogger(__name__)


async def run_recovery_loop(
    engine: AgentEngine,
    *,
    interval_s: float,
    older_than_s: float,
    stop_event: asyncio.Event | None = None,
) -> None:
    """Sweep stale runs immediately on startup, then every `interval_s` seconds until stopped."""
    stop = stop_event or asyncio.Event()
    while True:
        try:
            resumed = await engine.recover_stale(older_than_s=older_than_s)
            if resumed:
                logger.info("recovery sweep resumed %d stale run(s)", len(resumed))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("recovery sweep failed; will retry on next interval")
        if stop.is_set() or interval_s <= 0:
            return
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval_s)
            return
        except TimeoutError:
            continue


async def _run_cli(*, once: bool, interval_s: float | None, older_than_s: float | None) -> int:
    container = build_container()
    await container.startup()
    await container.verify_embedding_space()
    stale_after = container.settings.recovery_stale_after_s if older_than_s is None else older_than_s
    interval = container.settings.recovery_sweep_interval_s if interval_s is None else interval_s
    try:
        if once:
            resumed = await container.engine.recover_stale(older_than_s=stale_after)
            print(f"[worker] resumed {len(resumed)} stale run(s)")
            return 0
        await run_recovery_loop(container.engine, interval_s=max(interval, 1.0), older_than_s=stale_after)
        return 0
    finally:
        await container.aclose()


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="OpsPilot stale-run recovery worker")
    parser.add_argument("--once", action="store_true", help="run one recovery sweep and exit")
    parser.add_argument("--interval", type=float, default=None, help="sweep interval in seconds")
    parser.add_argument("--stale-after", type=float, default=None, help="minimum run age in seconds")
    args = parser.parse_args(argv)
    try:
        return asyncio.run(_run_cli(once=args.once, interval_s=args.interval, older_than_s=args.stale_after))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
