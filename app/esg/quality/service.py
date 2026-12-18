"""Scoring entries: gather each entry's history, similar sites and evidence, run
the anomaly rules, and keep the findings in EsgEntryAnomaly.

Scoring happens when a value is submitted, again just before it is approved,
when thresholds change, and every night for values still waiting in open months.
Approved entries are not re-scored: the findings that were overridden stay as
the record of why they were approved.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timezone

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.plant import Plant

from .. import models as M
from ..catalog import METRIC_BY_CODE
from ..flags import load_flags
from ..formatting import month as month_label
from ..jobs import job
from ..models_quality import ANY, AN_OPEN, EsgEntryAnomaly, EsgQualityRule
from ..tenancy import tenant
from ..units import allowed_units
from .anomaly import BLOCK, DEFAULTS, PER_THOUSAND, RULES, Entry, Evidence, Finding, Thresholds, evaluate

_COUNT_UNITS = {"count", "nos", "pcs"}


def _shift(d: date, months: int) -> date:
    y, m = divmod(d.year * 12 + d.month - 1 + months, 12)
    return date(y, m + 1, 1)


# ── thresholds ──────────────────────────────────────────────────────────────
async def load_rules(db: AsyncSession, partition: str) -> list[EsgQualityRule]:
    return list((await db.execute(select(EsgQualityRule).where(EsgQualityRule.partition == partition))).scalars())


def effective(rows: list[EsgQualityRule], metric: str, site_type: str | None) -> Thresholds:
    """Defaults, then any-measure rows, then site-type rows, then measure rows, then measure + site type."""
    vals = dict(DEFAULTS.values)
    def rank(r: EsgQualityRule) -> int:
        return (r.metricCode != ANY) * 2 + (r.siteType != ANY)
    for r in sorted(rows, key=rank):
        if r.ruleCode not in RULES:
            continue
        if r.metricCode not in (ANY, metric) or r.siteType not in (ANY, site_type or ANY):
            continue
        en, sev, th = vals[r.ruleCode]
        vals[r.ruleCode] = (r.enabled, r.severity or sev, r.threshold if r.threshold is not None else th)
    return Thresholds(vals)


# ── inputs ──────────────────────────────────────────────────────────────────
def _where(sites: dict, r: M.EsgActivityRecord) -> str:
    name = METRIC_BY_CODE.get(r.metricCode, {}).get("name", r.metricCode)
    return f"{name} at {sites.get(r.plantId, r.plantId)}, {month_label(r.periodMonth)}"


def _bill_no(e: M.EsgEvidence) -> str | None:
    """The bill's own number, or failing that its consumer number and billing period together."""
    fields = (e.aiExtractionJson or {}).get("fields") or {}
    def val(k: str) -> str | None:
        v = (fields.get(k) or {}).get("value")
        return str(v).strip() if v not in (None, "") else None
    if b := val("billNo"):
        return f"bill {b}"
    c, per = val("consumerNo"), val("billingPeriod")
    return f"consumer {c}, {per}" if c and per else None


