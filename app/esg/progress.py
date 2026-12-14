"""Progress of missions and objectives: the one method every screen uses.

The mission pages, the board view and the overview all call this module, so
the same objective can never be "on track" on one screen and "off track" on
another.

* **What counts.** An objective with linked projects is scored on validated
  savings only (``EsgBenefit.status == VALIDATED``, at the realised quantity),
  converted to the objective's own unit. When the two units have no fixed
  conversion (kWh saved against MJ per piece, for example) the saving is shown
  but never scored. An objective without a usable saving is scored on its
  calculated figure for the latest complete year. Otherwise it is not tracked.
* **Expected progress** is the share of the baseline-to-target period that has
  passed at that year.
* **Status.** GREEN at or above expected, AMBER at or above half of expected,
  RED below. A mission takes the mean of its tracked objectives, each limited
  to -100..100 so that one outlier cannot hide the rest.
"""

from __future__ import annotations

import re
from statistics import mean

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.benefit import EsgBenefit

from . import models as M
from .common import latest_run, result_label

STATUSES = ("GREEN", "AMBER", "RED", "NOT_TRACKED")


def r3(v: float | None, n: int = 3) -> float | None:
    return None if v is None else round(float(v), n)


def fy_start(fy: str) -> int:
    return int(fy.split()[1][:4])


def fy_label(start: int) -> str:
    return f"FY {start}-{str(start + 1)[2:]}"


async def complete_fys(db: AsyncSession, partition: str) -> list[str]:
    rows = (await db.execute(select(M.EsgReportingPeriod.fy, func.count()).where(M.EsgReportingPeriod.partition == partition)
                             .group_by(M.EsgReportingPeriod.fy))).all()
    return sorted(f for f, c in rows if c == 12)


async def all_fys(db: AsyncSession, partition: str) -> list[str]:
    return sorted({f for (f,) in (await db.execute(select(M.EsgReportingPeriod.fy).where(M.EsgReportingPeriod.partition == partition))).all()})


async def fy_totals(db: AsyncSession, partition: str, codes: set[str]) -> tuple[str | None, dict[tuple[str, str], M.EsgCalcResult]]:
    """Entity FY totals (plantId and periodMonth null), keyed (fy, resultCode).
    Each FY comes from the latest FINAL / RESTATEMENT run that covers it — a
    run recalculating only one FY must not blank out the earlier years."""
    run = await latest_run(db, partition)
    if run is None or not codes:
        return (run.id if run else None), {}
    rows = (await db.execute(
        select(M.EsgCalcResult).join(M.EsgCalculationRun, M.EsgCalculationRun.id == M.EsgCalcResult.runId).where(
            M.EsgCalculationRun.partition == partition, M.EsgCalculationRun.kind.in_(["FINAL", "RESTATEMENT"]),
            M.EsgCalcResult.plantId.is_(None), M.EsgCalcResult.periodMonth.is_(None), M.EsgCalcResult.resultCode.in_(codes))
        .order_by(M.EsgCalculationRun.createdAt.desc()))).scalars().all()
    out: dict[tuple[str, str], M.EsgCalcResult] = {}
    for r in rows:
        out.setdefault((r.fy, r.resultCode), r)
    return run.id, out


PROGRESS_METHOD = (
    "Progress is the share of the planned change achieved so far, from the baseline to the target. Where projects are linked to an "
    "objective, only savings that someone independent has validated are counted; claimed, pending and rejected savings are not. Where no "
    "project is linked, progress comes from the calculated figure for the latest complete year. An objective is on track when progress is "
    "at least the share of the time that has passed, at risk when it is at least half of that, and off track below. A mission takes the "
    "average of its tracked objectives."
)


async def grid_factor(db: AsyncSession, partition: str) -> tuple[float, str]:
    """Latest published grid factor (kgCO2e/kWh) — for kWh → tCO2e conversion."""
    row = (await db.execute(
        select(M.EmissionFactor.value, M.EmissionFactorSet.code, M.EmissionFactorSet.version)
        .join(M.EmissionFactorSet, M.EmissionFactorSet.id == M.EmissionFactor.setId)
        .where(M.EmissionFactorSet.partition == partition, M.EmissionFactorSet.status == M.FACTOR_PUBLISHED,
               M.EmissionFactor.factorCode == "GRID_ELEC_IN")
        .order_by(M.EmissionFactorSet.effectiveFrom.desc(), M.EmissionFactorSet.version.desc()).limit(1))).first()
    if row is None:
        return 0.716, "default grid factor 0.716 kgCO2e/kWh"
    return float(row[0]), f"GRID_ELEC_IN {row[0]} kgCO2e/kWh ({row[1]} v{row[2]})"


