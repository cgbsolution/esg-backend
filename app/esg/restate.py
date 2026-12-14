"""Restating a locked month (F5).

``carry_out`` is the only code that applies an approved restatement. It writes
a new version of the record, recalculates every financial year, stores the
before / after of each affected result and disclosure, and marks the month as
restated. The API endpoint checks who may approve; the demo seed calls the same
function, so a sample restatement is as real as one approved on screen.
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import User

from . import models as M
from .access import audit, fy_of
from .calc import diff_totals, run_calculation
from .common import metric_meta, site_map
from .dq import run_dq
from .frameworks import disclosures_using
from .units import to_canonical


def run_title(x: M.EsgRestatement, metric_name: str, site_code: str) -> str:
    """"Restatement: April 2026 grid electricity correction at KTW-S05"."""
    name = metric_name if metric_name[:2].isupper() else metric_name[:1].lower() + metric_name[1:]
    return f"Restatement: {x.periodMonth:%B %Y} {name} correction at {site_code}"


async def carry_out(db: AsyncSession, partition: str, x: M.EsgRestatement, approver: User, note: str | None) -> dict:
    """Apply restatement ``x``. The caller has checked the approver and commits."""
    now = datetime.now(timezone.utc)
    old = await db.get(M.EsgActivityRecord, x.oldRecordId)
    fy = fy_of(x.periodMonth)
    _, before, _, _ = await run_calculation(db, partition, [fy], approver.id, persist=False)
    meta = metric_meta(x.metricCode)
    conv = to_canonical(x.newValue, x.newUnit, meta["unit"])
    new = M.EsgActivityRecord(partition=partition, plantId=old.plantId, periodId=old.periodId, periodMonth=old.periodMonth, metricCode=old.metricCode,
                              value=x.newValue, unit=x.newUnit, normalisedValue=conv.value, normalisedUnit=conv.unit, conversionNote=conv.note,
                              sourceType=old.sourceType, sourceRef=old.sourceRef, makerId=x.requestedById, checkerId=approver.id,
                              status=M.REC_APPROVED, evidenceIds=old.evidenceIds, comment=f"Restatement: {x.reason}", taskId=old.taskId, origin=old.origin, ingestedById=x.requestedById, ingestedAt=now,
                              version=old.version + 1, supersedesId=old.id, isCurrent=True, restatementId=x.id,
                              createdAt=now, submittedAt=now, reviewedAt=now)
    old.isCurrent, old.status = False, M.REC_SUPERSEDED
    db.add(new)
    await db.flush()

    sites = await site_map(db, partition)
    site_code = sites.get(x.plantId, {}).get("code", "")
    fys = sorted({f for (f,) in (await db.execute(select(M.EsgReportingPeriod.fy).where(M.EsgReportingPeriod.partition == partition))).all()})
    run, after, _, _ = await run_calculation(db, partition, fys, approver.id, kind="RESTATEMENT", title=run_title(x, meta["name"], site_code), reason=x.reason)
    totals = diff_totals(before, [a for a in after if a.fy == fy])
    disclosures = []
    for d in totals:
        disclosures += [{**u, "resultCode": d["resultCode"], "before": d["before"], "after": d["after"]} for u in disclosures_using(d["resultCode"])]
        db.add(M.EsgDisclosureFlag(partition=partition, fy=fy, resultCode=d["resultCode"], reason="RESTATEMENT", refId=x.id,
                                   beforeValue=d["before"], afterValue=d["after"]))

    period = await db.get(M.EsgReportingPeriod, x.periodId)
    period.status, period.version, period.lockRunId = M.PERIOD_RESTATED, period.version + 1, run.id
    x.status, x.newRecordId, x.decidedAt, x.decisionNote = "APPROVED", new.id, now, note
    x.beforeRunId, x.afterRunId = None, run.id
    x.diffJson = {"metric": [{"code": x.metricCode, "label": meta["name"], "before": old.normalisedValue, "after": conv.value, "unit": meta["unit"]}],
                  "results": totals, "disclosures": disclosures}
    await audit(db, partition, approver, "RESTATEMENT_APPROVE", "EsgRestatement", x.id,
                {"newRecordId": new.id, "oldRecordId": old.id, "runId": run.id, "changedResults": len(totals)},
                before={"value": old.normalisedValue, "unit": old.normalisedUnit}, after={"value": conv.value, "unit": conv.unit}, reason=x.reason)
    await run_dq(db, partition, [x.periodMonth], {k: v["name"] for k, v in sites.items()})
    return {"newRecordId": new.id, "runId": run.id, "diff": x.diffJson}
