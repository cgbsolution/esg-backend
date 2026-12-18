"""Background jobs and schedules.

A job is an async function ``fn(db, now, payload) -> dict``. It is given the
time instead of reading the clock, so a test can move time. Each run is one
transaction and leaves an ``EsgJobRun`` row.

Where the jobs run:

* ``INNGEST_EVENT_KEY`` / ``INNGEST_SIGNING_KEY`` (or ``INNGEST_DEV=1``) set:
  Inngest calls them at ``/api/inngest``, with its own retries and schedule.
* Not set: ``emit`` runs the job at once in this process, the API runs the
  schedule itself once a minute (``jobs.scheduler``; ``ESG_SCHEDULER=off`` stops
  it), and ``python -m scripts.run_due_jobs`` runs whatever schedule is due.

A slot runs once however many processes ask: the run's idempotency key is unique
in the database, and only the call whose insert wins the key runs the job.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import db as core_db
from app.models._base import gen_id

from ..formatting import IST
from ..models_platform import EsgJobRun

log = logging.getLogger("esg.jobs")
Handler = Callable[[AsyncSession, datetime, dict], Awaitable[dict | None]]


@dataclass(frozen=True)
class Job:
    name: str  # also the Inngest event name
    fn: Handler
    cron: str | None  # "minute hour day month weekday", India time
    retries: int


JOBS: dict[str, Job] = {}


class Permanent(Exception):
    """Trying again cannot help: bad file, wrong credentials, switched-off source."""


def job(name: str, *, cron: str | None = None, retries: int = 3):
    def deco(fn: Handler) -> Handler:
        JOBS[name] = Job(name, fn, cron, retries)
        return fn
    return deco


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def backoff(attempt: int) -> float:
    """Seconds before try number ``attempt + 1``: 2, 8, 32."""
    return 2.0 * 4 ** (attempt - 1)


STALE_RUN = timedelta(hours=2)  # a run still RUNNING after this belongs to a process that stopped


async def _claim(s: AsyncSession, name: str, payload: dict, now: datetime, key: str,
                 retry_failed_after: timedelta | None) -> str | None:
    """Take the key for this call, in one statement each so two processes cannot both win.
    A new key is inserted; a failed run is taken over (after ``retry_failed_after``), and so
    is a run left RUNNING by a stopped process. Returns the run id, or None if another has it."""
    t = _utcnow()
    fresh = {"job": name, "partition": payload.get("partition"), "payloadJson": payload, "status": "RUNNING", "dueAt": now,
             "attempt": 1, "startedAt": t, "finishedAt": None, "error": None}
    rid = (await s.execute(pg_insert(EsgJobRun).values(id=gen_id(), idempotencyKey=key, **fresh)
                           .on_conflict_do_nothing(index_elements=["idempotencyKey"]).returning(EsgJobRun.id))).scalar_one_or_none()
    if rid is None:
        failed = EsgJobRun.status == "FAILED"
        if retry_failed_after:
            failed = and_(failed, EsgJobRun.finishedAt < t - retry_failed_after)
        rid = (await s.execute(update(EsgJobRun).where(EsgJobRun.idempotencyKey == key, or_(
            failed, and_(EsgJobRun.status == "RUNNING", EsgJobRun.startedAt < t - STALE_RUN)))
            .values(**fresh, resultJson=None).returning(EsgJobRun.id).execution_options(synchronize_session=False))).scalar_one_or_none()
    await s.commit()
    return rid


async def run(name: str, payload: dict | None = None, *, now: datetime | None = None, key: str | None = None,
              sleep: Callable[[float], Awaitable[None]] = asyncio.sleep, retry_failed_after: timedelta | None = None) -> EsgJobRun:
    """Run a job to the end, retrying with backoff. ``key`` makes it run once only:
    a second call with the same key returns the first run (a failed one runs again,
    once ``retry_failed_after`` has passed since it failed)."""
    spec, payload, now = JOBS[name], payload or {}, now or _utcnow()
    async with core_db.new_session() as s:
        if key:
            rid = await _claim(s, name, payload, now, key, retry_failed_after)
            row = (await s.execute(select(EsgJobRun).where(EsgJobRun.idempotencyKey == key)
                                   .execution_options(populate_existing=True))).scalar_one()
            if rid is None:
                return row
        else:
            row = EsgJobRun(job=name, partition=payload.get("partition"), payloadJson=payload, status="RUNNING", dueAt=now,
                            startedAt=_utcnow())
            s.add(row)
            await s.commit()
        for attempt in range(1, spec.retries + 1):
            row.attempt = attempt
            try:
                async with core_db.new_session() as work:
                    row.resultJson = await spec.fn(work, now, payload) or {}
                    await work.commit()
                row.status, row.error = "DONE", None
                break
            except Exception as e:  # noqa: BLE001 - recorded on the run and retried
                row.status, row.error = "FAILED", f"{type(e).__name__}: {e}"[:1000]
                log.warning("job %s attempt %d failed: %s", name, attempt, type(e).__name__)
                if isinstance(e, Permanent) or attempt == spec.retries:
                    break
                await sleep(backoff(attempt))
        row.finishedAt = _utcnow()
        await s.commit()
        return row


# ── schedule ────────────────────────────────────────────────────────────────
def _field(expr: str, v: int, lo: int) -> bool:
    for part in expr.split(","):
        rng, _, step = part.partition("/")
        n = int(step or 1)
        if rng == "*":
            if (v - lo) % n == 0:
                return True
            continue
        a, _, b = rng.partition("-")
        if int(a) <= v <= int(b or a) and (v - int(a)) % n == 0:
            return True
    return False


def cron_matches(cron: str, t: datetime) -> bool:
    mi, h, dom, mon, dow = cron.split()
    t = t.astimezone(IST)
    return (_field(mi, t.minute, 0) and _field(h, t.hour, 0) and _field(dom, t.day, 1) and _field(mon, t.month, 1)
            and _field(dow, (t.weekday() + 1) % 7, 0))


def last_due(cron: str, now: datetime, look_back: timedelta = timedelta(days=8)) -> datetime | None:
    """The latest minute at or before ``now`` when this schedule was due."""
    t = now.replace(second=0, microsecond=0)
    stop = t - look_back
    while t >= stop:
        if cron_matches(cron, t):
            return t
        t -= timedelta(minutes=1)
    return None


def next_due(cron: str, now: datetime, look_ahead: timedelta = timedelta(days=8)) -> datetime | None:
    """The first minute after ``now`` when this schedule is due."""
    t = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
    stop = t + look_ahead
    while t <= stop:
        if cron_matches(cron, t):
            return t
        t += timedelta(minutes=1)
    return None


def slot_key(name: str, due: datetime) -> str:
    return f"{name}@{due.isoformat()}"


async def run_due(now: datetime | None = None, *, retry_failed_after: timedelta | None = None) -> list[EsgJobRun]:
    """Run every scheduled job whose latest slot has not run yet. Safe to call as often as you
    like, from as many processes as you like: each slot runs once. One job failing to start
    does not stop the others."""
    now, out = now or _utcnow(), []
    for spec in JOBS.values():
        due = last_due(spec.cron, now) if spec.cron else None
        if not due:
            continue
        try:
            out.append(await run(spec.name, now=now, key=slot_key(spec.name, due), retry_failed_after=retry_failed_after))
        except Exception:  # noqa: BLE001 - the database or the job's set-up failed; the next call tries again
            log.exception("scheduled job %s could not start", spec.name)
    return out


# ── Inngest ─────────────────────────────────────────────────────────────────
def inngest_on() -> bool:
    return any(os.environ.get(k) for k in ("INNGEST_EVENT_KEY", "INNGEST_SIGNING_KEY", "INNGEST_DEV"))


_client = None


def _inngest():
    global _client
    if _client is None:
        import inngest

        _client = inngest.Inngest(app_id="esg-portal", is_production=not os.environ.get("INNGEST_DEV"), logger=log)
    return _client


async def emit(name: str, payload: dict, *, key: str | None = None) -> EsgJobRun | None:
    """Ask for a job. Call it after the data it needs is committed. Returns the
    finished run when it ran here, None when Inngest took it."""
    if inngest_on():
        import inngest

        await _inngest().send(inngest.Event(name=name, data={"payload": payload, "key": key}))
        return None
    return await run(name, payload, key=key)


def mount(app) -> None:
    """Serve the jobs to Inngest when it is configured."""
    if not inngest_on():
        return
    import inngest
    import inngest.fast_api

    client, fns = _inngest(), []
    for spec in JOBS.values():
        def make(spec=spec):
            trigger = [inngest.TriggerEvent(event=spec.name)]
            if spec.cron:
                trigger.append(inngest.TriggerCron(cron=f"TZ=Asia/Kolkata {spec.cron}"))

            @client.create_function(fn_id=spec.name.replace(".", "-"), trigger=trigger, retries=spec.retries)
            async def handler(ctx: inngest.Context) -> dict:
                data = dict(ctx.event.data or {})
                async with core_db.new_session() as s:
                    try:
                        out = await spec.fn(s, _utcnow(), dict(data.get("payload") or {})) or {}
                    except Permanent as e:
                        raise inngest.NonRetriableError(str(e)) from e
                    s.add(EsgJobRun(job=spec.name, partition=(data.get("payload") or {}).get("partition"), payloadJson=data.get("payload"),
                                    status="DONE", attempt=ctx.attempt + 1, resultJson=out, dueAt=_utcnow(), finishedAt=_utcnow()))
                    await s.commit()
                return out
            return handler
        fns.append(make())
    inngest.fast_api.serve(app, client, fns, serve_path="/api/inngest")


def load_all() -> None:
    """Import every module that registers a job."""
    from . import registry  # noqa: F401
