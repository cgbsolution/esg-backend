"""Pulling the monthly safety figures from SafeOps360 into the ledger (WS6).

One sync reads a range of months from SafeOps360 (signed, for this company's
SafeOps360 tenant only) and, for every site-month and figure:

* **open month, new or changed figure** — files a submitted entry
  (``origin = safeops360``) with the incidents behind it in
  ``sourceDetailJson``, and the feed's rows as evidence. It goes to the review
  queue like any entry. If SafeOps360 has itself approved the site-month and the
  figure is the one it approved, the rule approves the entry straight away and
  writes an audit row saying so; a figure SafeOps360 has not approved, or that
  has changed since it was approved, waits for a person.
* **open month, same figure** — nothing (or the rule approves a waiting entry
  once SafeOps360 approves it). A person's entry still waiting for review is
  never overwritten.
* **locked month, changed figure** — never written over: the new figure is
  filed as a submitted entry that is not current yet, with a restatement request
  for it. The figures of one site-month that changed together are requested
  together, and approved together (``restate.carry_out``).
* **SafeOps360 unreachable** — nothing is filed and each month of the range is
  marked unavailable, which the data-quality run turns into a blocker for
  closing it: a month is never closed on figures the feed could not confirm.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import User

from .. import jobs
from .. import models as M
from ..access import audit, fy_bounds, fy_of
from ..catalog import METRIC_BY_CODE
from ..common import site_map, store_bytes
from ..flags import load_flags
from ..formatting import IST, num
from ..models_social import (MONTH_OK, MONTH_UNAVAILABLE, SYNC_DONE, SYNC_FAILED, SYNC_PARTIAL, SYNC_REFUSED, SYNC_UNAVAILABLE,
                             EsgSafeOpsLink, EsgSafeOpsMonth, EsgSafeOpsSync)
from ..quality import service as quality
from ..social.catalog import FEED_CODES
from ..tenancy import tenant
from . import client as K

log = logging.getLogger(__name__)

MAKER = "safeops360"  # who files a SafeOps360 figure (user_names: "SafeOps360 (feed)")
RULE = "rule:safeops360"  # who approves one by rule
RULE_LABEL = "Rule: unchanged from the SafeOps360 approved state"
WITHDRAWN = "WITHDRAWN"


class SyncError(Exception):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _same(a: float | None, b: float | None) -> bool:
    return a is not None and b is not None and abs(a - b) <= 1e-9 * max(1.0, abs(b))


def _next_month(m: date) -> date:
    return date(m.year + (m.month == 12), m.month % 12 + 1, 1)


async def get_link(db: AsyncSession, partition: str, *, lock: bool = False) -> EsgSafeOpsLink | None:
    q = select(EsgSafeOpsLink).where(EsgSafeOpsLink.partition == partition)
    if lock:
        q = q.with_for_update()
    return (await db.execute(q)).scalar_one_or_none()


def incident_url(link: EsgSafeOpsLink, ref: str) -> str:
    base = (link.webUrl or "/safeops360/incidents").rstrip("/")
    return f"{base}/{ref}"


async def default_months(db: AsyncSession, partition: str, today: date) -> list[date]:
    """Every reporting month of this financial year and the last that has ended: locked months too,
    so a change SafeOps360 makes to a closed month is seen and goes to a restatement."""
    lo = fy_bounds(fy_of(today))[0]
    lo = date(lo.year - 1, lo.month, 1)
    return [m for (m,) in (await db.execute(select(M.EsgReportingPeriod.periodMonth).where(
        M.EsgReportingPeriod.partition == partition, M.EsgReportingPeriod.periodMonth >= lo,
        M.EsgReportingPeriod.periodMonth < today.replace(day=1)).order_by(M.EsgReportingPeriod.periodMonth))).all()]


async def _set_months(db: AsyncSession, partition: str, months: list[date], status: str, sync: EsgSafeOpsSync, now: datetime,
                      error: str | None = None, approved: dict[date, bool] | None = None) -> None:
    cur = {m.periodMonth: m for m in (await db.execute(select(EsgSafeOpsMonth).where(
        EsgSafeOpsMonth.partition == partition, EsgSafeOpsMonth.periodMonth.in_(months or [date(1900, 1, 1)])))).scalars()}
    for m in months:
        row = cur.get(m)
        if row is None:
            row = EsgSafeOpsMonth(partition=partition, periodMonth=m, status=status, lastAttemptAt=now)
            db.add(row)
        row.status, row.lastAttemptAt, row.lastSyncId, row.error = status, now, sync.id, error
        if status == MONTH_OK:
            row.lastSuccessAt = now
            row.approvedInSource = bool((approved or {}).get(m))
    await db.flush()  # the data-quality run that follows reads these rows


def _evidence_csv(tenant_ref: str, site: str, month: date, s: dict) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["SafeOps360 tenant", tenant_ref, "Site", site, "Month", f"{month:%b %Y}"])
    approved = s.get("approved")
    w.writerow(["Approved in SafeOps360", approved["at"] if approved else "not yet"])
    w.writerow([])
    w.writerow(["Figure", "Value", "Incidents"])
    for code in FEED_CODES:
        w.writerow([METRIC_BY_CODE[code]["name"], s["figures"].get(code, 0), " ".join(s["incidents"].get(code, []))])
    w.writerow([])
    w.writerow(["Incident", "Date", "Category", "Group", "Employment", "High consequence", "Title", "Version"])
    for ref, i in sorted(s.get("incidentDetail", {}).items()):
        w.writerow([ref, i["date"], i["category"], i["group"], i["employment"], "yes" if i["highConsequence"] else "no", i["title"], i["version"]])
    return buf.getvalue().encode("utf-8")


async def _evidence(db: AsyncSession, partition: str, plant_id: str, site: str, month: date, s: dict, tenant_ref: str, now: datetime) -> M.EsgEvidence:
    content = _evidence_csv(tenant_ref, site, month, s)
    sha = hashlib.sha256(content).hexdigest()
    ev = (await db.execute(select(M.EsgEvidence).where(M.EsgEvidence.partition == partition, M.EsgEvidence.sha256 == sha,
                                                       M.EsgEvidence.deletedAt.is_(None)).limit(1))).scalar_one_or_none()
    if ev:
        return ev
    _, key = store_bytes(partition, content, ".csv")
    ev = M.EsgEvidence(partition=partition, plantId=plant_id, storageKey=key, sha256=sha, sizeBytes=len(content), mimeType="text/csv",
                       originalName=f"safeops360-{site}-{month:%Y-%m}.csv", captureMethod="CONNECTOR", capturedById=MAKER, capturedAt=now)
    db.add(ev)
    await db.flush()
    return ev


def _detail(link: EsgSafeOpsLink, site: str, month: date, s: dict, code: str, sync_id: str) -> dict:
    refs = s["incidents"].get(code, [])
    det = s.get("incidentDetail", {})
    approved = s.get("approved")
    return {"system": "SafeOps360", "tenant": link.tenantRef, "site": site, "month": f"{month:%Y-%m}", "syncId": sync_id,
            "approvedInSafeOps360": bool(approved), "approvedAt": approved["at"] if approved else None,
            "approvedValue": (approved or {}).get("figures", {}).get(code) if approved else None,
            "incidents": [{"ref": r, "title": det.get(r, {}).get("title"), "date": det.get(r, {}).get("date"),
                           "category": det.get(r, {}).get("category"), "group": det.get(r, {}).get("group"),
                           "version": det.get(r, {}).get("version"), "url": incident_url(link, r)} for r in refs]}


def _payload_hash(s: dict) -> str:
    return hashlib.sha256(json.dumps(s, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


async def _sibling_checker(db: AsyncSession, partition: str, plant_id: str) -> str | None:
    return (await db.execute(select(M.EsgDataTask.checkerId).where(
        M.EsgDataTask.partition == partition, M.EsgDataTask.plantId == plant_id, M.EsgDataTask.checkerId.is_not(None))
        .order_by(M.EsgDataTask.periodMonth.desc()).limit(1))).scalar_one_or_none()


async def sync(db: AsyncSession, partition: str, *, trigger: str, user: User | None = None, months: list[date] | None = None,
               now: datetime | None = None) -> EsgSafeOpsSync:
    """Pull and file. The caller commits."""
    now = now or _now()
    link = await get_link(db, partition, lock=True)
    if link is None or not link.enabled:
        raise SyncError("SafeOps360 is not connected for this company.")
    today = now.astimezone(IST).date()
    months = sorted(set(months)) if months else await default_months(db, partition, today)
    months = [m for m in months if _next_month(m) <= today]
    if not months:
        raise SyncError("No reporting month in the range has ended yet.")
    s = EsgSafeOpsSync(partition=partition, trigger=trigger, triggeredById=user.id if user else None, startedAt=now,
                       fromMonth=months[0], toMonth=months[-1], status="RUNNING")
    db.add(s)
    await db.flush()
    who = user.name if user else "the schedule"
    try:
        data = await K.get_json(base_url=link.baseUrl, tenant=link.tenantRef, key_id=link.keyId, credentials_ref=link.credentialsRef,
                                path="/api/v1/esg-feed/monthly", params={"from": f"{months[0]:%Y-%m}", "to": f"{months[-1]:%Y-%m}"})
    except (K.Unavailable, K.Refused) as e:
        s.status = SYNC_UNAVAILABLE if isinstance(e, K.Unavailable) else SYNC_REFUSED
        s.error, s.finishedAt = str(e), _now()
        s.countsJson = {"months": len(months)}
        await _set_months(db, partition, months, MONTH_UNAVAILABLE, s, now, str(e))
        link.lastSyncId = s.id
        await audit(db, partition, user, "SAFEOPS360_SYNC", "EsgSafeOpsSync", s.id,
                    {"status": s.status, "from": f"{months[0]:%Y-%m}", "to": f"{months[-1]:%Y-%m}", "error": str(e), "trigger": trigger},
                    actor_label=None if user else "SafeOps360 sync")
        await _dq(db, partition, months)
        return s
    if data.get("tenant") != link.tenantRef:
        s.status, s.error, s.finishedAt = SYNC_REFUSED, "SafeOps360 answered for another tenant", _now()
        raise SyncError("SafeOps360 answered for another tenant; nothing was filed.")
    s.payloadSha256 = hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    try:
        outcomes = await _file(db, partition, link, s, data, set(months), now, who)
    except Exception as e:  # noqa: BLE001 - recorded on the sync; the caller rolls back
        s.status, s.error, s.finishedAt = SYNC_FAILED, f"{type(e).__name__}: {e}"[:1000], _now()
        raise
    c = Counter(o["outcome"] for o in outcomes)
    s.countsJson = {"months": len(months), **c}
    s.outcomesJson = [o for o in outcomes if o["outcome"] != "unchanged"][:3000]
    s.status = SYNC_PARTIAL if c.get("rejected") or c.get("skipped") else SYNC_DONE
    s.finishedAt = _now()
    approved = {m: all(x.get("approved") for x in sites) for m, sites in
                ((date.fromisoformat(mm["month"] + "-01"), mm["sites"]) for mm in data.get("months", []))}
    await _set_months(db, partition, months, MONTH_OK, s, now, approved=approved)
    link.lastSyncId = s.id
    await audit(db, partition, user, "SAFEOPS360_SYNC", "EsgSafeOpsSync", s.id,
                {"status": s.status, "from": f"{months[0]:%Y-%m}", "to": f"{months[-1]:%Y-%m}", "counts": s.countsJson, "trigger": trigger},
                actor_label=None if user else "SafeOps360 sync")
    await _dq(db, partition, months)
    return s


async def _dq(db: AsyncSession, partition: str, months: list[date]) -> None:
    from ..dq import run_dq

    open_months = [m for (m,) in (await db.execute(select(M.EsgReportingPeriod.periodMonth).where(
        M.EsgReportingPeriod.partition == partition, M.EsgReportingPeriod.periodMonth.in_(months),
        M.EsgReportingPeriod.status.in_([M.PERIOD_OPEN, M.PERIOD_IN_REVIEW])))).all()]
    if open_months:
        await run_dq(db, partition, open_months, {k: v["name"] for k, v in (await site_map(db, partition)).items()})


async def _file(db: AsyncSession, partition: str, link: EsgSafeOpsLink, s: EsgSafeOpsSync, data: dict, window: set[date], now: datetime,
                who: str) -> list[dict]:
    sites = await site_map(db, partition)
    by_code = {v["code"]: k for k, v in sites.items()}
    months = sorted(window)
    periods = {p.periodMonth: p for p in (await db.execute(select(M.EsgReportingPeriod).where(
        M.EsgReportingPeriod.partition == partition, M.EsgReportingPeriod.periodMonth.in_(months)))).scalars()}
    tasks = {(t.plantId, t.periodMonth, t.metricCode): t for t in (await db.execute(select(M.EsgDataTask).where(
        M.EsgDataTask.partition == partition, M.EsgDataTask.periodMonth.in_(months), M.EsgDataTask.metricCode.in_(FEED_CODES)))).scalars()}
    current = {(r.plantId, r.periodMonth, r.metricCode): r for r in (await db.execute(select(M.EsgActivityRecord).where(
        M.EsgActivityRecord.partition == partition, M.EsgActivityRecord.periodMonth.in_(months), M.EsgActivityRecord.isCurrent.is_(True),
        M.EsgActivityRecord.metricCode.in_(FEED_CODES)))).scalars()}
    requests = {x.oldRecordId: x for x in (await db.execute(select(M.EsgRestatement).where(
        M.EsgRestatement.partition == partition, M.EsgRestatement.status == "REQUESTED", M.EsgRestatement.origin == "safeops360",
        M.EsgRestatement.periodMonth.in_(months)))).scalars()}
    names: dict[str, str] = {}
    out: list[dict] = []
    filed: list[tuple[M.EsgActivityRecord, M.EsgDataTask, bool, dict]] = []
    for mm in data.get("months", []):
        month = date.fromisoformat(mm["month"] + "-01")
        if month not in window:
            continue
        period = periods.get(month)
        for site_data in mm["sites"]:
            code = site_data["siteCode"]
            plant = by_code.get(code)
            base = {"site": code, "month": mm["month"]}
            if plant is None:
                out.append({**base, "outcome": "rejected", "code": "UNKNOWN_SITE",
                            "message": f"SafeOps360 site {code} is not a site of this company in the portal."})
                continue
            if period is None:
                out.append({**base, "outcome": "skipped", "code": "NO_PERIOD", "message": f"{month:%b %Y} is not a reporting month."})
                continue
            approved = site_data.get("approved")
            payload_hash = _payload_hash(site_data)
            locked = period.status in (M.PERIOD_LOCKED, M.PERIOD_RESTATED)
            ev: M.EsgEvidence | None = None
            group = f"{s.id}:{plant}:{mm['month']}"
            for metric in FEED_CODES:
                meta = METRIC_BY_CODE[metric]
                v = float(site_data["figures"].get(metric, 0.0))
                o = {**base, "metric": metric, "value": v}
                rec = current.get((plant, month, metric))
                approved_same = bool(approved) and _same((approved.get("figures") or {}).get(metric), v)
                detail = _detail(link, code, month, site_data, metric, s.id)
                if locked:
                    x = requests.get(rec.id) if rec else None
                    if rec is None:
                        out.append({**o, "outcome": "skipped", "code": "LOCKED_NO_ENTRY",
                                    "message": f"{month:%b %Y} is locked and has no {meta['name'].lower()} for {code}; "
                                               "an administrator loads a first figure for a closed month."})
                        continue
                    if _same(rec.normalisedValue, v):
                        if x is not None:  # SafeOps360 went back to the recorded figure
                            await _withdraw(db, partition, x, "SafeOps360 gives the recorded figure again.")
                        out.append({**o, "outcome": "unchanged"})
                        continue
                    if x is not None and _same(x.newValue, v):
                        out.append({**o, "outcome": "unchanged", "message": "A restatement for this figure is already waiting."})
                        continue
                    if x is not None:
                        await _withdraw(db, partition, x, "SafeOps360 changed the figure again; a new request replaces this one.")
                    ev = ev or await _evidence(db, partition, plant, code, month, site_data, link.tenantRef, now)
                    x = await _request(db, partition, link, rec, v, meta, detail, payload_hash, ev, group, now, code, month)
                    out.append({**o, "outcome": "restatement", "restatementId": x.id, "before": rec.normalisedValue,
                                "message": f"{month:%b %Y} is locked: a restatement from {num(rec.normalisedValue, 3)} to {num(v, 3)} "
                                           f"{meta['unit']} waits for approval."})
                    continue
                t = tasks.get((plant, month, metric))
                if rec is not None and _same(rec.normalisedValue, v):
                    if (rec.status == M.REC_SUBMITTED and rec.makerId == MAKER and approved_same and link.autoApprove
                            and t is not None and t.currentRecordId == rec.id):
                        filed.append((rec, t, True, {**o, "waiting": True}))  # already in review: approve it now if it is clean
                    else:
                        out.append({**o, "outcome": "unchanged"})
                    continue
                if rec is not None and rec.status in (M.REC_SUBMITTED, M.REC_RETURNED) and rec.makerId != MAKER:
                    if rec.makerId not in names:
                        u = await db.get(User, rec.makerId)
                        names[rec.makerId] = u.name if u else "someone else"
                    out.append({**o, "outcome": "rejected", "code": "ENTERED_BY_PERSON",
                                "message": f"{code} {meta['name']} for {month:%b %Y} was entered by {names[rec.makerId]} and waits for review; "
                                           "the feed does not overwrite a person's entry."})
                    continue
                ev = ev or await _evidence(db, partition, plant, code, month, site_data, link.tenantRef, now)
                if t is None:
                    t = M.EsgDataTask(partition=partition, plantId=plant, periodId=period.id, periodMonth=month, metricCode=metric,
                                      assigneeId=None, checkerId=await _sibling_checker(db, partition, plant),
                                      dueDate=_next_month(month) + timedelta(days=6), status=M.TASK_OPEN)
                    db.add(t)
                    await db.flush()
                    tasks[(plant, month, metric)] = t
                new = M.EsgActivityRecord(
                    partition=partition, plantId=plant, periodId=period.id, periodMonth=month, metricCode=metric, value=v, unit=meta["unit"],
                    normalisedValue=v, normalisedUnit=meta["unit"], sourceType="SAFEOPS360",
                    sourceRef=f"safeops360:{link.tenantRef}:{code}:{mm['month']}", makerId=MAKER, status=M.REC_SUBMITTED, aiAssisted=False,
                    evidenceIds=[ev.id], comment=_comment(detail, approved_same), taskId=t.id, version=(rec.version + 1) if rec else 1,
                    supersedesId=rec.id if rec else None, isCurrent=True, createdAt=now, submittedAt=now, origin="safeops360",
                    ingestedById=MAKER, ingestedAt=now, rawPayloadHash=payload_hash, sourceDetailJson=detail)
                if rec is not None:
                    rec.isCurrent = False
                    if rec.status in (M.REC_SUBMITTED, M.REC_RETURNED):
                        rec.status = M.REC_SUPERSEDED
                db.add(new)
                await db.flush()
                db.add(M.EsgEvidenceLink(evidenceId=ev.id, recordId=new.id))
                t.status, t.currentRecordId, t.draftValue, t.draftUnit = M.TASK_SUBMITTED, new.id, v, meta["unit"]
                current[(plant, month, metric)] = new
                await audit(db, partition, None, "RECORD_SUBMIT", "EsgActivityRecord", new.id,
                            {"taskId": t.id, "value": v, "unit": meta["unit"], "origin": "safeops360", "syncId": s.id,
                             "incidents": [i["ref"] for i in detail["incidents"]], "previous": rec.normalisedValue if rec else None},
                            actor_label="SafeOps360 feed")
                filed.append((new, t, approved_same and link.autoApprove, {**o, "before": rec.normalisedValue if rec else None,
                                                                         "recordId": new.id, "updated": rec is not None}))
    await db.flush()
    found = await quality.score_records(db, partition, [r for r, _, _, _ in filed if r.status == M.REC_SUBMITTED]) \
        if (await load_flags(db, partition)).get("ff_anomaly") else {}
    for rec, t, rule_ok, o in filed:
        flags = found.get(rec.id, [])
        waiting = o.pop("waiting", False)
        if rule_ok and not flags:
            await _approve_by_rule(db, partition, rec, t, now)
            out.append({**o, "outcome": "auto-approved", "recordId": rec.id,
                        "message": "Unchanged from the figure SafeOps360 approved: approved by rule."})
        elif waiting:
            out.append({**o, "outcome": "unchanged", "recordId": rec.id,
                        "flags": [f.rule for f in flags], "message": "Still waits for review: flags to look at."})
        else:
            why = ("flags to look at" if flags else "not approved in SafeOps360 yet" if not (rec.sourceDetailJson or {}).get("approvedInSafeOps360")
                   else "changed since SafeOps360 approved it" if rule_ok is False and (rec.sourceDetailJson or {}).get("approvedInSafeOps360")
                   else "waits for review")
            out.append({**o, "outcome": "updated" if o.get("updated") else "submitted", "recordId": rec.id, "flags": [f.rule for f in flags],
                        "message": f"Sent for review: {why}."})
    return out


def _comment(detail: dict, approved_same: bool) -> str:
    n = len(detail["incidents"])
    inc = f" from {n} incident{'s' if n != 1 else ''}" if n else ""
    state = ("SafeOps360 approved this figure" if approved_same else
             "SafeOps360 has changed this figure since it approved the month" if detail["approvedInSafeOps360"] else
             "SafeOps360 has not approved this month yet")
    return f"From SafeOps360{inc}. {state}."


async def _approve_by_rule(db: AsyncSession, partition: str, rec: M.EsgActivityRecord, t: M.EsgDataTask, now: datetime) -> None:
    at = (rec.sourceDetailJson or {}).get("approvedAt")
    rec.status, rec.checkerId, rec.reviewedAt = M.REC_APPROVED, RULE, now
    rec.approvalReasonCode = "SAFEOPS360_APPROVED"
    rec.approvalJustification = f"Unchanged from the figure SafeOps360 approved{(' on ' + at[:10]) if at else ''}."
    rec.reviewComment = "Approved by rule: unchanged from the SafeOps360 approved state."
    t.status, t.lastComment = M.TASK_APPROVED, rec.reviewComment
    await audit(db, partition, None, "RECORD_AUTO_APPROVE", "EsgActivityRecord", rec.id,
                {"taskId": t.id, "rule": "SAFEOPS360_UNCHANGED", "approvedInSafeOps360At": at},
                actor_label=RULE_LABEL, before={"status": M.REC_SUBMITTED}, after={"status": M.REC_APPROVED},
                reason=rec.approvalJustification)


async def _request(db: AsyncSession, partition: str, link: EsgSafeOpsLink, rec: M.EsgActivityRecord, v: float, meta: dict, detail: dict,
                   payload_hash: str, ev: M.EsgEvidence, group: str, now: datetime, site: str, month: date) -> M.EsgRestatement:
    """A changed figure for a locked month: a submitted entry, not current yet, and the request to restate with it."""
    refs = ", ".join(i["ref"] for i in detail["incidents"]) or "no incidents"
    reason = (f"SafeOps360 changed {meta['name'].lower()} at {site} for {month:%B %Y} from {num(rec.normalisedValue, 3)} to {num(v, 3)} "
              f"{meta['unit']} after the month was locked (incidents: {refs}).")
    x = M.EsgRestatement(partition=partition, periodId=rec.periodId, periodMonth=rec.periodMonth, plantId=rec.plantId, metricCode=rec.metricCode,
                         oldRecordId=rec.id, newValue=v, newUnit=meta["unit"], reason=reason, requestedById=MAKER, approverId=None,
                         status="REQUESTED", origin="safeops360", sourceRef=f"safeops360:{link.tenantRef}:{site}:{month:%Y-%m}",
                         sourceDetailJson=detail, rawPayloadHash=payload_hash, groupKey=group)
    db.add(x)
    await db.flush()
    new = M.EsgActivityRecord(
        partition=partition, plantId=rec.plantId, periodId=rec.periodId, periodMonth=rec.periodMonth, metricCode=rec.metricCode, value=v,
        unit=meta["unit"], normalisedValue=v, normalisedUnit=meta["unit"], sourceType="SAFEOPS360", sourceRef=x.sourceRef, makerId=MAKER,
        status=M.REC_SUBMITTED, aiAssisted=False, evidenceIds=[ev.id], comment=f"Restatement requested by SafeOps360: {reason}",
        taskId=rec.taskId, version=rec.version + 1, supersedesId=rec.id, isCurrent=False, restatementId=x.id, createdAt=now, submittedAt=now,
        origin="safeops360", ingestedById=MAKER, ingestedAt=now, rawPayloadHash=payload_hash, sourceDetailJson=detail)
    db.add(new)
    await db.flush()
    db.add(M.EsgEvidenceLink(evidenceId=ev.id, recordId=new.id))
    x.newRecordId = new.id
    await audit(db, partition, None, "RESTATEMENT_REQUEST", "EsgRestatement", x.id,
                {"recordId": rec.id, "newRecordId": new.id, "newValue": v, "unit": meta["unit"], "group": group,
                 "incidents": [i["ref"] for i in detail["incidents"]]},
                actor_label="SafeOps360 sync", before={"value": rec.normalisedValue}, after={"value": v}, reason=reason)
    return x


async def _withdraw(db: AsyncSession, partition: str, x: M.EsgRestatement, why: str) -> None:
    x.status, x.decidedAt, x.decisionNote = WITHDRAWN, _now(), why
    if x.newRecordId:
        r = await db.get(M.EsgActivityRecord, x.newRecordId)
        if r is not None and not r.isCurrent:
            r.status = M.REC_SUPERSEDED
    await audit(db, partition, None, "RESTATEMENT_WITHDRAW", "EsgRestatement", x.id, {"why": why}, actor_label="SafeOps360 sync",
                before={"status": "REQUESTED"}, after={"status": WITHDRAWN})


# ── schedule ────────────────────────────────────────────────────────────────
@jobs.job("safeops360.tick", cron="*/30 * * * *", retries=1)
async def tick(db: AsyncSession, now: datetime, payload: dict) -> dict:
    """Sync every company whose SafeOps360 schedule has come round since its last sync."""
    due_now = [(ln.partition, due) for ln in (await db.execute(select(EsgSafeOpsLink).where(
        EsgSafeOpsLink.enabled.is_(True), EsgSafeOpsLink.schedule.is_not(None)))).scalars()
        if (due := jobs.last_due(ln.schedule, now, look_back=timedelta(days=1))) is not None
        and not (ln.lastScheduledAt and due <= ln.lastScheduledAt)]
    done, skipped = [], []
    for partition, due in due_now:
        with tenant(db, partition):
            if not (await load_flags(db, partition)).get("ff_social"):
                continue
            try:
                (await get_link(db, partition)).lastScheduledAt = due
                s = await sync(db, partition, trigger="SCHEDULE", now=now)
                done.append({"partition": partition, "syncId": s.id, "status": s.status})
            except SyncError as e:
                skipped.append({"partition": partition, "reason": str(e)})
            except Exception as e:  # noqa: BLE001 - one company's failure does not stop the others'
                await db.rollback()
                log.exception("SafeOps360 sync failed for %s", partition)
                skipped.append({"partition": partition, "reason": f"failed: {type(e).__name__}"})
                continue
            await db.commit()
    return {"synced": done, "skipped": skipped}
