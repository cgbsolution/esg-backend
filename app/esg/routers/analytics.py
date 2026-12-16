"""Analytics (WS8): abatement projects and their cost curve, saved scenarios, and cited benchmarks.

Everything here needs the ``ff_analytics`` flag. Reading needs ESG.READ (benchmarks:
ESG.BENCHMARK); changing projects and saving scenarios needs ESG.STRATEGY; adding a
benchmark needs ESG.ADMIN. Nothing here changes an issued figure.
"""

from __future__ import annotations

import csv
import io
from datetime import date, datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import Response
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import get_db
from app.esg.committed import committed
from app.models.benefit import EsgBenefit

from .. import models as M
from .. import params
from ..access import EsgCtx, audit, require_esg
from ..analytics import macc as MC
from ..analytics import scenario as SC
from ..analytics import service as S
from ..catalog import RESULTS
from ..common import site_map, user_names
from ..flags import need_flag
from ..frameworks import runs_for_fys
from ..models_analytics import (ABATEMENT_UNITS, LEVERS, PROJECT_STATUSES, SCOPES, STATISTICS, EsgAbatementProject, EsgBenchmark,
                                EsgScenario)

router = APIRouter(prefix="/api/esg/analytics", tags=["esg-analytics"])
FLAG, MODULE = "ff_analytics", "ESG_STRATEGY"


def _dep(perm: str):
    base = require_esg(perm, MODULE)

    async def dep(ctx: EsgCtx = Depends(base)) -> EsgCtx:
        need_flag(ctx, FLAG)
        return ctx
    return dep


READ, EDIT, BENCH, ADMIN = _dep("ESG.READ"), _dep("ESG.STRATEGY"), _dep("ESG.BENCHMARK"), _dep("ESG.ADMIN")


def _bad(msg: str) -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, msg)


# ── projects ────────────────────────────────────────────────────────────────
class ProjectIn(BaseModel):
    name: str = Field(min_length=3, max_length=160)
    lever: str
    plantId: str | None = None
    scope: str | None = None
    capexInr: float = Field(ge=0)
    opexDeltaInr: float = 0.0
    annualAbatement: float = Field(gt=0)
    abatementUnit: str = "tCO2e"
    lifetimeYears: int = Field(ge=1, le=40)
    startYear: int = Field(ge=2015, le=2050)
    status: str = "IDEA"
    objectiveId: str | None = None
    benefitId: str | None = None
    note: str | None = Field(None, max_length=2000)

    @model_validator(mode="after")
    def _check(self):
        if self.lever not in LEVERS:
            raise ValueError(f"Lever is one of {', '.join(LEVERS)}.")
        if self.status not in PROJECT_STATUSES:
            raise ValueError(f"Status is one of {', '.join(PROJECT_STATUSES)}.")
        if self.abatementUnit not in ABATEMENT_UNITS:
            raise ValueError("Abatement is in tCO2e, kL or GJ.")
        if self.abatementUnit == "tCO2e" and self.scope not in SCOPES:
            raise ValueError("Say which scope a tCO2e project cuts: S1, S2 or S3.")
        if self.abatementUnit != "tCO2e":
            self.scope = None
        return self