async def build_entries(db: AsyncSession, partition: str, records: list[M.EsgActivityRecord]) -> list[tuple[M.EsgActivityRecord, Entry]]:
    if not records:
        return []
    metrics = sorted({r.metricCode for r in records})
    lo, hi = _shift(min(r.periodMonth for r in records), -13), max(r.periodMonth for r in records)
    profiles = {p.plantId: p for p in (await db.execute(select(M.EsgSiteProfile).where(M.EsgSiteProfile.partition == partition))).scalars()}
    labels = {pid: name for pid, name in (await db.execute(select(Plant.id, Plant.name).join(
        M.EsgSiteProfile, M.EsgSiteProfile.plantId == Plant.id).where(M.EsgSiteProfile.partition == partition))).all()}

    ledger = (await db.execute(select(M.EsgActivityRecord.id, M.EsgActivityRecord.plantId, M.EsgActivityRecord.metricCode,
                                      M.EsgActivityRecord.periodMonth, M.EsgActivityRecord.normalisedValue).where(
        M.EsgActivityRecord.partition == partition, M.EsgActivityRecord.isCurrent.is_(True),
        M.EsgActivityRecord.status.in_([M.REC_APPROVED, M.REC_SUBMITTED]),
        M.EsgActivityRecord.metricCode.in_(metrics + ["PRODUCTION_PIECES"]),
        M.EsgActivityRecord.periodMonth >= lo, M.EsgActivityRecord.periodMonth <= hi))).all()
    series: dict[tuple[str, str], dict[date, float]] = defaultdict(dict)
    by_month: dict[tuple[str, date], dict[str, float]] = defaultdict(dict)
    for _id, plant, metric, m, v in ledger:
        series[(plant, metric)][m] = v
        by_month[(metric, m)][plant] = v

    # evidence on these records, and where else the same file or bill number is used
    ev_ids = sorted({e for r in records for e in (r.evidenceIds or [])})
    evid = {e.id: e for e in (await db.execute(select(M.EsgEvidence).where(M.EsgEvidence.id.in_(ev_ids or ["-"])))).scalars()}
    shas = {e.sha256 for e in evid.values()}
    bills = {b for e in evid.values() if (b := _bill_no(e))}
    used = select(M.EsgEvidence, M.EsgActivityRecord).join(
        M.EsgEvidenceLink, M.EsgEvidenceLink.evidenceId == M.EsgEvidence.id).join(
        M.EsgActivityRecord, M.EsgActivityRecord.id == M.EsgEvidenceLink.recordId).where(
        M.EsgEvidence.partition == partition, M.EsgEvidence.deletedAt.is_(None),
        M.EsgActivityRecord.partition == partition, M.EsgActivityRecord.isCurrent.is_(True),
        M.EsgActivityRecord.status.in_([M.REC_SUBMITTED, M.REC_APPROVED]))
    others = (await db.execute(used.where(M.EsgEvidence.sha256.in_(shas or ["-"])))).all()
    if bills:
        others += [(e, rec) for e, rec in (await db.execute(used.where(M.EsgEvidence.aiExtractionJson.is_not(None)))).all()
                   if _bill_no(e) in bills]

    out = []
    for r in records:
        meta = METRIC_BY_CODE.get(r.metricCode, {})
        unit = meta.get("unit", r.normalisedUnit)
        prof = profiles.get(r.plantId)
        stype = prof.siteType if prof else None
        hist = {m: v for m, v in series.get((r.plantId, r.metricCode), {}).items() if m < r.periodMonth}
        # similar sites in the same month, per piece produced when both have production figures
        same = [p for p, pr in profiles.items() if p != r.plantId and pr.siteType == stype]
        month_vals = by_month.get((r.metricCode, r.periodMonth), {})
        prod = by_month.get(("PRODUCTION_PIECES", r.periodMonth), {})
        own_prod = prod.get(r.plantId)
        per_piece = bool(own_prod) and r.metricCode != "PRODUCTION_PIECES"
        if per_piece:
            peers = [month_vals[p] * 1000 / prod[p] for p in same if p in month_vals and prod.get(p)]
            own = r.normalisedValue * 1000 / own_prod
        else:
            peers = [month_vals[p] for p in same if p in month_vals]
            own = None
        my_ev = [evid[i] for i in (r.evidenceIds or []) if i in evid]
        mine = {e.sha256 for e in my_ev} | {b for e in my_ev if (b := _bill_no(e))}
        elsewhere: dict[str, str] = {}
        for e, rec in others:
            if rec.id == r.id or (r.taskId is not None and rec.taskId == r.taskId):
                continue
            if rec.plantId == r.plantId and _doc_ids(rec) & _doc_ids(r):
                continue  # one bill split over months (or measures) of the same site is not evidence used twice
            if (r.origin not in ("manual", "ocr") and r.sourceRef and rec.sourceRef == r.sourceRef and rec.plantId == r.plantId
                    and rec.periodMonth == r.periodMonth):
                continue  # one feed extract of a site-month (SafeOps360) backs each of that site-month's figures
            for key in ({e.sha256} | ({b} if (b := _bill_no(e)) else set())) & mine:
                elsewhere.setdefault(key, _where(labels, rec))
        fields = ((r.aiFieldsJson or {}).get("fields") or {}) if r.aiAssisted or r.origin == "ocr" else {}
        out.append((r, Entry(
            metric_code=r.metricCode, metric_name=meta.get("name", r.metricCode), month=r.periodMonth,
            value=r.normalisedValue, canonical_unit=unit, entered_unit=r.unit,
            unit_family_ok=r.unit == unit or r.unit in allowed_units(unit),
            allow_negative=bool(meta.get("allowNegative")), evidence_required=bool(meta.get("evidenceRequired")),
            is_count=unit in _COUNT_UNITS, event_count=unit in _COUNT_UNITS and meta.get("category") == "SAFETY", site_type=stype, history=hist, peers=peers, own_per_unit=own,
            peer_basis=PER_THOUSAND if per_piece else "absolute",
            evidence=[Evidence(e.sha256, _bill_no(e)) for e in my_ev], evidence_elsewhere=elsewhere,
            ocr=bool(fields), ocr_fields={k: v for k, v in fields.items() if isinstance(v, dict)})))
    return out


