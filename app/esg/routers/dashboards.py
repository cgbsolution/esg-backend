"""ESG executive dashboards API (F19).

Board view (``GET /api/esg/dashboard/board``)
---------------------------------------------
* **Missions.** Scored by ``app/esg/progress.py``, the same method as the
  mission pages, as of the selected FY (or the latest complete one before it).
* **Core headline KPIs** with year-on-year change against the previous FY.
* **Close readiness** for the earliest OPEN / IN_REVIEW month that has data
  tasks — company-wide
  aggregate (counts only, no per-site rows).
* **Open assurance queries** (``AssessorQuery.status == OPEN``).

Plant view (``GET /api/esg/dashboard/plant``)
---------------------------------------------
Only sites inside the caller's ESG scope; any other site is refused with 403.
FY totals come from the per-site results (``plantId`` set, ``periodMonth``
null) and the monthly trend from the per-site monthly results.
"""

from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from app.core.deps import get_db

from .. import models as M
from ..access import EsgCtx, require_esg
from ..catalog import METRIC_BY_CODE, RESULTS
from ..common import month_label, result_label, site_map, user_names
from ..formatting import month_short
from ..frameworks import runs_for_fys
from ..progress import PROGRESS_METHOD, STATUSES, mission_progress
from ..quality import service as quality
from .reporting import _default_fy

# result rows without the large lineage arrays
_LIGHT = (defer(M.EsgCalcResult.inputRecordIds), defer(M.EsgCalcResult.factorIds))

FY_PATTERN = r"^FY \d{4}-\d{2}$"
router = APIRouter(prefix="/api/esg", tags=["esg-dashboards"])

# (resultCode, short label, better when)
BOARD_KPIS = [
    ("GHG_S12_LB_TCO2E", "Scope 1 + 2 emissions (location-based)", "LOWER"),
    ("ENERGY_TOTAL_GJ", "Total energy consumed", "LOWER"),
    ("WATER_CONSUMPTION_KL", "Water consumption", "LOWER"),
    ("WASTE_TOTAL_T", "Total waste generated", "LOWER"),
    ("LTIFR", "LTIFR", "LOWER"),
    ("WOMEN_PCT", "Women in workforce", "HIGHER"),
    ("GHG_INTENSITY_REV", "GHG intensity (Scope 1+2)", "LOWER"),
    ("ENERGY_INTENSITY_REV", "Energy intensity", "LOWER"),
    ("WATER_INTENSITY_REV", "Water intensity", "LOWER"),
    ("WASTE_INTENSITY_REV", "Waste intensity", "LOWER"),
]

# per-site series: (resultCode, label)
PLANT_SERIES = [
    ("GHG_S1_TCO2E", "Scope 1"),
    ("GHG_S2_LB_TCO2E", "Scope 2 (location-based)"),
    ("ENERGY_TOTAL_GJ", "Energy"),
    ("WATER_WITHDRAWAL_KL", "Water withdrawal"),
    ("WASTE_TOTAL_T", "Waste"),
]

def _need_dash(ctx: EsgCtx) -> None:
    if not (ctx.has("ESG.EXEC") or ctx.has("ESG.READ")):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Missing permission 'ESG.EXEC'")


def _fy_year(fy: str) -> int:
    return int(fy.split()[1][:4])


def _prev_fy(fy: str) -> str:
    y = _fy_year(fy) - 1
    return f"FY {y}-{str(y + 1)[2:]}"


def _yoy(cur: float | None, prev: float | None) -> float | None:
    if cur is None or prev in (None, 0):
        return None
    return round((cur - prev) * 100 / abs(prev), 1) + 0.0  # + 0.0 turns -0.0 into 0.0


def _res_out(r: M.EsgCalcResult | None) -> dict | None:
    if r is None:
        return None
    return {"resultId": r.id, "value": r.value, "unit": r.unit, "computable": r.computable, "note": r.note}