def _sites_ok(ctx: EsgCtx, plant_id: str | None) -> None:
    if plant_id and not ctx.can_see_site(plant_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown site")


async def _links_ok(db: AsyncSession, ctx: EsgCtx, body: ProjectIn) -> None:
    if body.plantId and body.plantId not in await site_map(db, ctx.partition):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown site")
    if body.objectiveId:
        o = await db.get(M.EsgObjective, body.objectiveId)
        if o is None or o.partition != ctx.partition:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown objective")
    if body.benefitId:
        b = await db.get(EsgBenefit, body.benefitId)
        if b is None or b.partition != ctx.partition:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown benefit")


async def _project_out(db: AsyncSession, ctx: EsgCtx, rows: list[EsgAbatementProject]) -> list[dict]:
    r, _ = await S.rate(db, ctx.partition)
    sites = await site_map(db, ctx.partition)
    valid = await S.validation(db, ctx.partition, rows)
    objectives = {o.id: o for o in (await db.execute(select(M.EsgObjective).where(
        M.EsgObjective.id.in_([p.objectiveId for p in rows if p.objectiveId] or ["-"])))).scalars()}
    out = []
    for p in rows:
        cost = MC.cost_per_unit(p.capexInr, p.opexDeltaInr, p.annualAbatement, p.lifetimeYears, r)
        o = objectives.get(p.objectiveId)
        out.append({**S.project_dict(p), "leverLabel": LEVERS.get(p.lever, p.lever),
                    "siteCode": sites.get(p.plantId, {}).get("code"), "siteName": sites.get(p.plantId, {}).get("name"),
                    "costPerUnit": float(cost) if cost is not None else None,
                    "npvInr": float(MC.npv_cost(p.capexInr, p.opexDeltaInr, p.lifetimeYears, r)),
                    "validation": valid[p.id], "objective": {"id": o.id, "code": o.code, "name": o.name, "missionId": o.missionId} if o else None})
    return out


def _visible(ctx: EsgCtx, rows: list[EsgAbatementProject]) -> list[EsgAbatementProject]:
    return [p for p in rows if p.plantId is None or ctx.can_see_site(p.plantId)]


@router.get("/setup")
async def setup(ctx: EsgCtx = Depends(READ), db: AsyncSession = Depends(get_db)):
    _, pct = await S.rate(db, ctx.partition)
    sites = await site_map(db, ctx.partition)
    objectives = (await db.execute(select(M.EsgObjective).where(M.EsgObjective.partition == ctx.partition)
                                   .order_by(M.EsgObjective.code))).scalars().all()
    benefits = (await db.execute(select(EsgBenefit).where(EsgBenefit.partition == ctx.partition)
                                 .order_by(EsgBenefit.projectNo))).scalars().all()
    return {"discountRatePct": pct, "carbonPriceInr": await params.value(db, ctx.partition, "INTERNAL_CARBON_PRICE"),
            "gridTrendPct": await params.value(db, ctx.partition, "GRID_FACTOR_TREND"),
            "levers": [{"code": k, "label": v} for k, v in LEVERS.items()], "statuses": list(PROJECT_STATUSES),
            "units": list(ABATEMENT_UNITS), "scopes": list(SCOPES),
            "sites": [{"id": s["id"], "code": s["code"], "name": s["name"]} for pid, s in sites.items() if ctx.can_see_site(pid)],
            "objectives": [{"id": o.id, "code": o.code, "name": o.name} for o in objectives],
            "benefits": [{"id": b.id, "projectNo": b.projectNo, "title": b.title, "status": b.status} for b in benefits],
            "canEdit": ctx.has("ESG.STRATEGY")}


@router.get("/projects")
async def list_projects(status_: str | None = Query(None, alias="status"), plantId: str | None = None,
                        ctx: EsgCtx = Depends(READ), db: AsyncSession = Depends(get_db)):
    rows = _visible(ctx, await S.projects(db, ctx.partition))
    rows = [p for p in rows if (not status_ or p.status == status_) and (not plantId or p.plantId == plantId)]
    return {"items": await _project_out(db, ctx, rows)}


async def _next_code(db: AsyncSession, partition: str) -> str:
    n = (await db.execute(select(func.count()).select_from(EsgAbatementProject).where(EsgAbatementProject.partition == partition))).scalar_one()
    while True:
        n += 1
        code = f"P-{n:03d}"
        if not (await db.execute(select(EsgAbatementProject.id).where(EsgAbatementProject.partition == partition,
                                                                     EsgAbatementProject.code == code))).scalar_one_or_none():
            return code


@router.post("/projects")
@committed
async def add_project(body: ProjectIn, ctx: EsgCtx = Depends(EDIT), db: AsyncSession = Depends(get_db)):
    _sites_ok(ctx, body.plantId)
    await _links_ok(db, ctx, body)
    p = EsgAbatementProject(partition=ctx.partition, code=await _next_code(db, ctx.partition), **body.model_dump(),
                            source="MANUAL", createdById=ctx.user.id, updatedById=ctx.user.id)
    db.add(p)
    await db.flush()
    await audit(db, ctx.partition, ctx.user, "ABATEMENT_PROJECT_ADD", "EsgAbatementProject", p.id, None, after=S.project_dict(p))
    return (await _project_out(db, ctx, [p]))[0]


@router.put("/projects/{pid}")
@committed
async def edit_project(pid: str, body: ProjectIn, ctx: EsgCtx = Depends(EDIT), db: AsyncSession = Depends(get_db)):
    p = await db.get(EsgAbatementProject, pid)
    if p is None or p.partition != ctx.partition or (p.plantId and not ctx.can_see_site(p.plantId)):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown project")
    _sites_ok(ctx, body.plantId)
    await _links_ok(db, ctx, body)
    before = S.project_dict(p)
    for k, v in body.model_dump().items():
        setattr(p, k, v)
    p.updatedById = ctx.user.id
    p.needsSourceCheck = False if p.source == "MANUAL" else p.needsSourceCheck
    after = S.project_dict(p)
    changed = {k for k in after if before[k] != after[k]}
    if changed:
        await audit(db, ctx.partition, ctx.user, "ABATEMENT_PROJECT_EDIT", "EsgAbatementProject", p.id, None,
                    before={k: before[k] for k in changed}, after={k: after[k] for k in changed})
    return (await _project_out(db, ctx, [p]))[0]


# ── cost curve ──────────────────────────────────────────────────────────────
@router.get("/macc")
async def macc(unit: str = "tCO2e", status_: str | None = Query(None, alias="status"), plantId: str | None = None,
               ctx: EsgCtx = Depends(READ), db: AsyncSession = Depends(get_db)):
    if unit not in ABATEMENT_UNITS:
        raise _bad("Unit is tCO2e, kL or GJ.")
    rows = [p for p in _visible(ctx, await S.projects(db, ctx.partition)) if p.abatementUnit == unit and p.status != "DROPPED"
            and (not status_ or p.status == status_) and (not plantId or p.plantId == plantId)]
    r, pct = await S.rate(db, ctx.partition)
    out = MC.curve([S.project_dict(p) for p in rows], r, unit)
    details = {d["id"]: d for d in await _project_out(db, ctx, rows)}
    for b in out["bars"]:
        d = details[b["id"]]
        b.update({k: d[k] for k in ("code", "lever", "leverLabel", "siteCode", "siteName", "status", "validation", "objective",
                                     "capexInr", "opexDeltaInr", "lifetimeYears", "startYear", "scope")})
    carbon = await params.value(db, ctx.partition, "INTERNAL_CARBON_PRICE")
    return {**out, "discountRatePct": pct, "carbonPriceInr": carbon if unit == "tCO2e" else None,
            "method": "Cost per unit = net present cost (capex plus the yearly change in running cost, discounted at the company's rate) "
                      "÷ abatement over the project's life. Below zero, the project saves money. Bars are ordered from cheapest to dearest; "
                      "width is the yearly abatement."}


# ── scenarios ───────────────────────────────────────────────────────────────
class ScenarioIn(BaseModel):
    name: str = Field(min_length=3, max_length=120)
    description: str | None = Field(None, max_length=2000)
    baseFy: str | None = None
    assumptions: dict


async def _inputs(db: AsyncSession, ctx: EsgCtx, body: ScenarioIn) -> tuple[M.EsgCalculationRun, dict]:
    try:
        a = SC.normalise(body.assumptions)
        run, base = await S.base_year(db, ctx.partition, body.baseFy)
        rows = await S.projects(db, ctx.partition)
        known = {p.id for p in rows}
        if set(a["projectIds"]) - known:
            raise SC.ScenarioError("A chosen project does not exist.")
        tg = await S.targets(db, ctx.partition, a["horizonYear"])
        return run, SC.inputs_of(base, a, [S.project_dict(p) for p in rows], tg)
    except SC.ScenarioError as e:
        raise _bad(str(e)) from e


def _compute(inputs: dict) -> tuple[dict, str, str]:
    try:
        return SC.run(inputs)
    except SC.ScenarioError as e:
        raise _bad(str(e)) from e


def _scenario_out(s: EsgScenario, names: dict, *, outputs: bool = True, reproduced: bool | None = None) -> dict:
    out = {"id": s.id, "name": s.name, "description": s.description, "baseFy": s.baseFy, "baseRunId": s.baseRunId,
           "baseRunHash": s.baseRunHash, "horizonYear": s.horizonYear, "assumptions": s.assumptions, "inputsHash": s.inputsHash,
           "outputsHash": s.outputsHash, "engineVersion": s.engineVersion, "inBoardPack": s.inBoardPack,
           "archived": s.archivedAt is not None, "createdAt": s.createdAt.isoformat() if s.createdAt else None,
           "createdBy": names.get(s.createdById), "projects": len(s.assumptions.get("projectIds") or [])}
    if outputs:
        out["outputs"] = s.outputs
        out["projectsUsed"] = s.inputs.get("projects")
        out["base"] = s.inputs.get("base")
    if reproduced is not None:
        out["reproduced"] = reproduced
    return out


@router.post("/scenarios/preview")
async def preview(body: ScenarioIn, ctx: EsgCtx = Depends(READ), db: AsyncSession = Depends(get_db)):
    _, inputs = await _inputs(db, ctx, body)
    out, ih, oh = _compute(inputs)
    return {"outputs": out, "inputsHash": ih, "outputsHash": oh, "base": inputs["base"], "projectsUsed": inputs["projects"]}


@router.get("/scenarios")
async def list_scenarios(archived: bool = False, ctx: EsgCtx = Depends(READ), db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(EsgScenario).where(EsgScenario.partition == ctx.partition)
                             .order_by(EsgScenario.createdAt.desc()))).scalars().all()
    rows = [s for s in rows if archived or s.archivedAt is None]
    names = await user_names(db, {s.createdById for s in rows} - {None})
    return {"items": [_scenario_out(s, names, outputs=False) for s in rows]}