def _doc_ids(r: M.EsgActivityRecord) -> set[str]:
    """The bills a record was read from (WS2A)."""
    return set((r.aiFieldsJson or {}).get("documentIds") or [])


# ── scoring ─────────────────────────────────────────────────────────────────
async def score_records(db: AsyncSession, partition: str, records: list[M.EsgActivityRecord],
                        now: datetime | None = None) -> dict[str, list[Finding]]:
    """Replace the open findings of these entries with a fresh evaluation."""
    now = now or datetime.now(timezone.utc)
    records = [r for r in records if r.partition == partition]
    if not records:
        return {}
    rows = await load_rules(db, partition)
    profiles = {p.plantId: p.siteType for p in (await db.execute(select(M.EsgSiteProfile).where(M.EsgSiteProfile.partition == partition))).scalars()}
    await db.execute(delete(EsgEntryAnomaly).where(EsgEntryAnomaly.partition == partition, EsgEntryAnomaly.status == AN_OPEN,
                                                   EsgEntryAnomaly.recordId.in_([r.id for r in records])))
    result: dict[str, list[Finding]] = {}
    for r, entry in await build_entries(db, partition, records):
        th = effective(rows, r.metricCode, profiles.get(r.plantId))
        found = evaluate(entry, th)
        result[r.id] = found
        for f in found:
            db.add(EsgEntryAnomaly(partition=partition, recordId=r.id, taskId=r.taskId, plantId=r.plantId, periodMonth=r.periodMonth,
                                   metricCode=r.metricCode, ruleCode=f.rule, severity=f.severity, observed=f.observed,
                                   expectedLow=f.expected_low, expectedHigh=f.expected_high, explanation=f.explanation,
                                   suggestionJson=f.suggestion, computedAt=now, rulesVersion=th.version(), status=AN_OPEN))
    await db.flush()
    return result


async def score_record(db: AsyncSession, partition: str, record: M.EsgActivityRecord, now: datetime | None = None) -> list[Finding]:
    if not (await load_flags(db, partition)).get("ff_anomaly"):
        return []
    return (await score_records(db, partition, [record], now)).get(record.id, [])


