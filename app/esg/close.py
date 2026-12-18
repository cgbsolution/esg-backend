"""Close readiness of one month: the one place its counts are made.

Close readiness, the overview, the board view and the lock all read these figures, so a
month shows the same completeness and the same blockers wherever it appears."""

from __future__ import annotations

from collections.abc import Callable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from . import models as M
from .catalog import METRIC_BY_CODE
from .common import month_label, site_map
from .dq import missing_evidence
from .quality import service as quality

# Figures that arrive from a feed rather than as a task (manhours from SafeOps360 or the
# safety return) are still expected every month: a site without them is not complete.
EXPECTED_FEEDS = {"MANUFACTURING": ["MANHOURS_H"]}


async def default_month(db: AsyncSession, partition: str) -> M.EsgReportingPeriod | None:
    """The earliest open or in-review month that has data tasks (a legacy import can create
    older months with none)."""
    with_tasks = select(M.EsgDataTask.periodMonth).where(M.EsgDataTask.partition == partition).distinct()
    return (await db.execute(select(M.EsgReportingPeriod).where(
        M.EsgReportingPeriod.partition == partition,
        M.EsgReportingPeriod.status.in_([M.PERIOD_IN_REVIEW, M.PERIOD_OPEN]),
        M.EsgReportingPeriod.periodMonth.in_(with_tasks)).order_by(M.EsgReportingPeriod.periodMonth).limit(1))).scalar_one_or_none()


async def readiness(db: AsyncSession, partition: str, period: M.EsgReportingPeriod,
                    can_see: Callable[[str], bool] | None = None) -> dict:
    m = period.periodMonth
    sites = await site_map(db, partition)
    tasks = (await db.execute(select(M.EsgDataTask).where(M.EsgDataTask.partition == partition, M.EsgDataTask.periodMonth == m))).scalars().all()
    issues = (await db.execute(select(M.EsgDataQualityIssue).where(M.EsgDataQualityIssue.partition == partition,
                                                                   M.EsgDataQualityIssue.periodMonth == m))).scalars().all()
    flagged = await quality.open_blocks(db, partition, m)
    # Bills missing are counted live (the data-quality rule only runs when a month moves to review or is locked).
    no_bill: dict[str, int] = {}
    for r in await missing_evidence(db, partition, [m]):
        no_bill[r.plantId] = no_bill.get(r.plantId, 0) + 1
    feed_recs = (await db.execute(select(M.EsgActivityRecord.plantId, M.EsgActivityRecord.metricCode, M.EsgActivityRecord.status).where(
        M.EsgActivityRecord.partition == partition, M.EsgActivityRecord.periodMonth == m, M.EsgActivityRecord.isCurrent.is_(True),
        M.EsgActivityRecord.metricCode.in_([c for cs in EXPECTED_FEEDS.values() for c in cs])))).all()
    feeds = {(p, c): st for p, c, st in feed_recs}
    rows = []
    for pid, s in sites.items():
        if can_see is not None and not can_see(pid):
            continue
        ts = [t for t in tasks if t.plantId == pid]
        iss = [i for i in issues if i.plantId == pid and i.status == M.DQ_OPEN and i.ruleCode != "DQ.EVIDENCE_MISSING"]
        task_codes = {t.metricCode for t in ts}
        expected_feeds = [c for c in EXPECTED_FEEDS.get(s["siteType"], []) if c not in task_codes] if ts else []
        feeds_done = sum(1 for c in expected_feeds if feeds.get((pid, c)) == M.REC_APPROVED)
        missing = [METRIC_BY_CODE.get(c, {}).get("name", c) for c in expected_feeds if (pid, c) not in feeds]
        expected = len(ts) + len(expected_feeds)
        approved = sum(1 for t in ts if t.status == M.TASK_APPROVED) + feeds_done
        returned = sum(1 for t in ts if t.status == M.TASK_RETURNED)
        dq_blockers = sum(1 for i in iss if i.severity == M.SEV_BLOCKER)
        blockers = dq_blockers + flagged.get(pid, 0) + no_bill.get(pid, 0)
        warnings = sum(1 for i in iss if i.severity == M.SEV_WARN)
        state = ("CLEAN" if approved == expected and not blockers and not warnings else
                 "BLOCKED" if blockers else "WAITING" if approved < expected else "WARNINGS")
        rows.append({"plantId": pid, "siteCode": s["code"], "siteName": s["name"], "siteType": s["siteType"], "tasks": expected,
                     "approved": approved, "submitted": sum(1 for t in ts if t.status == M.TASK_SUBMITTED),
                     "returned": returned, "open": sum(1 for t in ts if t.status == M.TASK_OPEN) + len(missing),
                     "missingFeeds": missing, "evidenceMissing": no_bill.get(pid, 0),
                     # rounded down: a month is shown as 100% only when every item is approved
                     "completenessPct": (approved * 100 // expected) if expected else 100,
                     "blockers": blockers, "dataQualityBlockers": dq_blockers, "anomalyBlocks": flagged.get(pid, 0),
                     "warnings": warnings, "info": sum(1 for i in iss if i.severity == M.SEV_INFO), "state": state})
    total_t = sum(r["tasks"] for r in rows)
    total_a = sum(r["approved"] for r in rows)
    blockers = sum(r["blockers"] for r in rows)
    with_tasks = [r for r in rows if r["tasks"]]
    return {"month": m.isoformat(), "label": month_label(m), "fy": period.fy, "periodStatus": period.status,
            "tasks": total_t, "approved": total_a,
            "submitted": sum(r["submitted"] for r in rows), "open": sum(r["open"] + r["returned"] for r in rows),
            "completenessPct": (total_a * 100 // total_t) if total_t else 100, "openBlockers": blockers,
            "dataQualityBlockers": sum(r["dataQualityBlockers"] for r in rows),
            "anomalyBlocks": sum(r["anomalyBlocks"] for r in rows), "evidenceMissing": sum(r["evidenceMissing"] for r in rows),
            "returned": sum(r["returned"] for r in rows),
            "openWarnings": sum(r["warnings"] for r in rows),
            "sitesReady": sum(1 for r in with_tasks if r["approved"] == r["tasks"] and not r["blockers"]),
            "sitesTotal": len(with_tasks),
            "canLock": blockers == 0 and total_t > 0 and total_a == total_t and period.status not in (M.PERIOD_LOCKED, M.PERIOD_RESTATED),
            "sites": rows}