@router.post("/scenarios")
@committed
async def save_scenario(body: ScenarioIn, ctx: EsgCtx = Depends(EDIT), db: AsyncSession = Depends(get_db)):
    run, inputs = await _inputs(db, ctx, body)
    out, ih, oh = _compute(inputs)
    s = EsgScenario(partition=ctx.partition, name=body.name.strip(), description=body.description, baseRunId=run.id,
                    baseRunHash=run.outputsHash, baseFy=inputs["base"]["fy"], horizonYear=inputs["assumptions"]["horizonYear"],
                    assumptions=inputs["assumptions"], inputs=inputs, inputsHash=ih, outputs=out, outputsHash=oh,
                    engineVersion=SC.ENGINE_VERSION, createdById=ctx.user.id)
    db.add(s)
    await db.flush()
    await audit(db, ctx.partition, ctx.user, "SCENARIO_SAVE", "EsgScenario", s.id,
                {"name": s.name, "baseRunId": run.id, "inputsHash": ih, "outputsHash": oh})
    return _scenario_out(s, {ctx.user.id: ctx.user.name}, reproduced=True)


async def _scenario(db: AsyncSession, ctx: EsgCtx, sid: str) -> EsgScenario:
    s = await db.get(EsgScenario, sid)
    if s is None or s.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown scenario")
    return s


