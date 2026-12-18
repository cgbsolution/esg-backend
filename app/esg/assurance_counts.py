"""Assessor query counts: the one calculation behind every screen that shows them.

A query is *open* while it waits for the company (status OPEN) and *answered* while it waits for the
assessor (ANSWERED). A CLOSED query waits for no one. The company's totals count the queries of its
ACTIVE engagements only; a closed engagement's queries are kept as history.

Used by the assurance and assessor screens, the Overview, the board dashboard and the board paper,
so that one fact never shows as two numbers.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from . import models as M

ACTIVE = "ACTIVE"
STATUSES = ("OPEN", "ANSWERED", "CLOSED")


def _zero() -> dict[str, int]:
    return {s: 0 for s in STATUSES}


@dataclass
class QueryCounts:
    open: int = 0  # waiting for the company
    answered: int = 0  # waiting for the assessor
    activeEngagements: int = 0
    active: set[str] = field(default_factory=set)  # ids of the ACTIVE engagements
    byEngagement: dict[str, dict[str, int]] = field(default_factory=dict)  # every engagement, closed ones included
    byFigure: dict[tuple[str, str], dict[str, int]] = field(default_factory=dict)  # (engagementId, resultCode)

    def engagement(self, eid: str) -> dict[str, int]:
        return dict(self.byEngagement.get(eid) or _zero())

    def figure(self, eid: str, code: str) -> dict[str, int]:
        return dict(self.byFigure.get((eid, code)) or _zero())

    def summary(self) -> dict:
        return {"openQueries": self.open, "answeredQueries": self.answered, "activeEngagements": self.activeEngagements}


async def query_counts(db: AsyncSession, partition: str) -> QueryCounts:
    Q, E = M.AssessorQuery, M.AssessorEngagement
    status = dict((await db.execute(select(E.id, E.status).where(E.partition == partition))).all())
    out = QueryCounts(active={i for i, s in status.items() if s == ACTIVE})
    out.activeEngagements = len(out.active)
    rows = (await db.execute(select(Q.engagementId, Q.resultCode, Q.status, func.count()).where(Q.partition == partition)
                             .group_by(Q.engagementId, Q.resultCode, Q.status))).all()
    for eid, code, st, n in rows:
        if st not in STATUSES:
            continue
        out.byEngagement.setdefault(eid, _zero())[st] += n
        out.byFigure.setdefault((eid, code), _zero())[st] += n
        if eid in out.active:
            if st == "OPEN":
                out.open += n
            elif st == "ANSWERED":
                out.answered += n
    return out
