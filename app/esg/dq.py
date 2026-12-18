"""Deterministic data-quality rule engine.

Each rule: code, severity (INFO / WARN / BLOCKER), message template, and the
ledger records it points at. Issues are fingerprinted (rule + site + month +
metric + qualifier) so re-running is idempotent: an existing issue keeps its
status and resolution; an OPEN issue whose condition no longer holds is closed
automatically as AUTO_CLEARED (e.g. after the value is corrected).

A period cannot be LOCKED while any OPEN BLOCKER issue exists for that month.
"""

from __future__ import annotations

import statistics
from collections import defaultdict
from datetime import date, datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .access import fy_bounds, fy_of
from .calc import FSet, load_sets, resolve_set
from .catalog import METRIC_BY_CODE
from .flags import load_flags
from .formatting import month, num
from .models import (
    DQ_OPEN,
    DQ_RESOLVED,
    REC_APPROVED,
    REC_SUBMITTED,
    SEV_BLOCKER,
    SEV_INFO,
    SEV_WARN,
    EsgActivityRecord,
    EsgDataQualityIssue,
    EsgDataTask,
    EsgEvidence,
    EsgEvidenceLink,
    EsgRestatement,
    EsgSiteProfile,
    SupplierQuestionnaire,
    SupplierResponse,
    ValueChainPartner,
)

RULES = {
    "DQ.COMPLETENESS": (SEV_BLOCKER, "Completeness", "{metric} has not been reported for {site}, {month}."),
    "DQ.UNIT_SCALE": (SEV_BLOCKER, "Unit-scale anomaly", "{metric} at {site}, {month} is {ratio}× its trailing 3-month median — likely a unit-scale error (×10 / ×1000)."),
    "DQ.VARIANCE": (SEV_WARN, "Variance vs trailing 3 months and same month last year", "{metric} at {site}, {month} differs {pct}% from its trailing 3-month average and {ly} from the same month last year."),
    "DQ.DUPLICATE_EVIDENCE": (SEV_BLOCKER, "Duplicate evidence", "The same file ({name}) was uploaded {n} times (SHA-256 {sha}…) and is linked to more than one submission."),
    "DQ.DIESEL_DG_HOURS": (SEV_BLOCKER, "Cross-metric: diesel vs DG run-hours", "{site}, {month}: {diesel} L of DG diesel reported with zero DG run-hours."),
    "DQ.WATER_BALANCE": (SEV_WARN, "Cross-metric: water balance", "{site}, {month}: discharge ({discharge} kL) exceeds withdrawal + ZLD recovery ({available} kL)."),
    "DQ.NEGATIVE": (SEV_BLOCKER, "Impossible value", "{metric} at {site}, {month} is negative ({value})."),
    "DQ.FACTOR_DRIFT": (SEV_WARN, "Factor-version drift", "{fy} is calculated with {n} factor-set versions ({versions}); figures before and after {switch} use different factors — recalculation diff available."),
    "DQ.RESTATEMENT": (SEV_INFO, "Restated locked period", "{metric} at {site}, {month} was restated after lock: {reason} (approved by {approver})."),
    "DQ.SUPPLIER_CONTRADICTION": (SEV_WARN, "Supplier answer contradicts audit", "{partner}: questionnaire answer to {question} contradicts the site audit finding — {note}"),
    "DQ.DENOMINATOR_MISSING": (SEV_BLOCKER, "Denominator missing", "Manhours not reported for {site}, {month}: LTIFR cannot be computed for this month (it is not shown as 0)."),
    "DQ.SAFEOPS360_UNAVAILABLE": (SEV_BLOCKER, "SafeOps360 unavailable",
                                  "SafeOps360 could not be reached for {month} (last tried {at}): the safety figures are not confirmed. "
                                  "Sync again before closing the month — the last figures received are not used as if they were current."),
    "DQ.EVIDENCE_MISSING": (SEV_BLOCKER, "Bill missing",
                            "{metric} at {site}, {month} has no bill or source document attached. A value that needs a bill cannot be locked without one."),
    "DQ.WASTE_BALANCE": (SEV_WARN, "Cross-metric: waste balance",
                         "{site}, {month}: {gap} t of {generated} t of waste generated is neither recovered nor disposed ({pct}%)."),
    "DQ.AI_LOW_CONFIDENCE": (SEV_WARN, "Low-confidence AI extraction", "{metric} at {site}, {month}: AI-extracted field '{field}' has confidence {conf} and was not corrected by a person."),
}