async def _entity_results(db: AsyncSession, run_ids: dict[str, str], codes: list[str]) -> dict[tuple[str, str], M.EsgCalcResult]:
    """FY entity totals; each FY read from the latest run that calculated it."""
    if not run_ids:
        return {}
    rows = (await db.execute(select(M.EsgCalcResult).options(*_LIGHT).where(
        M.EsgCalcResult.runId.in_(set(run_ids.values())), M.EsgCalcResult.plantId.is_(None), M.EsgCalcResult.periodMonth.is_(None),
        M.EsgCalcResult.fy.in_(list(run_ids)), M.EsgCalcResult.resultCode.in_(codes)))).scalars().all()
    return {(r.resultCode, r.fy): r for r in rows if run_ids.get(r.fy) == r.runId}


async def _close_summary(db: AsyncSession, partition: str) -> dict | None:
    # earliest OPEN / IN_REVIEW month that actually has data-collection tasks
    # (a legacy import can create older OPEN months without any tasks)
    has_tasks = select(M.EsgDataTask.id).where(M.EsgDataTask.partition == partition,
                                              M.EsgDataTask.periodMonth == M.EsgReportingPeriod.periodMonth).exists()
    p = (await db.execute(select(M.EsgReportingPeriod).where(
        M.EsgReportingPeriod.partition == partition, M.EsgReportingPeriod.status.in_([M.PERIOD_IN_REVIEW, M.PERIOD_OPEN]), has_tasks)
        .order_by(M.EsgReportingPeriod.periodMonth).limit(1))).scalar_one_or_none()
    if p is None:
        return None
    tasks = (await db.execute(select(M.EsgDataTask.plantId, M.EsgDataTask.status).where(
        M.EsgDataTask.partition == partition, M.EsgDataTask.periodMonth == p.periodMonth))).all()
    issues = (await db.execute(select(M.EsgDataQualityIssue.plantId, M.EsgDataQualityIssue.severity).where(
        M.EsgDataQualityIssue.partition == partition, M.EsgDataQualityIssue.periodMonth == p.periodMonth,
        M.EsgDataQualityIssue.status == M.DQ_OPEN))).all()
    total = len(tasks)
    approved = sum(1 for _, s in tasks if s == M.TASK_APPROVED)
    by_site: dict[str, list] = {}
    for pid, s in tasks:
        by_site.setdefault(pid, []).append(s)
    flagged = await quality.open_blocks(db, partition, p.periodMonth)
    blocked_sites = {pid for pid, sev in issues if sev == M.SEV_BLOCKER} | set(flagged)
    ready = sum(1 for pid, ss in by_site.items() if all(s == M.TASK_APPROVED for s in ss) and pid not in blocked_sites)
    blockers = sum(1 for _, sev in issues if sev == M.SEV_BLOCKER) + sum(flagged.values())
    return {"month": p.periodMonth.isoformat(), "label": month_label(p.periodMonth), "fy": p.fy, "periodStatus": p.status,
            "tasks": total, "approved": approved, "submitted": sum(1 for _, s in tasks if s == M.TASK_SUBMITTED),
            "open": sum(1 for _, s in tasks if s in (M.TASK_OPEN, M.TASK_RETURNED)),
            "completenessPct": round(approved * 100 / total) if total else 100,
            "openBlockers": blockers, "anomalyBlocks": sum(flagged.values()), "openWarnings": sum(1 for _, sev in issues if sev == M.SEV_WARN),
            "sitesReady": ready, "sitesTotal": len(by_site), "canLock": blockers == 0 and total > 0 and approved == total}