def _reproduce(s: EsgScenario) -> bool:
    """Recompute from the stored inputs: both hashes must come back the same, and the stored
    outputs must still be the ones their hash names."""
    try:
        _, ih, oh = SC.run(s.inputs)
    except SC.ScenarioError:
        return False
    return ih == s.inputsHash and oh == s.outputsHash and SC.digest(s.outputs) == s.outputsHash


@router.get("/scenarios/compare")
async def compare(ids: str, ctx: EsgCtx = Depends(READ), db: AsyncSession = Depends(get_db)):
    wanted = [i for i in ids.split(",") if i][:4]
    if len(wanted) < 2:
        raise _bad("Pick two to four scenarios to compare.")
    rows = [await _scenario(db, ctx, i) for i in wanted]
    names = await user_names(db, {s.createdById for s in rows} - {None})
    return {"items": [_scenario_out(s, names, reproduced=_reproduce(s)) for s in rows]}


@router.get("/scenarios/{sid}")
async def get_scenario(sid: str, ctx: EsgCtx = Depends(READ), db: AsyncSession = Depends(get_db)):
    s = await _scenario(db, ctx, sid)
    names = await user_names(db, {s.createdById} - {None})
    latest = (await runs_for_fys(db, ctx.partition, [s.baseFy])).get(s.baseFy)
    return {**_scenario_out(s, names, reproduced=_reproduce(s)), "baseRunIsLatest": latest == s.baseRunId}