def conversion(from_unit: str | None, to_unit: str, grid_kg_per_kwh: float, grid_src: str) -> tuple[float | None, str | None]:
    if not from_unit:
        return None, None
    if from_unit == to_unit:
        return 1.0, "same unit"
    table = {
        ("kWh", "tCO2e"): (grid_kg_per_kwh / 1000.0, f"kWh × {grid_src} ÷ 1000"),
        ("kWh", "GJ"): (0.0036, "1 kWh = 0.0036 GJ"),
        ("kWh", "MWh"): (0.001, "1 kWh = 0.001 MWh"),
        ("kg", "t"): (0.001, "1 kg = 0.001 t"),
        ("kL", "ML"): (0.001, "1 kL = 0.001 ML"),
    }
    return table.get((from_unit, to_unit), (None, None))


def rag_status(progress: float | None, expected: float) -> str:
    if progress is None:
        return "NOT_TRACKED"
    if progress >= expected:
        return "GREEN"
    if progress >= expected / 2:
        return "AMBER"
    return "RED"


def metric_progress(o: M.EsgObjective, actual: float | None) -> float | None:
    if actual is None:
        return None
    span = (o.baselineValue - o.targetValue) if o.direction == "DECREASE" else (o.targetValue - o.baselineValue)
    if not span:
        return None
    moved = (o.baselineValue - actual) if o.direction == "DECREASE" else (actual - o.baselineValue)
    return round(moved / span * 100, 1) + 0.0  # + 0.0 turns -0.0 into 0.0


def expected_pct(o: M.EsgObjective, as_of_fy: str | None) -> float:
    if not as_of_fy:
        return 0.0
    b, t, a = fy_start(o.baselineYear), fy_start(o.targetYear), fy_start(as_of_fy)
    if t <= b:
        return 100.0
    return round(max(0.0, min(1.0, (a - b) / (t - b))) * 100, 1)