async def waiting_records(db: AsyncSession, partition: str, months: list[date] | None = None) -> list[M.EsgActivityRecord]:
    """Current submitted entries in months that are still open."""
    open_months = select(M.EsgReportingPeriod.periodMonth).where(
        M.EsgReportingPeriod.partition == partition, M.EsgReportingPeriod.status.in_([M.PERIOD_OPEN, M.PERIOD_IN_REVIEW]))
    q = select(M.EsgActivityRecord).where(M.EsgActivityRecord.partition == partition, M.EsgActivityRecord.isCurrent.is_(True),
                                          M.EsgActivityRecord.status == M.REC_SUBMITTED, M.EsgActivityRecord.periodMonth.in_(open_months))
    if months:
        q = q.where(M.EsgActivityRecord.periodMonth.in_(months))
    return list((await db.execute(q)).scalars())


async def rescore_waiting(db: AsyncSession, partition: str, months: list[date] | None = None, now: datetime | None = None) -> dict:
    recs = await waiting_records(db, partition, months)
    res = await score_records(db, partition, recs, now)
    return {"entries": len(recs), "blocking": sum(1 for f in res.values() if any(x.severity == BLOCK for x in f)),
            "warnings": sum(len([x for x in f if x.severity != BLOCK]) for f in res.values())}


@job("quality.rescore", cron="30 1 * * *")
async def nightly_rescore(db: AsyncSession, now: datetime, payload: dict) -> dict:
    """Re-score every waiting entry for every company with anomaly checks on, or one company when named."""
    parts = [payload["partition"]] if payload.get("partition") else [
        p for (p,) in (await db.execute(select(M.EsgTenantSetting.partition))).all()]
    done = {}
    for p in parts:
        with tenant(db, p):
            if (await load_flags(db, p)).get("ff_anomaly"):
                done[p] = (await rescore_waiting(db, p, now=now))["entries"]
                await db.commit()
    return {"companies": len(done), "entries": sum(done.values())}


# ── what blocks a month ─────────────────────────────────────────────────────
# A value returned to the plant still blocks its month: returning it corrects nothing. The block goes
# only when a corrected value replaces it (the returned record stops being current) or a checker
# approves it with a reason.
BLOCKING_STATES = (M.REC_SUBMITTED, M.REC_RETURNED)


async def open_blocks(db: AsyncSession, partition: str, month: date | None = None) -> dict[str, int]:
    """Values waiting for review or returned for correction that carry an unresolved blocking flag, per site.
    A value with two blocking flags counts once. Empty when anomaly checks are off."""
    if not (await load_flags(db, partition)).get("ff_anomaly"):
        return {}
    q = select(EsgEntryAnomaly.plantId, func.count(func.distinct(EsgEntryAnomaly.recordId))).join(M.EsgActivityRecord, M.EsgActivityRecord.id == EsgEntryAnomaly.recordId).where(
        EsgEntryAnomaly.partition == partition, EsgEntryAnomaly.status == AN_OPEN, EsgEntryAnomaly.severity == BLOCK,
        M.EsgActivityRecord.isCurrent.is_(True), M.EsgActivityRecord.status.in_(BLOCKING_STATES))
    if month is not None:
        q = q.where(EsgEntryAnomaly.periodMonth == month)
    return dict((await db.execute(q.group_by(EsgEntryAnomaly.plantId))).all())


async def open_blocks_by_month(db: AsyncSession, partition: str) -> dict[date, int]:
    if not (await load_flags(db, partition)).get("ff_anomaly"):
        return {}
    q = select(EsgEntryAnomaly.periodMonth, func.count(func.distinct(EsgEntryAnomaly.recordId))).join(M.EsgActivityRecord, M.EsgActivityRecord.id == EsgEntryAnomaly.recordId).where(
        EsgEntryAnomaly.partition == partition, EsgEntryAnomaly.status == AN_OPEN, EsgEntryAnomaly.severity == BLOCK,
        M.EsgActivityRecord.isCurrent.is_(True), M.EsgActivityRecord.status.in_(BLOCKING_STATES))
    return dict((await db.execute(q.group_by(EsgEntryAnomaly.periodMonth))).all())
