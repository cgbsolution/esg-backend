"""The schedule, run inside the API process when Inngest is not configured.

Once a minute it runs every job whose latest slot has not run (``jobs.run_due``).
Several API processes may each run it: a slot is claimed through the unique
idempotency key of its run, so it runs once whichever process gets there first.
A job that fails is recorded on its run and tried again on a later tick; nothing
here can stop the API.

Opt-in: it runs only with ``ESG_SCHEDULER=on`` (a deployment chooses this, or a cron
calling ``scripts.run_due_jobs``, or Inngest). Never under tests (``ESG_TEST=1``), and
not when Inngest runs the schedule instead. Starting it sends any mail that is due.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from datetime import datetime, timedelta

from . import _utcnow, inngest_on, run_due

log = logging.getLogger("esg.scheduler")
TICK_SECONDS = 60.0
FIRST_TICK_SECONDS = 5.0  # let start-up finish first
RETRY_FAILED_AFTER = timedelta(minutes=15)


def enabled() -> bool:
    if os.environ.get("ESG_TEST") == "1":
        return False
    if os.environ.get("ESG_SCHEDULER", "off").strip().lower() not in ("on", "1", "true", "yes"):
        return False
    return not inngest_on()


async def tick(now: datetime | None = None) -> list:
    """Run what is due now. Returns the runs that ran on this tick; never raises."""
    started = _utcnow()
    try:
        runs = await run_due(now, retry_failed_after=RETRY_FAILED_AFTER)
    except Exception:  # noqa: BLE001 - logged; the next tick tries again
        log.exception("scheduled jobs could not run")
        return []
    ran = [r for r in runs if r.startedAt and r.startedAt >= started]
    for r in ran:
        if r.status == "FAILED":
            log.warning("scheduled job %s failed: %s", r.job, r.error)
        else:
            log.info("scheduled job %s %s %s", r.job, r.status, r.resultJson or "")
    return ran


async def _loop(interval: float) -> None:
    await asyncio.sleep(FIRST_TICK_SECONDS)
    while True:
        await tick()
        await asyncio.sleep(interval)


def start(interval: float = TICK_SECONDS) -> asyncio.Task | None:
    if not enabled():
        log.info("in-process schedule is off")
        return None
    log.info("in-process schedule is on: due jobs run every %.0f seconds", interval)
    return asyncio.create_task(_loop(interval), name="esg-scheduler")


async def stop(task: asyncio.Task | None) -> None:
    if task is None:
        return
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await task