class ScenarioPatch(BaseModel):
    inBoardPack: bool | None = None
    archived: bool | None = None


@router.patch("/scenarios/{sid}")
@committed
async def patch_scenario(sid: str, body: ScenarioPatch, ctx: EsgCtx = Depends(EDIT), db: AsyncSession = Depends(get_db)):
    s = await _scenario(db, ctx, sid)
    before = {"inBoardPack": s.inBoardPack, "archived": s.archivedAt is not None}
    if body.inBoardPack is not None:
        s.inBoardPack = body.inBoardPack
    if body.archived is not None:
        s.archivedAt = (s.archivedAt or datetime.now(timezone.utc)) if body.archived else None
    after = {"inBoardPack": s.inBoardPack, "archived": s.archivedAt is not None}
    if before != after:
        await audit(db, ctx.partition, ctx.user, "SCENARIO_EDIT", "EsgScenario", s.id, None, before=before, after=after)
    return _scenario_out(s, {}, outputs=False)


@router.get("/scenarios/{sid}/export.csv")
async def export_csv(sid: str, ctx: EsgCtx = Depends(READ), db: AsyncSession = Depends(get_db)):
    s = await _scenario(db, ctx, sid)
    out = s.outputs
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Scenario", s.name])
    w.writerow(["Base year", s.baseFy, "Run", s.baseRunId, "Run hash", s.baseRunHash or ""])
    w.writerow(["Inputs hash", s.inputsHash, "Outputs hash", s.outputsHash, "Engine", s.engineVersion])
    w.writerow([])
    w.writerow(["Financial year", "Series", "Unit", "Without projects", "With projects"])
    for y in out["years"]:
        for k in SC.SERIES:
            lab = out["labels"][k]
            w.writerow([y["fy"], lab["label"], lab["unit"], y["baseline"].get(k), y["scenario"].get(k)])
    safe = "".join(c if c.isalnum() else "-" for c in s.name)[:60]
    return Response(buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="scenario-{safe}.csv"'})


# ── cited benchmarks ────────────────────────────────────────────────────────
class BenchmarkIn(BaseModel):
    metricCode: str
    value: float
    unit: str = Field(min_length=1, max_length=40)
    statistic: str = "MEDIAN"
    periodLabel: str = Field(min_length=4, max_length=40)
    peerSet: str = Field(min_length=10, max_length=1000)
    peerCount: int | None = Field(None, ge=1)
    publisher: str = Field(min_length=2, max_length=200)
    title: str = Field(min_length=3, max_length=300)
    publicationYear: int = Field(ge=2000, le=2100)
    url: str | None = Field(None, max_length=500)
    locator: str | None = Field(None, max_length=120)
    accessedOn: date | None = None
    note: str | None = Field(None, max_length=1000)

    @model_validator(mode="after")
    def _check(self):
        if self.metricCode not in RESULTS:
            raise ValueError("Unknown metric.")
        if self.statistic not in STATISTICS:
            raise ValueError(f"Statistic is one of {', '.join(STATISTICS)}.")
        if self.url and not self.url.startswith(("https://", "http://")):
            raise ValueError("The link must start with https://.")
        if not self.url and not self.locator:
            raise ValueError("Give a link or the page or table where the figure is printed.")
        return self


def _bench_out(b: EsgBenchmark) -> dict:
    return {"id": b.id, "metricCode": b.metricCode, "metricLabel": RESULTS.get(b.metricCode, (b.metricCode,))[0], "value": b.value,
            "unit": b.unit, "statistic": b.statistic, "statisticLabel": STATISTICS.get(b.statistic, b.statistic),
            "periodLabel": b.periodLabel, "peerSet": b.peerSet, "peerCount": b.peerCount,
            "citation": {"publisher": b.publisher, "title": b.title, "publicationYear": b.publicationYear, "url": b.url,
                         "locator": b.locator, "accessedOn": b.accessedOn.isoformat() if b.accessedOn else None},
            "needsSourceCheck": b.needsSourceCheck, "note": b.note, "createdById": b.createdById}


async def cited_count(db: AsyncSession, partition: str) -> int:
    return (await db.execute(select(func.count()).select_from(EsgBenchmark).where(EsgBenchmark.partition == partition))).scalar_one()


@router.get("/benchmarks")
async def benchmarks(fy: str | None = None, ctx: EsgCtx = Depends(BENCH), db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(EsgBenchmark).where(EsgBenchmark.partition == ctx.partition)
                             .order_by(EsgBenchmark.metricCode, EsgBenchmark.publicationYear.desc()))).scalars().all()
    codes = sorted({b.metricCode for b in rows})
    own: dict[str, dict] = {}
    if codes:
        try:
            run, base = await S.base_year(db, ctx.partition, fy)
        except SC.ScenarioError:
            run, base = None, None
        if run is not None:
            R = M.EsgCalcResult
            for r in (await db.execute(select(R).where(R.runId == run.id, R.plantId.is_(None), R.periodMonth.is_(None),
                                                       R.fy == base["fy"], R.resultCode.in_(codes)))).scalars():
                own[r.resultCode] = {"value": r.value if r.computable is not False else None, "unit": r.unit, "resultId": r.id,
                                     "fy": base["fy"], "runHash": run.outputsHash}
    metrics = []
    for c in codes:
        metrics.append({"code": c, "label": RESULTS.get(c, (c,))[0], "own": own.get(c),
                        "benchmarks": [_bench_out(b) for b in rows if b.metricCode == c]})
    return {"count": len(rows), "metrics": metrics, "canAdd": ctx.has("ESG.ADMIN"), "userId": ctx.user.id,
            "metricOptions": [{"code": c, "label": v[0], "unit": v[1]} for c, v in RESULTS.items()],
            "statistics": [{"code": k, "label": v} for k, v in STATISTICS.items()]}


