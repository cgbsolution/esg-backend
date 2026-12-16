"""Database side of analytics: projects, the base year a scenario starts from, and targets.

The figures a scenario starts from are entity totals of one issued run (FINAL or RESTATEMENT),
named by the run's id and outputs hash. Electricity by source comes from the records that run used.
"""

from __future__ import annotations

from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.benefit import EsgBenefit

from .. import models as M
from .. import params
from ..frameworks import runs_for_fys
from ..models_analytics import EsgAbatementProject
from ..progress import complete_fys
from .scenario import BASE_CODES, ScenarioError, fy_start

ELEC = {"ELEC_GRID_KWH": "grid", "ELEC_PPA_KWH": "ppa", "ELEC_SOLAR_KWH": "solar"}
# Mission and target metrics a scenario can be compared with, by the scenario series that carries them.
METRIC_SERIES = {
    "GHG_S1_TCO2E": "S1", "GHG_S2_LB_TCO2E": "S2_LB", "GHG_S2_MB_TCO2E": "S2_MB", "GHG_S3_TOTAL": "S3",
    "GHG_S12_LB_TCO2E": "S12_LB", "ENERGY_TOTAL_GJ": "ENERGY_GJ", "ENERGY_RENEWABLE_PCT": "RE_PCT_ENERGY",
    "GHG_INTENSITY_REV": "INTENSITY_REV", "GHG_PER_PIECE": "PER_PIECE",
}


def project_dict(p: EsgAbatementProject) -> dict:
    return {"id": p.id, "code": p.code, "name": p.name, "lever": p.lever, "plantId": p.plantId, "scope": p.scope,
            "capexInr": p.capexInr, "opexDeltaInr": p.opexDeltaInr, "annualAbatement": p.annualAbatement,
            "abatementUnit": p.abatementUnit, "lifetimeYears": p.lifetimeYears, "startYear": p.startYear, "status": p.status,
            "objectiveId": p.objectiveId, "benefitId": p.benefitId, "source": p.source, "needsSourceCheck": p.needsSourceCheck,
            "note": p.note}


async def projects(db: AsyncSession, partition: str) -> list[EsgAbatementProject]:
    return list((await db.execute(select(EsgAbatementProject).where(EsgAbatementProject.partition == partition)
                                  .order_by(EsgAbatementProject.code))).scalars())


async def validation(db: AsyncSession, partition: str, rows: list[EsgAbatementProject]) -> dict[str, str]:
    """Each project's savings, as the benefit register has them: validated by someone other than
    the person who claimed them, waiting, rejected, or not claimed yet."""
    ids = {p.benefitId for p in rows if p.benefitId}
    found = {b.id: b.status for b in (await db.execute(select(EsgBenefit).where(EsgBenefit.partition == partition,
                                                                                  EsgBenefit.id.in_(ids or ["-"])))).scalars()}
    return {p.id: (found.get(p.benefitId, "NOT_CLAIMED") if p.benefitId else "NOT_CLAIMED") for p in rows}


async def rate(db: AsyncSession, partition: str) -> tuple[Decimal, float]:
    """The company's discount rate as a fraction, and as the percentage it was entered in."""
    pct = await params.value(db, partition, "DISCOUNT_RATE")
    pct = 10.0 if pct is None else pct
    return Decimal(str(pct)) / 100, pct


async def base_year(db: AsyncSession, partition: str, fy: str | None = None) -> tuple[M.EsgCalculationRun, dict]:
    """The base figures: the newest complete year (or the one asked for) of its latest issued run."""
    complete = await complete_fys(db, partition)
    if fy is None:
        locked = {f for (f,) in (await db.execute(select(M.EsgReportingPeriod.fy).where(
            M.EsgReportingPeriod.partition == partition, M.EsgReportingPeriod.status.in_([M.PERIOD_LOCKED, M.PERIOD_RESTATED])))).all()}
        runs = await runs_for_fys(db, partition, complete)
        choices = [f for f in complete if f in runs]
        closed = [f for f in choices if f in locked]
        fy = (closed or choices or [None])[-1]
    if fy is None:
        raise ScenarioError("No complete year has issued figures yet. Run a final calculation first.")
    run_id = (await runs_for_fys(db, partition, [fy])).get(fy)
    if run_id is None:
        raise ScenarioError(f"{fy} has no issued run.")
    run = await db.get(M.EsgCalculationRun, run_id)
    R = M.EsgCalcResult
    rows = {r.resultCode: r for r in (await db.execute(select(R).where(
        R.runId == run.id, R.plantId.is_(None), R.periodMonth.is_(None), R.fy == fy, R.resultCode.in_(list(BASE_CODES.values()))))).scalars()}
    values = {k: (rows[c].value if c in rows and rows[c].computable is not False else None) for k, c in BASE_CODES.items()}
    ids = set()
    for c in ("GHG_S2_LB_TCO2E", "ENERGY_RENEWABLE_GJ"):
        if c in rows:
            ids |= set(rows[c].inputRecordIds or [])
    A = M.EsgActivityRecord
    el = {"grid": 0.0, "ppa": 0.0, "solar": 0.0}
    for code, v in (await db.execute(select(A.metricCode, A.normalisedValue).where(
            A.partition == partition, A.id.in_(ids or ["-"]), A.metricCode.in_(list(ELEC))))).all():
        el[ELEC[code]] += v
    base = {"fy": fy, "runId": run.id, "runHash": run.outputsHash, "runKind": run.kind,
            "values": {k: (None if v is None else str(Decimal(str(v)))) for k, v in values.items()},
            "resultIds": {k: rows[c].id for k, c in BASE_CODES.items() if c in rows},
            "electricity": {k: str(Decimal(str(round(v, 6)))) for k, v in el.items()}}
    return run, base


async def targets(db: AsyncSession, partition: str, horizon: int) -> list[dict]:
    """Targets inside the horizon: the climate target's near-term step and mission objectives with a
    metric a scenario projects."""
    out = []
    for t in (await db.execute(select(M.EsgTarget).where(M.EsgTarget.partition == partition))).scalars():
        if "S1" in t.scopeCoverage and "S2" in t.scopeCoverage and fy_start(t.nearTermYear) + 1 <= horizon:
            out.append({"code": t.code, "label": f"{t.name}: −{t.nearTermReductionPct:g} % from {t.baseYear}", "metric": "S12_LB",
                        "fy": t.nearTermYear, "value": str(round(Decimal(str(t.baseValue)) * (1 - Decimal(str(t.nearTermReductionPct)) / 100), 3)),
                        "direction": "DECREASE", "source": "Climate target"})
    for o in (await db.execute(select(M.EsgObjective).where(M.EsgObjective.partition == partition,
                                                            M.EsgObjective.metricCode.in_(list(METRIC_SERIES))))).scalars():
        if o.targetValue is None or not o.targetYear or fy_start(o.targetYear) + 1 > horizon:
            continue
        out.append({"code": o.code, "label": o.name, "metric": METRIC_SERIES[o.metricCode], "fy": o.targetYear,
                    "value": str(Decimal(str(o.targetValue))), "direction": o.direction or "DECREASE", "source": "Mission objective",
                    "objectiveId": o.id})
    return sorted(out, key=lambda t: (t["fy"], t["code"]))
