"""Restating a locked month (F5).

``carry_out`` is the only code that applies an approved restatement. It writes
a new version of the record, recalculates every financial year, stores the
before / after of each affected result and disclosure, and marks the month as
restated. The API endpoint checks who may approve; the demo seed calls the same
function, so a sample restatement is as real as one approved on screen.

Requests that share a ``groupKey`` (the figures of one site-month that a feed
such as SafeOps360 changed together) are applied together: one recalculation,
one restatement run, every figure's before / after. A request whose new entry
was filed by the feed (``newRecordId`` set, not current yet) promotes that entry,
with its evidence and provenance; otherwise the new entry is written here.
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


def run_title(x: M.EsgRestatement, metric_name: str, site_code: str, n: int = 1) -> str:
    """"Restatement: April 2026 grid electricity correction at KTW-S05"; a group: "… 4 figures from SafeOps360 at …"."""
    if n > 1:
        src = " from SafeOps360" if x.origin == "safeops360" else ""
        return f"Restatement: {x.periodMonth:%B %Y} {n} figures{src} at {site_code}"
    name = metric_name if metric_name[:2].isupper() else metric_name[:1].lower() + metric_name[1:]
    return f"Restatement: {x.periodMonth:%B %Y} {name} correction at {site_code}"


async def group_of(db: AsyncSession, partition: str, x: M.EsgRestatement) -> list[M.EsgRestatement]:
    """``x`` and the open requests filed with it, ``x`` first."""
    if not x.groupKey:
        return [x]
    rest = (await db.execute(select(M.EsgRestatement).where(
        M.EsgRestatement.partition == partition, M.EsgRestatement.groupKey == x.groupKey, M.EsgRestatement.status == "REQUESTED",
        M.EsgRestatement.id != x.id).order_by(M.EsgRestatement.metricCode))).scalars().all()
    return [x, *rest]


async def _apply(db: AsyncSession, partition: str, x: M.EsgRestatement, approver: User,
                 now: datetime) -> tuple[M.EsgActivityRecord, M.EsgActivityRecord, dict]:
    old = await db.get(M.EsgActivityRecord, x.oldRecordId)
    meta = metric_meta(x.metricCode)
    conv = to_canonical(x.newValue, x.newUnit, meta["unit"])
    new = await db.get(M.EsgActivityRecord, x.newRecordId) if x.newRecordId else None
    if new is not None and not new.isCurrent and new.status == M.REC_SUBMITTED:  # filed by the feed with the request
        new.status, new.checkerId, new.reviewedAt, new.isCurrent = M.REC_APPROVED, approver.id, now, True
        new.value, new.unit, new.normalisedValue, new.normalisedUnit, new.conversionNote = x.newValue, x.newUnit, conv.value, conv.unit, conv.note
    else:
        new = M.EsgActivityRecord(
            partition=partition, plantId=old.plantId, periodId=old.periodId, periodMonth=old.periodMonth, metricCode=old.metricCode,
            value=x.newValue, unit=x.newUnit, normalisedValue=conv.value, normalisedUnit=conv.unit, conversionNote=conv.note,
            sourceType=old.sourceType, sourceRef=x.sourceRef or old.sourceRef, makerId=x.requestedById, checkerId=approver.id,
            status=M.REC_APPROVED, evidenceIds=old.evidenceIds, comment=f"Restatement: {x.reason}", taskId=old.taskId,
            origin=x.origin or old.origin, ingestedById=x.requestedById, ingestedAt=now,
            rawPayloadHash=x.rawPayloadHash if x.origin else old.rawPayloadHash,
            sourceDetailJson=x.sourceDetailJson if x.origin else old.sourceDetailJson,
            version=old.version + 1, supersedesId=old.id, isCurrent=True, restatementId=x.id,
            createdAt=now, submittedAt=now, reviewedAt=now)
        db.add(new)
    old.isCurrent, old.status = False, M.REC_SUPERSEDED
    await db.flush()
    # The restated value keeps the old value's files: linked, not only listed, so the bill is found
    # by the missing-bill check and opens from the new record like any other.
    linked = set((await db.execute(select(M.EsgEvidenceLink.evidenceId).where(M.EsgEvidenceLink.recordId == new.id))).scalars().all())
    carried = (await db.execute(select(M.EsgEvidenceLink.evidenceId).where(M.EsgEvidenceLink.recordId == old.id))).scalars().all()
    for eid in dict.fromkeys([*carried, *(new.evidenceIds or [])]):
        if eid not in linked:
            db.add(M.EsgEvidenceLink(evidenceId=eid, recordId=new.id))
    if carried and not new.evidenceIds:
        new.evidenceIds = list(dict.fromkeys(carried))
    await db.flush()
    if old.taskId:
        t = await db.get(M.EsgDataTask, old.taskId)
        if t is not None and t.currentRecordId == old.id:
            t.currentRecordId = new.id
    return old, new, {"code": x.metricCode, "label": meta["name"], "before": old.normalisedValue, "after": conv.value, "unit": meta["unit"]}


async def carry_out(db: AsyncSession, partition: str, x: M.EsgRestatement, approver: User, note: str | None) -> dict:
    """Apply restatement ``x`` and the open requests filed with it. The caller has checked the approver and commits."""
    now = datetime.now(timezone.utc)
    group = await group_of(db, partition, x)
    fy = fy_of(x.periodMonth)
    _, before, _, _ = await run_calculation(db, partition, [fy], approver.id, persist=False)
    applied = []
    for r in group:
        applied.append((r, *await _apply(db, partition, r, approver, now)))

    sites = await site_map(db, partition)
    site_code = sites.get(x.plantId, {}).get("code", "")
    meta = metric_meta(x.metricCode)
    fys = sorted({f for (f,) in (await db.execute(select(M.EsgReportingPeriod.fy).where(M.EsgReportingPeriod.partition == partition))).all()})
    reason = x.reason if len(group) == 1 else "; ".join(r.reason for r in group)
    run, after, _, _ = await run_calculation(db, partition, fys, approver.id, kind="RESTATEMENT",
                                             title=run_title(x, meta["name"], site_code, len(group)), reason=reason)
    totals = diff_totals(before, [a for a in after if a.fy == fy])
    disclosures = []
    for d in totals:
        disclosures += [{**u, "resultCode": d["resultCode"], "before": d["before"], "after": d["after"]} for u in disclosures_using(d["resultCode"])]
        db.add(M.EsgDisclosureFlag(partition=partition, fy=fy, resultCode=d["resultCode"], reason="RESTATEMENT", refId=x.id,
                                   beforeValue=d["before"], afterValue=d["after"]))

    period = await db.get(M.EsgReportingPeriod, x.periodId)
    period.status, period.version, period.lockRunId = M.PERIOD_RESTATED, period.version + 1, run.id
    diff = {"metric": [m for _, _, _, m in applied], "results": totals, "disclosures": disclosures}
    if len(group) > 1:
        diff["group"] = [r.id for r in group]
    for r, old, new, m in applied:
        r.status, r.newRecordId, r.decidedAt, r.decisionNote = "APPROVED", new.id, now, note
        r.approverId = r.approverId or approver.id
        r.beforeRunId, r.afterRunId = None, run.id
        r.diffJson = diff
        await audit(db, partition, approver, "RESTATEMENT_APPROVE", "EsgRestatement", r.id,
                    {"newRecordId": new.id, "oldRecordId": old.id, "runId": run.id, "changedResults": len(totals),
                     **({"group": r.groupKey, "withRequest": x.id} if len(group) > 1 else {})},
                    before={"value": old.normalisedValue, "unit": old.normalisedUnit}, after={"value": m["after"], "unit": m["unit"]},
                    reason=r.reason)
    await run_dq(db, partition, [x.periodMonth], {k: v["name"] for k, v in sites.items()})
    return {"newRecordId": applied[0][2].id, "runId": run.id, "diff": diff, "approved": [r.id for r in group]}


async def reject(db: AsyncSession, partition: str, x: M.EsgRestatement, approver: User, note: str | None) -> list[str]:
    """Reject ``x`` and the open requests filed with it; an entry filed with a request is set aside. The caller commits."""
    now = datetime.now(timezone.utc)
    group = await group_of(db, partition, x)
    for r in group:
        r.status, r.decidedAt, r.decisionNote = "REJECTED", now, note
        r.approverId = r.approverId or approver.id
        if r.newRecordId:
            new = await db.get(M.EsgActivityRecord, r.newRecordId)
            if new is not None and not new.isCurrent and new.status == M.REC_SUBMITTED:
                new.status, new.checkerId, new.reviewedAt = M.REC_SUPERSEDED, approver.id, now
                new.reviewComment = f"Restatement rejected: {note or 'no reason given'}"
        await audit(db, partition, approver, "RESTATEMENT_REJECT", "EsgRestatement", r.id,
                    {"note": note, **({"group": r.groupKey, "withRequest": x.id} if len(group) > 1 else {})},
                    before={"status": "REQUESTED"}, after={"status": "REJECTED"}, reason=note)
    return [r.id for r in group]