# Checks on a single entry. With anomaly checks on, each entry is scored in the
# review queue instead (app.esg.quality), so these stop raising issues here and
# their open issues close as MOVED: one place for a reviewer to look. That holds only
# for values the queue sees: one still waiting for review, or one it has flagged. A
# value approved before the checks were switched on is never scored there, so its
# issue stays here rather than closing unseen.
ENTRY_RULES = {"DQ.UNIT_SCALE", "DQ.VARIANCE", "DQ.DUPLICATE_EVIDENCE", "DQ.NEGATIVE", "DQ.AI_LOW_CONFIDENCE"}
MOVED = "MOVED"


def _m(d: date) -> str:
    return month(d)


def _shift(d: date, months: int) -> date:
    y, m = divmod(d.year * 12 + d.month - 1 + months, 12)
    return date(y, m + 1, 1)


def evidence_metrics() -> list[str]:
    """Metrics whose every value needs a bill or source document."""
    return [c for c, m in METRIC_BY_CODE.items() if m.get("evidenceRequired")]


async def missing_evidence(db: AsyncSession, partition: str, months: list[date]) -> list[EsgActivityRecord]:
    """Current values (waiting for review or approved) of metrics that need a bill, with no file attached."""
    if not months:
        return []
    linked = select(EsgEvidenceLink.recordId).join(EsgEvidence, EsgEvidence.id == EsgEvidenceLink.evidenceId).where(
        EsgEvidence.partition == partition, EsgEvidence.deletedAt.is_(None))
    return list((await db.execute(select(EsgActivityRecord).where(
        EsgActivityRecord.partition == partition, EsgActivityRecord.isCurrent.is_(True),
        EsgActivityRecord.status.in_([REC_SUBMITTED, REC_APPROVED]), EsgActivityRecord.periodMonth.in_(months),
        EsgActivityRecord.metricCode.in_(evidence_metrics()), EsgActivityRecord.id.not_in(linked),
    ))).scalars().all())


# Waste generated vs what happened to it. Small differences are stock carried to the next month.
WASTE_GENERATED = ("WASTE_FABRIC_T", "WASTE_PACKAGING_T", "WASTE_ETP_SLUDGE_T", "WASTE_EWASTE_T", "WASTE_HAZARDOUS_T")
WASTE_RECOVERED = ("WASTE_RECYCLED_T", "WASTE_COPROCESSED_T")
WASTE_DISPOSED = ("WASTE_LANDFILL_T", "WASTE_INCINERATED_T")
WASTE_TOLERANCE = 0.05


def waste_codes() -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """Generated, recovered and disposed metric codes, including any added to the catalogue later."""
    from .catalog import WASTE_ROLES

    gen = tuple(c for c, (role, _k) in WASTE_ROLES.items() if role == "GENERATED") or WASTE_GENERATED
    rec = tuple(c for c, (role, _k) in WASTE_ROLES.items() if role == "RECOVERED") or WASTE_RECOVERED
    dis = tuple(c for c, (role, _k) in WASTE_ROLES.items() if role == "DISPOSED") or WASTE_DISPOSED
    return gen, rec, dis