@router.get("/dashboard/board")
async def board(fy: str | None = None, compare: str | None = Query(None, pattern=FY_PATTERN),
                ctx: EsgCtx = Depends(require_esg(None)), db: AsyncSession = Depends(get_db)):
    _need_dash(ctx)
    fy = fy or await _default_fy(db, ctx.partition)
    # The year to compare with is chosen on the page; the year before is the default.
    prev = compare if compare and compare != fy else _prev_fy(fy)
    run_ids = await runs_for_fys(db, ctx.partition, [fy, prev])
    run_id = run_ids.get(fy)
    res = await _entity_results(db, run_ids, [c for c, _, _ in BOARD_KPIS])
    kpis = []
    for code, label, better in BOARD_KPIS:
        cur, pr = res.get((code, fy)), res.get((code, prev))
        cv = cur.value if cur is not None and cur.computable else None
        pv = pr.value if pr is not None and pr.computable else None
        yoy = _yoy(cv, pv)
        kpis.append({"code": code, "label": label, "resultLabel": result_label(code), "unit": RESULTS[code][1], "betterWhen": better,
                     "current": _res_out(cur), "prior": _res_out(pr), "priorFy": prev, "yoyPct": yoy,
                     "trend": None if yoy is None else ("FLAT" if yoy == 0 else (
                         "IMPROVING" if (yoy < 0) == (better == "LOWER") else "WORSENING"))})
    book, missions = await mission_progress(db, ctx.partition, fy)
    open_q = (await db.execute(select(func.count()).select_from(M.AssessorQuery).where(
        M.AssessorQuery.partition == ctx.partition, M.AssessorQuery.status == "OPEN"))).scalar_one()
    answered_q = (await db.execute(select(func.count()).select_from(M.AssessorQuery).where(
        M.AssessorQuery.partition == ctx.partition, M.AssessorQuery.status == "ANSWERED"))).scalar_one()
    engagements = (await db.execute(select(func.count()).select_from(M.AssessorEngagement).where(
        M.AssessorEngagement.partition == ctx.partition, M.AssessorEngagement.status == "ACTIVE"))).scalar_one()
    return {"fy": fy, "priorFy": prev, "runId": run_id, "companyName": ctx.setting.companyName,
            "kpis": kpis, "missions": missions, "missionsAsOfFy": book.as_of,
            "missionRag": {k: sum(1 for m in missions if m["rag"] == k) for k in STATUSES},
            "objectiveRag": {k: sum(m["ragCounts"][k] for m in missions) for k in STATUSES},
            "closeReadiness": await _close_summary(db, ctx.partition),
            "assurance": {"openQueries": open_q, "answeredQueries": answered_q, "activeEngagements": engagements},
            "method": PROGRESS_METHOD}


