"""The seed's own actions, dated on its as-of day.

Some steps act through the portal itself (calculation runs, the restatement, the SafeOps360
sync, factor approvals), which stamps them with the time the seed ran. Seeded as of an earlier
day (``ESG_SEED_AS_OF``), those stamps would sit after the as-of date, so a screen would show
a run "today" in a month that is still being entered. This last step moves every time of the
company's rows written after the as-of day back onto it, with the times kept inside JSON (the
messages of an assessor's query, for one), and then chains the audit log again
so every hash still verifies.

Times that are meant to lie ahead (due dates, link expiry, schedules, validity ends) are left
alone. The run is placed, in order, in the hour after the day's last dated event. Safe to run
again: once moved, nothing is after the as-of day.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from datetime import datetime, timedelta
from urllib.parse import urlparse

from sqlalchemy import JSON, DateTime, Text, case, cast, func, literal, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

import app.esg.models_all  # noqa: F401  (every table registered)
from app.core.config import get_settings
from app.core.db import Base
from app.esg.models import EsgAuditLog, EsgRestatement
from seed import clock
from seed.tenants import Tenant

# Times that are about the future, not about something done.
AHEAD = {"dueAt", "expiresAt", "otpExpiresAt", "scheduledFor", "validTo", "lastScheduledAt"}
WINDOW = timedelta(hours=1)
STAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)")


def _columns():
    """Every action time of a company's own rows. Shared tables (migrations, the catalogue) are not sample data."""
    for t in Base.metadata.sorted_tables:
        if "partition" not in t.c:
            continue
        for c in t.columns:
            if isinstance(c.type, DateTime) and c.name not in AHEAD:
                yield t, c


async def seed(db: AsyncSession, t: Tenant) -> str:
    cutoff = clock.at(clock.as_of(), 23, 59)
    if datetime.now(cutoff.tzinfo) <= cutoff:
        return "seeded as of today: nothing to move"
    part = t.partition
    cols = list(_columns())
    first = last = None
    latest = clock.at(clock.as_of(), 9, 0)
    # Plain table queries: they see past the company scope the step runs in, so each names the company.
    for tbl, c in cols:
        mine = tbl.c.partition == part
        lo, hi = (await db.execute(select(func.min(c), func.max(c)).where(mine, c > cutoff))).one()
        if lo is not None:
            first = lo if first is None else min(first, lo)
            last = hi if last is None else max(last, hi)
        same_day = (await db.execute(select(func.max(c)).where(mine, c <= cutoff, c >= clock.at(clock.as_of(), 0, 0)))).scalar()
        if same_day is not None:
            latest = max(latest, same_day)
    if first is None:
        return "nothing after the as-of day"
    # In order, in the hour after the day's last dated event (closer together if the run took longer).
    start = min(latest + timedelta(minutes=1), cutoff - timedelta(minutes=1) - WINDOW)
    span = last - first
    k = min(1.0, WINDOW / span) if span else 1.0
    # The audit log refuses updates. As the reset does (seed/esg_demo/generate.py), the guard is lifted
    # for sample data on this machine only, inside this transaction, and put back before it ends.
    host = urlparse(get_settings().async_database_url.replace("+asyncpg", "")).hostname
    if host not in ("127.0.0.1", "localhost", "::1") or not get_settings().is_local:
        raise RuntimeError("Sample data is dated on this machine only.")
    await db.execute(text('ALTER TABLE "EsgAuditLog" DISABLE TRIGGER USER'))
    by_table: dict = {}
    for tbl, c in cols:
        by_table.setdefault(tbl, []).append(c)
    moved = 0
    for tbl, tcols in by_table.items():
        # One statement per table, naming every time column, so no column is stamped "now" on update.
        r = await db.execute(update(tbl).where(tbl.c.partition == part, or_(*(c > cutoff for c in tcols))).values({
            c.name: case((c > cutoff, literal(start) + (c - literal(first)) * k), else_=c) for c in tcols}))
        moved += r.rowcount or 0
    await _move_json(db, part, first, last, lambda x: start + (min(max(x, first), last) - first) * k)
    # A request and its entry in the audit log are one moment, but the row is stamped when its transaction opens
    # and the log when it closes: up to a minute apart on the machine that seeds.
    rs, al = EsgRestatement.__table__, EsgAuditLog.__table__
    asked = select(func.max(al.c.createdAt)).where(al.c.partition == part, al.c.action == "RESTATEMENT_REQUEST", al.c.entityId == rs.c.id)
    await db.execute(update(rs).where(rs.c.partition == part, asked.correlate(rs).scalar_subquery().is_not(None))
                     .values(createdAt=asked.correlate(rs).scalar_subquery(), updatedAt=rs.c.updatedAt))
    db.expire_all()
    await rechain(db, part)
    await db.execute(text('ALTER TABLE "EsgAuditLog" ENABLE TRIGGER USER'))
    end = start + span * k
    return (f"{moved} rows dated {clock.as_of():%d %b %Y}, {start.astimezone(clock.IST):%H:%M} to "
            f"{end.astimezone(clock.IST):%H:%M}; audit chain rebuilt")


async def _move_json(db: AsyncSession, partition: str, first: datetime, last: datetime, to: Callable[[datetime], datetime]) -> int:
    """Times written inside JSON while the seed ran, moved the way the time columns were. Only times of the run
    itself: anything later is about the future, anything earlier is the sample's own date."""
    lo, hi, n = first - timedelta(minutes=5), last + timedelta(minutes=5), 0

    def one(m: re.Match) -> str:
        x = datetime.fromisoformat(m.group(0))
        return to(x).isoformat() if lo <= x <= hi else m.group(0)

    days = sorted({f"%{d:%Y-%m-%d}T%" for d in (lo, hi)})
    for tbl in Base.metadata.sorted_tables:
        cols = [c for c in tbl.columns if isinstance(c.type, JSON)]
        if "partition" not in tbl.c or not cols:
            continue
        keep = {c.name: c for c in tbl.columns if isinstance(c.type, DateTime)}  # so none is stamped "now" on update
        pk = list(tbl.primary_key.columns)
        for r in (await db.execute(select(*pk, *cols).where(
                tbl.c.partition == partition, or_(*(cast(c, Text).like(d) for c in cols for d in days))))).mappings().all():
            new = {}
            for c in cols:
                old = json.dumps(r[c.name], ensure_ascii=False)
                moved = STAMP.sub(one, old)
                if moved != old:
                    new[c.name] = json.loads(moved)
            if new:
                await db.execute(update(tbl).where(*(p == r[p.name] for p in pk)).values(keep | new))
                n += 1
    return n


async def rechain(db: AsyncSession, partition: str) -> None:
    """Chain the company's audit log again in time order, exactly as access.audit() writes a row."""
    a = EsgAuditLog.__table__.c
    prev = None
    for r in (await db.execute(select(EsgAuditLog.__table__).where(a.partition == partition)
                               .order_by(a.createdAt, a.id))).mappings().all():
        body = {"p": prev, "a": r["action"], "e": r["entity"], "i": r["entityId"], "u": r["actorId"] or r["actorLabel"],
                "d": r["detailJson"], "t": r["createdAt"].isoformat()}
        body |= {k: v for k, v in (("r", r["actorRole"]), ("b", r["beforeJson"]), ("n", r["afterJson"]), ("w", r["reason"])) if v is not None}
        h = hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()
        if r["prevHash"] != prev or r["hash"] != h:
            await db.execute(update(EsgAuditLog.__table__).where(a.id == r["id"]).values(prevHash=prev, hash=h))
        prev = h