@router.post("/benchmarks")
@committed
async def add_benchmark(body: BenchmarkIn, ctx: EsgCtx = Depends(ADMIN), db: AsyncSession = Depends(get_db)):
    b = EsgBenchmark(partition=ctx.partition, **body.model_dump(), needsSourceCheck=True, createdById=ctx.user.id)
    db.add(b)
    await db.flush()
    await audit(db, ctx.partition, ctx.user, "BENCHMARK_ADD", "EsgBenchmark", b.id, None, after=_bench_out(b))
    return _bench_out(b)


class CheckIn(BaseModel):
    checked: bool


@router.post("/benchmarks/{bid}/checked")
@committed
async def check_benchmark(bid: str, body: CheckIn, ctx: EsgCtx = Depends(ADMIN), db: AsyncSession = Depends(get_db)):
    """Someone opened the source and found the figure where the citation says."""
    b = await db.get(EsgBenchmark, bid)
    if b is None or b.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown benchmark")
    if b.createdById == ctx.user.id and body.checked:
        raise HTTPException(status.HTTP_409_CONFLICT, "Someone other than the person who entered a figure checks it against its source.")
    before = b.needsSourceCheck
    b.needsSourceCheck = not body.checked
    await audit(db, ctx.partition, ctx.user, "BENCHMARK_SOURCE_CHECK", "EsgBenchmark", b.id, None,
                before={"needsSourceCheck": before}, after={"needsSourceCheck": b.needsSourceCheck})
    return _bench_out(b)