@router.get("/dashboard/plant")
async def plant(plantId: str | None = None, fy: str | None = None, compare: str | None = Query(None, pattern=FY_PATTERN),
                ctx: EsgCtx = Depends(require_esg(None)),
                db: AsyncSession = Depends(get_db)):
    _need_dash(ctx)
    sm = await site_map(db, ctx.partition)
    allowed = [s for pid, s in sm.items() if ctx.can_see_site(pid)]
    if plantId is None:
        if not allowed:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "No site is assigned to your ESG scope.")
        own = next((s for s in allowed if s["id"] == ctx.user.plantId), None)
        plantId = (own or allowed[0])["id"]
    if not ctx.can_see_site(plantId):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This site is outside your ESG scope.")
    site = sm.get(plantId)
    if site is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Site not found")
    fy = fy or await _default_fy(db, ctx.partition)
    prev = compare if compare and compare != fy else _prev_fy(fy)
    run_ids = await runs_for_fys(db, ctx.partition, [fy, prev])
    codes = [c for c, _ in PLANT_SERIES]
    totals, monthly = {}, {}
    if run_ids:
        for r in (await db.execute(select(M.EsgCalcResult).options(*_LIGHT).where(
                M.EsgCalcResult.runId.in_(set(run_ids.values())), M.EsgCalcResult.plantId == plantId,
                M.EsgCalcResult.fy.in_(list(run_ids)), M.EsgCalcResult.resultCode.in_(codes)))).scalars():
            if run_ids.get(r.fy) != r.runId:
                continue
            if r.periodMonth is None:
                totals[(r.resultCode, r.fy)] = r
            elif r.fy == fy:
                monthly.setdefault(r.periodMonth, {})[r.resultCode] = r
    series = []
    for code, label in PLANT_SERIES:
        cur, pr = totals.get((code, fy)), totals.get((code, prev))
        # FY total falls back to the sum of the monthly results when the per-site FY row is absent
        if cur is None and monthly:
            vals = [m[code].value for m in monthly.values() if code in m and m[code].value is not None]
            cur_out = {"resultId": None, "value": round(sum(vals), 4) if vals else None, "unit": RESULTS[code][1],
                       "computable": bool(vals), "note": "Sum of monthly results." if vals else "Cannot be computed — no data."}
        else:
            cur_out = _res_out(cur)
        cv = cur_out["value"] if cur_out and cur_out["computable"] else None
        pv = pr.value if pr is not None and pr.computable else None
        series.append({"code": code, "label": label, "unit": RESULTS[code][1], "current": cur_out, "prior": _res_out(pr),
                       "yoyPct": _yoy(cv, pv)})
    trend = []
    for mth in sorted(monthly):
        row = {"month": mth.isoformat(), "label": month_short(mth)}
        for code in codes:
            r = monthly[mth].get(code)
            row[code] = round(r.value, 3) if r is not None and r.value is not None else None
            row[f"{code}__id"] = r.id if r is not None else None
        trend.append(row)

    open_periods = [p for (p,) in (await db.execute(select(M.EsgReportingPeriod.periodMonth).where(
        M.EsgReportingPeriod.partition == ctx.partition,
        M.EsgReportingPeriod.status.in_([M.PERIOD_OPEN, M.PERIOD_IN_REVIEW])))).all()]
    tasks = []
    if open_periods:
        tasks = (await db.execute(select(M.EsgDataTask).where(
            M.EsgDataTask.partition == ctx.partition, M.EsgDataTask.plantId == plantId,
            M.EsgDataTask.periodMonth.in_(open_periods), M.EsgDataTask.status != M.TASK_APPROVED)
            .order_by(M.EsgDataTask.periodMonth, M.EsgDataTask.dueDate, M.EsgDataTask.metricCode))).scalars().all()
    issues = (await db.execute(select(M.EsgDataQualityIssue).where(
        M.EsgDataQualityIssue.partition == ctx.partition, M.EsgDataQualityIssue.plantId == plantId,
        M.EsgDataQualityIssue.status == M.DQ_OPEN).order_by(M.EsgDataQualityIssue.periodMonth.desc()))).scalars().all()
    capas = (await db.execute(select(M.EsgIssueCapa).where(
        M.EsgIssueCapa.partition == ctx.partition, M.EsgIssueCapa.plantId == plantId,
        M.EsgIssueCapa.status != "CLOSED").order_by(M.EsgIssueCapa.dueDate))).scalars().all()
    names = await user_names(db, {t.assigneeId for t in tasks} | {t.checkerId for t in tasks})
    today = date.today()
    return {
        "fy": fy, "priorFy": prev, "runId": run_ids.get(fy),
        "site": site, "sites": [{"id": s["id"], "code": s["code"], "name": s["name"]} for s in allowed],
        "series": series, "trend": trend,
        "tasks": [{"id": t.id, "month": t.periodMonth.isoformat(), "monthLabel": month_label(t.periodMonth), "metricCode": t.metricCode,
                   "metricName": METRIC_BY_CODE.get(t.metricCode, {}).get("name", t.metricCode),
                   "unit": METRIC_BY_CODE.get(t.metricCode, {}).get("unit"), "status": t.status, "dueDate": t.dueDate.isoformat(),
                   "overdue": t.dueDate < today and t.status in (M.TASK_OPEN, M.TASK_RETURNED),
                   "assignee": names.get(t.assigneeId), "checker": names.get(t.checkerId)} for t in tasks],
        "taskCounts": {k: sum(1 for t in tasks if t.status == k) for k in (M.TASK_OPEN, M.TASK_RETURNED, M.TASK_SUBMITTED)},
        "issues": [{"id": i.id, "ruleCode": i.ruleCode, "severity": i.severity, "month": i.periodMonth.isoformat() if i.periodMonth else None,
                    "monthLabel": month_label(i.periodMonth), "metricCode": i.metricCode, "message": i.message} for i in issues],
        "capas": [{"id": c.id, "refNo": c.refNo, "title": c.title, "ownerName": c.ownerName, "dueDate": c.dueDate.isoformat(),
                   "status": c.status, "sourceKind": c.sourceKind} for c in capas],
    }
