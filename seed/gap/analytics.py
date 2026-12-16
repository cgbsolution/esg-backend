"""Analytics demo data (WS8): abatement projects and two saved scenarios. Re-runnable.

Projects come from what the company already has: the four climate levers of its net-zero target
and the electricity and water savings in its benefit register. Their annual abatement is the
lever's figure, or the claimed saving (kWh turned into tCO2e at the published grid factor).
Capital cost, the change in running cost and the lifetime are planning assumptions for the demo:
every project is marked as needing a source check. No cited benchmark is seeded, so the
benchmarks page stays hidden until someone adds one with its source.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.esg import models as M
from app.esg.analytics import scenario as SC
from app.esg.analytics import service as S
from app.esg.models_analytics import EsgAbatementProject, EsgScenario
from app.esg.progress import grid_factor
from app.models.benefit import EsgBenefit
from seed.tenants import Tenant

NOTE = "Demo planning figures: capital cost, running-cost change and lifetime are assumptions and need a source check."
# lever code -> (our lever, scope, lifetime, status, running-cost change ₹ a year per tCO2e cut)
LEVERS = {"SOLAR": ("SOLAR_ROOFTOP", "S2", 25, "APPROVED", -10300.0), "PPA": ("RE_PPA", "S2", 15, "PLANNED", -1375.0),
          "BOILER": ("FUEL_SWITCH", "S1", 15, "APPROVED", -7700.0), "EFFICIENCY": ("EFFICIENCY", "S2", 10, "IN_PROGRESS", -10300.0)}
TARIFF_INR_KWH, WATER_INR_KL = 7.5, 45.0
CAPEX_PER_KWH, CAPEX_PER_KL = 38.0, 520.0
# Measures differ in cost and life; a fixed spread (capital-cost multiplier, life in years) keeps the
# demo curve from showing identical bars. Still assumptions, still marked for a source check.
KWH_SPREAD = [(0.55, 12), (0.8, 10), (1.1, 8), (1.4, 15), (0.7, 7), (1.25, 10)]
KL_SPREAD = [(0.8, 8), (1.2, 10), (1.0, 6)]
FIELDS = ("name", "lever", "plantId", "scope", "capexInr", "opexDeltaInr", "annualAbatement", "abatementUnit", "lifetimeYears",
          "startYear", "status", "objectiveId", "benefitId")


def _objective(objs: list[M.EsgObjective], *, metric: set[str] = frozenset(), unit: str | None = None) -> str | None:
    for o in objs:
        if (metric and o.metricCode in metric) or (unit and o.reductionUnit == unit):
            return o.id
    return None


async def seed(db: AsyncSession, t: Tenant) -> str:
    p = t.partition
    have = {x.code: x for x in (await db.execute(select(EsgAbatementProject).where(EsgAbatementProject.partition == p))).scalars()}
    objs = list((await db.execute(select(M.EsgObjective).where(M.EsgObjective.partition == p).order_by(M.EsgObjective.code))).scalars())
    gf, _ = await grid_factor(db, p)
    added = 0
    rows: list[dict] = []
    levers = (await db.execute(select(M.EsgDecarbLever).where(M.EsgDecarbLever.partition == p).order_by(M.EsgDecarbLever.code))).scalars().all()
    for lv in levers:
        if lv.code not in LEVERS:
            continue
        lever, scope, life, status, opex_per_t = LEVERS[lv.code]
        rows.append({"name": lv.name, "lever": lever, "plantId": None, "scope": scope, "capexInr": float(lv.capexInr or 0),
                     "opexDeltaInr": round(lv.annualAbatementTco2e * opex_per_t, -3), "annualAbatement": lv.annualAbatementTco2e,
                     "abatementUnit": "tCO2e", "lifetimeYears": life, "startYear": lv.startYear, "status": status,
                     "objectiveId": _objective(objs, metric={"GHG_S12_LB_TCO2E", "GHG_S1_TCO2E", "GHG_S2_LB_TCO2E"}), "benefitId": None})
    benefits = (await db.execute(select(EsgBenefit).where(EsgBenefit.partition == p, EsgBenefit.status != "REJECTED",
                                                          EsgBenefit.unit.in_(["kWh", "kL"])).order_by(EsgBenefit.projectNo))).scalars().all()
    picked = [(b, KWH_SPREAD[i]) for i, b in enumerate([x for x in benefits if x.unit == "kWh"][:6])]
    picked += [(b, KL_SPREAD[i]) for i, b in enumerate([x for x in benefits if x.unit == "kL"][:3])]
    for b, (mult, life) in picked:
        kwh = b.unit == "kWh"
        done = b.status == "VALIDATED"
        rows.append({"name": b.title, "lever": "EFFICIENCY" if kwh else "WATER_REUSE", "plantId": b.plantId, "scope": "S2" if kwh else None,
                     "capexInr": round(b.projectedValue * (CAPEX_PER_KWH if kwh else CAPEX_PER_KL) * mult, -3),
                     "opexDeltaInr": -round(b.projectedValue * (TARIFF_INR_KWH if kwh else WATER_INR_KL), -2),
                     "annualAbatement": round(b.projectedValue * gf / 1000, 3) if kwh else b.projectedValue,
                     "abatementUnit": "tCO2e" if kwh else "kL", "lifetimeYears": life,
                     "startYear": (b.implementedAt.year if b.implementedAt else 2025), "status": "DONE" if done else "IN_PROGRESS",
                     "objectiveId": _objective(objs, unit=b.unit), "benefitId": b.id})
    refreshed = 0
    for i, r in enumerate(rows, 1):
        code = f"P-{i:03d}"
        old = have.get(code)
        if old is None:
            db.add(EsgAbatementProject(partition=p, code=code, source="SEED", needsSourceCheck=True, note=NOTE, **r))
            added += 1
        elif old.source == "SEED" and old.updatedById is None and any(getattr(old, k) != r[k] for k in FIELDS):
            # A seeded project nobody has edited follows the seed; one a person changed is theirs.
            for k in FIELDS:
                setattr(old, k, r[k])
            refreshed += 1
    await db.flush()

    scenarios = 0
    saved = {s.name: s for s in (await db.execute(select(EsgScenario).where(EsgScenario.partition == p))).scalars()}
    projects = await S.projects(db, p)
    plan = [x.id for x in projects if x.status in ("APPROVED", "IN_PROGRESS", "DONE") and x.abatementUnit == "tCO2e"]
    every = [x.id for x in projects if x.abatementUnit == "tCO2e"]
    wanted = [
        ("Approved plan to 2030", "Projects already approved or under way; production 4 % and turnover 8 % a year; grid factor 1.5 % lower each year.",
         {"horizonYear": 2030, "productionGrowthPct": 4, "turnoverGrowthPct": 8, "projectIds": plan,
          "gridFactor": {"mode": "TREND", "trendPct": -1.5}}, True),
        ("Full lever set with PPA to 2035", "Every project including the green-power PPA, and renewable electricity at 60 % by 2030 and 80 % by 2035.",
         {"horizonYear": 2035, "productionGrowthPct": 4, "turnoverGrowthPct": 8, "projectIds": every,
          "gridFactor": {"mode": "TREND", "trendPct": -1.5}, "reShare": [{"year": 2030, "pct": 60}, {"year": 2035, "pct": 80}]}, False),
    ]
    try:
        run, base = await S.base_year(db, p)
    except SC.ScenarioError:
        return f"projects +{added}, refreshed {refreshed}; no issued year to project from"
    for name, desc, a, board in wanted:
        tg = await S.targets(db, p, a["horizonYear"])
        inputs = SC.inputs_of(base, a, [S.project_dict(x) for x in projects], tg)
        out, ih, oh = SC.run(inputs)
        fields = dict(baseRunId=run.id, baseRunHash=run.outputsHash, baseFy=base["fy"], horizonYear=a["horizonYear"],
                      assumptions=inputs["assumptions"], inputs=inputs, inputsHash=ih, outputs=out, outputsHash=oh, engineVersion=SC.ENGINE_VERSION)
        s = saved.get(name)
        if s is None:
            db.add(EsgScenario(partition=p, name=name, description=desc, inBoardPack=board, **fields))
            scenarios += 1
        elif s.createdById is None and s.inputsHash != ih:
            # A seeded scenario is recomputed when the seed's projects or base run moved; a saved one never is.
            for k, v in fields.items():
                setattr(s, k, v)
            scenarios += 1
    return (f"projects +{added}, refreshed {refreshed} ({len(rows)} in all), scenarios added or recomputed {scenarios}, "
            f"base {base['fy']} run {run.outputsHash[:12]}")