class ProgressBook:
    """Everything needed to score a set of objectives, loaded once per request.

    ``as_of`` limits the view to financial years up to and including that one.
    Only complete years (12 months of periods) are ever scored.
    """

    def __init__(self, db: AsyncSession, partition: str, as_of: str | None = None):
        self.db, self.partition, self.limit = db, partition, as_of

    async def load(self, objectives: list[M.EsgObjective]) -> None:
        db, p = self.db, self.partition
        self.complete = [f for f in await complete_fys(db, p) if self.limit is None or f <= self.limit]
        self.as_of = self.complete[-1] if self.complete else None
        self.run_id, self.totals = await fy_totals(db, p, {o.metricCode for o in objectives if o.metricCode})
        self.grid, self.grid_src = await grid_factor(db, p)
        oids = [o.id for o in objectives]
        links = (await db.execute(select(M.EsgBenefitLink).where(M.EsgBenefitLink.partition == p,
                                                                M.EsgBenefitLink.objectiveId.in_(oids)))).scalars().all() if oids else []
        self.links: dict[str, list[M.EsgBenefitLink]] = {}
        for ln in links:
            self.links.setdefault(ln.objectiveId, []).append(ln)
        bids = [ln.benefitId for ln in links]
        self.benefits = {b.id: b for b in (await db.execute(select(EsgBenefit).where(EsgBenefit.id.in_(bids)))).scalars()} if bids else {}

    def latest_actual(self, o: M.EsgObjective) -> M.EsgCalcResult | None:
        if not o.metricCode:
            return None
        for fy in reversed(self.complete):
            r = self.totals.get((fy, o.metricCode))
            if r is not None and r.computable and r.value is not None:
                return r
        return None

    def summary(self, o: M.EsgObjective) -> dict:
        lines = [self.benefits[ln.benefitId] for ln in self.links.get(o.id, []) if ln.benefitId in self.benefits]
        claimed = sum(b.projectedValue or 0 for b in lines)
        validated = sum(b.realizedValue or 0 for b in lines if b.status == "VALIDATED")
        pending = sum(b.projectedValue or 0 for b in lines if b.status == "PENDING_VALIDATION")
        rejected = [b for b in lines if b.status == "REJECTED"]
        b_unit = lines[0].unit if lines else o.reductionUnit
        factor, conv_note = conversion(b_unit, o.unit, self.grid, self.grid_src)
        span = abs(o.targetValue - o.baselineValue)
        validated_conv = validated * factor if (factor is not None and lines) else None
        benefit_progress = round(validated_conv / span * 100, 1) if (validated_conv is not None and span) else None
        act = self.latest_actual(o)
        by_metric = metric_progress(o, act.value if act else None)
        if lines and benefit_progress is not None:
            basis, progress = "VALIDATED_BENEFITS", benefit_progress
        elif by_metric is not None:
            basis, progress = "METRIC_ACTUAL", by_metric
        else:
            basis, progress = "NOT_TRACKED", None
        expected = expected_pct(o, self.as_of)
        note = None
        if basis == "NOT_TRACKED":
            note = "No calculated figure or linked project measures this objective yet."
        if lines and factor is None:
            note = (f"Linked projects record savings in {b_unit}, which cannot be converted to {o.unit}. "
                    + ("Progress uses the calculated figure instead." if basis == "METRIC_ACTUAL" else "This objective needs a figure measured in its own unit before it can be tracked."))
        return {
            "id": o.id, "missionId": o.missionId, "code": o.code, "name": o.name, "unit": o.unit, "direction": o.direction,
            "metricCode": o.metricCode, "metricLabel": result_label(o.metricCode) if o.metricCode else None,
            "baselineYear": o.baselineYear, "baselineValue": o.baselineValue, "targetYear": o.targetYear, "targetValue": o.targetValue,
            "ownerName": o.ownerName, "reductionUnit": o.reductionUnit,
            "latestActual": {"fy": act.fy, "value": act.value, "unit": act.unit, "resultId": act.id} if act else None,
            "metricProgressPct": by_metric, "benefitProgressPct": benefit_progress,
            "progressPct": progress, "progressBasis": basis, "expectedPct": expected, "rag": rag_status(progress, expected), "note": note,
            "benefitUnit": b_unit if lines else None, "benefitCount": len(lines),
            "claimedTotal": round(claimed, 3), "validatedTotal": round(validated, 3), "pendingTotal": round(pending, 3),
            "rejectedCount": len(rejected), "rejectedClaimedTotal": round(sum(b.projectedValue or 0 for b in rejected), 3),
            "validatedInObjectiveUnit": r3(validated_conv), "conversionFactor": factor, "conversionNote": conv_note,
        }


def mission_out(ms: M.EsgMission, objs: list[dict]) -> dict:
    tracked = [o for o in objs if o["progressPct"] is not None]
    prog = round(mean(max(-100.0, min(100.0, o["progressPct"])) for o in tracked), 1) if tracked else None
    expected = round(mean(o["expectedPct"] for o in objs), 1) if objs else 0.0
    counts = {k: sum(1 for o in objs if o["rag"] == k) for k in ("GREEN", "AMBER", "RED", "NOT_TRACKED")}
    return {"id": ms.id, "code": ms.code, "name": ms.name, "pillar": ms.pillar, "ownerName": ms.ownerName, "description": ms.description,
            "objectiveCount": len(objs), "trackedCount": len(tracked), "progressPct": prog, "expectedPct": expected,
            "rag": rag_status(prog, expected), "ragCounts": counts,
            "objectives": objs}


async def mission_progress(db: AsyncSession, partition: str, as_of: str | None = None) -> tuple[ProgressBook, list[dict]]:
    """Every mission with its scored objectives, in display order."""
    ms = (await db.execute(select(M.EsgMission).where(M.EsgMission.partition == partition)
                           .order_by(M.EsgMission.sortOrder, M.EsgMission.code))).scalars().all()
    objs = (await db.execute(select(M.EsgObjective).where(M.EsgObjective.partition == partition))).scalars().all()
    book = ProgressBook(db, partition, as_of)
    await book.load(list(objs))
    by_mission: dict[str, list[dict]] = {}
    for o in sorted(objs, key=lambda x: [int(p) if p.isdigit() else p for p in re.split(r"[.]", x.code)]):
        by_mission.setdefault(o.missionId, []).append(book.summary(o))
    return book, [mission_out(m, by_mission.get(m.id, [])) for m in ms]