async def run_dq(db: AsyncSession, partition: str, months: list[date], site_names: dict[str, str]) -> dict:
    months = sorted(set(months))
    found: dict[str, dict] = {}
    moved = ENTRY_RULES if (await load_flags(db, partition)).get("ff_anomaly") else set()
    queued: set[str] = set()  # values the review queue sees: filled once the records are loaded

    def add(rule: str, *, plant_id=None, period=None, metric_code=None, records=None, qual="", detail=None, **fmt):
        if rule in moved and (not records or queued & set(records)):
            return
        plant, month = plant_id, period
        sev, _title, tpl = RULES[rule]
        fp = f"{partition}|{rule}|{plant}|{month}|{metric_code}|{qual}"
        found[fp] = dict(ruleCode=rule, severity=sev, plantId=plant, periodMonth=month, metricCode=metric_code,
                         recordIds=records or [], message=tpl.format(**fmt), detailJson=detail)

    lo = _shift(min(months), -12)
    recs = (await db.execute(select(EsgActivityRecord).where(
        EsgActivityRecord.partition == partition, EsgActivityRecord.isCurrent.is_(True),
        EsgActivityRecord.status.in_([REC_SUBMITTED, REC_APPROVED]),
        EsgActivityRecord.periodMonth >= lo, EsgActivityRecord.periodMonth <= max(months),
    ))).scalars().all()
    if moved:
        from .models_quality import EsgEntryAnomaly

        queued |= {r.id for r in recs if r.status == REC_SUBMITTED}
        queued |= set((await db.execute(select(EsgEntryAnomaly.recordId).where(
            EsgEntryAnomaly.partition == partition, EsgEntryAnomaly.periodMonth >= lo))).scalars())
    by: dict[tuple[str, str], dict[date, EsgActivityRecord]] = defaultdict(dict)
    by_sm: dict[tuple[str, date], dict[str, EsgActivityRecord]] = defaultdict(dict)
    for r in recs:
        by[(r.plantId, r.metricCode)][r.periodMonth] = r
        by_sm[(r.plantId, r.periodMonth)][r.metricCode] = r

    def mname(code):
        return METRIC_BY_CODE.get(code, {}).get("name", code)

    def site(p):
        return site_names.get(p, p)

    from .models import PERIOD_OPEN, EsgReportingPeriod

    closing = {p.periodMonth for p in (await db.execute(select(EsgReportingPeriod).where(
        EsgReportingPeriod.partition == partition, EsgReportingPeriod.periodMonth.in_(months),
        EsgReportingPeriod.status != PERIOD_OPEN))).scalars()}
    # completeness — every task in a closing month with no current record
    tasks = (await db.execute(select(EsgDataTask).where(
        EsgDataTask.partition == partition, EsgDataTask.periodMonth.in_(months)
    ))).scalars().all()
    for t in tasks:
        if t.periodMonth not in closing:
            continue
        if (t.plantId, t.periodMonth) in by_sm and t.metricCode in by_sm[(t.plantId, t.periodMonth)]:
            continue
        add("DQ.COMPLETENESS", plant_id=t.plantId, period=t.periodMonth, metric_code=t.metricCode,
            **{"metric": mname(t.metricCode), "site": site(t.plantId), "month": _m(t.periodMonth)})

    # per-record rules
    for (plant, metric), series in by.items():
        meta = METRIC_BY_CODE.get(metric, {})
        for m in months:
            r = series.get(m)
            if r is None:
                continue
            fmt = {"metric": mname(metric), "site": site(plant), "month": _m(m)}
            v = r.normalisedValue
            if v < 0 and not meta.get("allowNegative"):
                add("DQ.NEGATIVE", plant_id=plant, period=m, metric_code=metric, records=[r.id], value=v, **fmt)
                continue
            if meta.get("frequency") != "MONTHLY" or meta.get("unit") == "count":
                continue  # small integer counts (injuries, near misses) are not variance-tested
            trail = [series[_shift(m, -k)].normalisedValue for k in (1, 2, 3) if _shift(m, -k) in series]
            ly_rec = series.get(_shift(m, -12))
            ly_ratio = (v / ly_rec.normalisedValue) if (ly_rec and ly_rec.normalisedValue > 0 and v > 0) else None
            scale_hit = False
            if len(trail) >= 2:
                med = statistics.median(trail)
                if med > 0 and v > 0:
                    ratio = v / med
                    # seasonality-aware: the same month last year must disagree too (when it exists)
                    ly_ok = ly_ratio is None or ly_ratio >= 8 or ly_ratio <= 1 / 8
                    if (ratio >= 8 or ratio <= 1 / 8) and ly_ok:
                        scale_hit = True
                        add("DQ.UNIT_SCALE", plant_id=plant, period=m, metric_code=metric, records=[r.id],
                            detail={"value": v, "trailingMedian": med, "ratio": round(ratio, 4)},
                            ratio=(f"{ratio:.1f}" if ratio >= 1 else f"{ratio:.4f}"), **fmt)
                avg = sum(trail) / len(trail)
                ly = series.get(_shift(m, -12))
                ly_dev = (v - ly.normalisedValue) / ly.normalisedValue if ly and ly.normalisedValue > 0 else None
                # seasonality-aware: flag only when the value departs from BOTH baselines
                if not scale_hit and avg > 0 and abs(v - avg) / avg > 0.5 and (ly_dev is None or abs(ly_dev) > 0.5):
                    add("DQ.VARIANCE", plant_id=plant, period=m, metric_code=metric, records=[r.id] + ([ly.id] if ly else []),
                        pct=f"{(v - avg) * 100 / avg:+.0f}", ly=(f"{ly_dev * 100:+.0f}%" if ly_dev is not None else "n/a (no prior year)"), **fmt)
            if r.aiAssisted and r.aiFieldsJson:
                for fname, info in (r.aiFieldsJson.get("fields") or {}).items():
                    if (info.get("confidence") or 1) < 0.7 and not info.get("corrected"):
                        add("DQ.AI_LOW_CONFIDENCE", plant_id=plant, period=m, metric_code=metric, records=[r.id], qual=fname,
                            field=fname, conf=f"{info.get('confidence'):.2f}", **fmt)

    # cross-metric
    profiles = {p.plantId: p for p in (await db.execute(select(EsgSiteProfile).where(EsgSiteProfile.partition == partition))).scalars()}
    for (plant, m), b in by_sm.items():
        if m not in months:
            continue
        fmt = {"site": site(plant), "month": _m(m)}
        d, h = b.get("DG_DIESEL_L"), b.get("DG_RUN_HOURS")
        if d and d.normalisedValue > 0 and h is not None and h.normalisedValue == 0:
            add("DQ.DIESEL_DG_HOURS", plant_id=plant, period=m, metric_code="DG_DIESEL_L", records=[d.id, h.id],
                diesel=num(d.normalisedValue, 0), **fmt)
        wd = sum(b[x].normalisedValue for x in ("WATER_BOREWELL_KL", "WATER_MUNICIPAL_KL", "WATER_TANKER_KL", "WATER_RAINWATER_KL") if x in b)
        rec = b["WATER_ZLD_RECOVERED_KL"].normalisedValue if "WATER_ZLD_RECOVERED_KL" in b else 0
        dis = b.get("WATER_DISCHARGE_KL")
        if dis and wd > 0 and dis.normalisedValue > wd + rec:
            add("DQ.WATER_BALANCE", plant_id=plant, period=m, metric_code="WATER_DISCHARGE_KL",
                records=[dis.id] + [b[x].id for x in ("WATER_BOREWELL_KL", "WATER_MUNICIPAL_KL", "WATER_TANKER_KL", "WATER_RAINWATER_KL") if x in b],
                discharge=num(dis.normalisedValue, 0), available=num(wd + rec, 0), **fmt)
        gen_c, rec_c, dis_c = waste_codes()
        generated = sum(b[x].normalisedValue for x in gen_c if x in b)
        handled = sum(b[x].normalisedValue for x in rec_c + dis_c if x in b)
        if generated > 0 and generated - handled > generated * WASTE_TOLERANCE:
            gap = generated - handled
            add("DQ.WASTE_BALANCE", plant_id=plant, period=m, metric_code=None,
                records=[b[x].id for x in gen_c + rec_c + dis_c if x in b],
                gap=num(gap, 1), generated=num(generated, 1), pct=f"{gap * 100 / generated:.0f}", **fmt)
        prof = profiles.get(plant)
        if m in closing and prof and prof.siteType == "MANUFACTURING" and "MANHOURS_H" not in b and any(k.startswith("ELEC_") for k in b):
            add("DQ.DENOMINATOR_MISSING", plant_id=plant, period=m, metric_code="MANHOURS_H", **fmt)

    # a value that needs a bill, without one, cannot be locked
    for r in await missing_evidence(db, partition, sorted(closing)):
        add("DQ.EVIDENCE_MISSING", plant_id=r.plantId, period=r.periodMonth, metric_code=r.metricCode, records=[r.id],
            **{"metric": mname(r.metricCode), "site": site(r.plantId), "month": _m(r.periodMonth)})

    # duplicate evidence (hash) — only among evidence linked to records in scope
    ev = (await db.execute(select(EsgEvidence).where(EsgEvidence.partition == partition, EsgEvidence.deletedAt.is_(None)))).scalars().all()
    by_hash: dict[str, list[EsgEvidence]] = defaultdict(list)
    for e in ev:
        by_hash[e.sha256].append(e)
    for sha, items in by_hash.items():
        if len(items) < 2:
            continue
        links = (await db.execute(select(EsgEvidenceLink.recordId).where(EsgEvidenceLink.evidenceId.in_([i.id for i in items])))).scalars().all()
        rec_rows = [r for r in recs if r.id in set(links)]
        in_scope = [r for r in rec_rows if r.periodMonth in months]
        if not in_scope:
            continue
        r0 = in_scope[0]
        add("DQ.DUPLICATE_EVIDENCE", plant_id=r0.plantId, period=r0.periodMonth, metric_code=r0.metricCode, records=[r.id for r in rec_rows],
            qual=sha, detail={"evidenceIds": [i.id for i in items]}, name=items[0].originalName, n=len(items), sha=sha[:12])

    # factor drift per FY touched
    sets = await load_sets(db, partition)
    for fy in sorted({fy_of(m) for m in months}):
        a, b2 = fy_bounds(fy)
        used: dict[str, tuple[FSet, date]] = {}
        cur = a
        while cur <= b2:
            s = resolve_set(sets, cur)
            if s and s.id not in used:
                used[s.id] = (s, cur)
            cur = _shift(cur, 1)
        if len(used) > 1:
            vs = sorted(used.values(), key=lambda x: x[1])
            add("DQ.FACTOR_DRIFT", period=None, qual=fy, detail={"sets": [s.id for s, _ in vs]},
                fy=fy, n=len(vs), versions=", ".join(f"{s.code} v{s.version}" for s, _ in vs), switch=_m(vs[1][1]))

    # restatements
    rs = (await db.execute(select(EsgRestatement).where(EsgRestatement.partition == partition, EsgRestatement.status == "APPROVED"))).scalars().all()
    from app.models.user import User

    approver_names = {u: n for u, n in (await db.execute(select(User.id, User.name).where(User.id.in_([x.approverId for x in rs] or ["-"])))).all()}
    for x in rs:
        if x.periodMonth not in months and fy_of(x.periodMonth) not in {fy_of(m) for m in months}:
            continue
        add("DQ.RESTATEMENT", plant_id=x.plantId, period=x.periodMonth, metric_code=x.metricCode, records=[x.oldRecordId, x.newRecordId or ""],
            qual=x.id, **{"metric": mname(x.metricCode), "site": site(x.plantId), "month": _m(x.periodMonth),
                                       "reason": x.reason, "approver": approver_names.get(x.approverId, x.approverId)})

    # supplier contradictions
    rows = (await db.execute(
        select(SupplierResponse, SupplierQuestionnaire, ValueChainPartner)
        .join(SupplierQuestionnaire, SupplierQuestionnaire.id == SupplierResponse.questionnaireId)
        .join(ValueChainPartner, ValueChainPartner.id == SupplierQuestionnaire.partnerId)
        .where(SupplierQuestionnaire.partition == partition, SupplierResponse.contradictsAudit.is_(True))
    )).all()
    for resp, q, p in rows:
        add("DQ.SUPPLIER_CONTRADICTION", qual=resp.id, detail={"partnerId": p.id, "questionnaireId": q.id},
            partner=p.name, question=resp.questionCode, note=resp.contradictionNote or "")

    # SafeOps360: a month whose last attempt to reach it failed is not closed on figures it could not confirm
    from .formatting import stamp
    from .models_social import MONTH_UNAVAILABLE, EsgSafeOpsMonth

    for sm in (await db.execute(select(EsgSafeOpsMonth).where(
            EsgSafeOpsMonth.partition == partition, EsgSafeOpsMonth.periodMonth.in_(months),
            EsgSafeOpsMonth.status == MONTH_UNAVAILABLE))).scalars():
        add("DQ.SAFEOPS360_UNAVAILABLE", period=sm.periodMonth, detail={"error": sm.error, "syncId": sm.lastSyncId},
            month=_m(sm.periodMonth), at=stamp(sm.lastAttemptAt) if sm.lastAttemptAt else "never")

    # upsert
    existing = {i.fingerprint: i for i in (await db.execute(select(EsgDataQualityIssue).where(
        EsgDataQualityIssue.partition == partition
    ))).scalars()}
    now = datetime.now(timezone.utc)
    created = cleared = 0
    for fp, data in found.items():
        cur = existing.get(fp)
        if cur is None:
            db.add(EsgDataQualityIssue(partition=partition, fingerprint=fp, status=DQ_OPEN, **data))
            created += 1
        else:
            cur.message, cur.recordIds, cur.detailJson, cur.severity = data["message"], data["recordIds"], data["detailJson"], data["severity"]
            if cur.status == DQ_RESOLVED and cur.resolutionType in ("AUTO_CLEARED", MOVED):
                cur.status, cur.resolutionType, cur.resolution = DQ_OPEN, None, None
    scope_fy = {fy_of(m) for m in months}
    for fp, cur in existing.items():
        if fp in found or cur.status != DQ_OPEN:
            continue
        if cur.ruleCode in moved and (not cur.recordIds or queued & set(cur.recordIds)):
            cur.status, cur.resolutionType, cur.resolvedAt = DQ_RESOLVED, MOVED, now
            cur.resolution = "Now checked on each entry in the review queue."
            cleared += 1
            continue
        in_scope = (cur.periodMonth in months) if cur.periodMonth else (cur.ruleCode == "DQ.FACTOR_DRIFT" and fp.split("|")[-1] in scope_fy) or cur.ruleCode == "DQ.SUPPLIER_CONTRADICTION"
        if in_scope:
            cur.status, cur.resolutionType, cur.resolvedAt = DQ_RESOLVED, "AUTO_CLEARED", now
            cur.resolution = "Condition no longer present on re-run."
            cleared += 1
    await db.flush()
    return {"evaluated": len(found), "created": created, "autoCleared": cleared}
