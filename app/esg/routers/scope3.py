"""Scope 3 by line item (WS3): the 15 categories with their relevance screen, the
method ladder and data-quality score per category, line items, hotspots,
the mapping table, line batches with maker-checker approval, the GWP set and
the end-of-life split, and the narrative for BRSR and CDP.

Behind ``ff_scope3_v2``. Figures always come from a calculation run; nothing
here calculates for display. Changes that move figures of a closed year (an
approved batch, a mapping, the GWP set, the end-of-life split) are flagged and
wait for a restatement run.
"""

from __future__ import annotations

import csv
import io
from collections import defaultdict
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import get_db

from .. import models as M
from .. import models_scope3 as S
from ..access import EsgCtx, audit, require_esg
from ..calc import S3_ENGINES, diff_totals, pending_changes, run_calculation
from ..common import site_map, user_names
from ..flags import need_flag
from ..formatting import noun, num
from ..frameworks import runs_for_fys
from ..scope3 import gwp as G
from ..scope3.catalog import ACTIVITIES, CATEGORIES, EOL_ROUTES, METHOD_KEYS, METHOD_LABEL, METHOD_SHORT, UNITS
from ..scope3.service import activity_label, category_name, impact, line_out, raise_flags, relevance_by_fy, tenant_gwp

router = APIRouter(prefix="/api/esg/scope3/v2", tags=["esg-scope3"])
READ = "ESG.READ"
MAX_UPLOAD = 10 * 1024 * 1024
CONVERT = {("kg", "t"): 0.001, ("t", "kg"): 1000.0, ("kL", "L"): 1000.0, ("L", "kL"): 0.001, ("MWh", "kWh"): 1000.0}
BATCH_COLUMNS = ["category", "description", "supplier_code", "supplier_name", "material_group", "activity_type", "quantity", "unit",
                 "site_code", "region", "method_hint", "completeness"]
DQI_SCALE = "1 = supplier-specific, recent, local and verified (best) … 5 = spend-based estimate (worst)"


def _dep(perm: str | None):
    dep = require_esg(perm)

    async def inner(ctx: EsgCtx = Depends(dep)) -> EsgCtx:
        need_flag(ctx, "ff_scope3_v2")
        return ctx
    return inner


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _fys(db: AsyncSession, partition: str) -> list[str]:
    return sorted({p for (p,) in (await db.execute(select(M.EsgReportingPeriod.fy).where(M.EsgReportingPeriod.partition == partition))).all()})


async def closed_fys(db: AsyncSession, partition: str) -> set[str]:
    """Years whose twelve months are all locked."""
    rows = (await db.execute(select(M.EsgReportingPeriod.fy, func.count()).where(
        M.EsgReportingPeriod.partition == partition, M.EsgReportingPeriod.status.in_([M.PERIOD_LOCKED, M.PERIOD_RESTATED]))
        .group_by(M.EsgReportingPeriod.fy))).all()
    return {f for f, c in rows if c == 12}


async def _fy(db: AsyncSession, partition: str, fy: str | None) -> str:
    fys = await _fys(db, partition)
    if fy:
        if fy not in fys:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown financial year")
        return fy
    closed = sorted(await closed_fys(db, partition))
    return closed[-1] if closed else fys[-1]


async def _run(db: AsyncSession, partition: str, fy: str) -> M.EsgCalculationRun | None:
    rid = (await runs_for_fys(db, partition, [fy])).get(fy)
    return await db.get(M.EsgCalculationRun, rid) if rid else None


def _run_out(r: M.EsgCalculationRun | None) -> dict | None:
    if r is None:
        return None
    return {"id": r.id, "kind": r.kind, "title": r.title, "engineVersion": r.engineVersion, "createdAt": r.createdAt.isoformat(),
            "inputsHash": r.inputsHash, "outputsHash": r.outputsHash, "byLine": r.engineVersion in S3_ENGINES}


async def _results(db: AsyncSession, run: M.EsgCalculationRun, fy: str) -> dict[str, M.EsgCalcResult]:
    rows = (await db.execute(select(M.EsgCalcResult).where(
        M.EsgCalcResult.runId == run.id, M.EsgCalcResult.fy == fy, M.EsgCalcResult.plantId.is_(None), M.EsgCalcResult.periodMonth.is_(None),
        (M.EsgCalcResult.resultCode.like("GHG_S3_%")) | (M.EsgCalcResult.resultCode.like("S3_%"))))).scalars().all()
    return {r.resultCode: r for r in rows}


def _shares(res: dict, suffix: str) -> dict[str, float | None]:
    return {m: (res[f"S3_SHARE_{METHOD_SHORT[m]}_{suffix}"].value if f"S3_SHARE_{METHOD_SHORT[m]}_{suffix}" in res else None) for m in METHOD_KEYS}


@router.get("/overview")
async def overview(fy: str | None = None, ctx: EsgCtx = Depends(_dep(READ)), db: AsyncSession = Depends(get_db)):
    fy = await _fy(db, ctx.partition, fy)
    run = await _run(db, ctx.partition, fy)
    rel = (await relevance_by_fy(db, ctx.partition, [fy]))[fy]
    res = await _results(db, run, fy) if run else {}
    counts = {}
    if run is not None and run.engineVersion in S3_ENGINES:
        counts = {c: n for c, n in (await db.execute(select(S.EsgScope3LineResult.category, func.count()).where(
            S.EsgScope3LineResult.runId == run.id, S.EsgScope3LineResult.fy == fy).group_by(S.EsgScope3LineResult.category))).all()}
    cats = []
    for n, (name, side) in CATEGORIES.items():
        r = res.get(f"GHG_S3_C{n}")
        d = res.get(f"S3_DQI_C{n}")
        rv, just = rel.get(str(n)) or (S.UNDECIDED, None)
        cats.append({"n": n, "name": name, "side": side, "relevance": rv, "justification": just, "resultId": r.id if r else None,
                     "tco2e": r.value if r else None, "computable": bool(r and r.computable), "note": r.note if r else None,
                     "dqi": d.value if d else None, "dqiResultId": d.id if d else None, "shares": _shares(res, f"C{n}"), "lines": counts.get(n, 0)})
    tot = res.get("GHG_S3_TOTAL")
    dq = res.get("S3_DQI_TOTAL")
    pend = await pending_changes(db, ctx.partition, [fy])
    return {"fy": fy, "fys": await _fys(db, ctx.partition), "closed": fy in await closed_fys(db, ctx.partition), "run": _run_out(run),
            "lineItems": bool(run and run.engineVersion in S3_ENGINES), "categories": cats,
            "total": {"tco2e": tot.value if tot else None, "resultId": tot.id if tot else None, "note": tot.note if tot else None,
                      "dqi": dq.value if dq else None, "dqiResultId": dq.id if dq else None, "shares": _shares(res, "TOTAL")},
            "screened": sum(1 for c in cats if c["relevance"] != S.UNDECIDED), "relevant": sum(1 for c in cats if c["relevance"] == S.RELEVANT),
            "methods": [{"code": m, "label": METHOD_LABEL[m]} for m in METHOD_KEYS], "dqiScale": DQI_SCALE,
            "restatementPending": len(pend), "gwpSet": await tenant_gwp(db, ctx.partition),
            "canScreen": ctx.has("ESG.REPORT"), "canManage": ctx.has("ESG.FACTOR_MANAGE"),
            "canImport": ctx.has("ESG.VALUE_CHAIN") or ctx.has("ESG.IMPORT"), "canCheck": ctx.has("ESG.CHECK"),
            "canSettings": ctx.has("ESG.FACTOR_APPROVE")}


@router.get("/categories/{n}")
async def category(n: int, fy: str | None = None, ctx: EsgCtx = Depends(_dep(READ)), db: AsyncSession = Depends(get_db)):
    if n not in CATEGORIES:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown category")
    fy = await _fy(db, ctx.partition, fy)
    run = await _run(db, ctx.partition, fy)
    rel = (await relevance_by_fy(db, ctx.partition, [fy]))[fy].get(str(n)) or [S.UNDECIDED, None]
    res = await _results(db, run, fy) if run else {}
    lines = []
    if run is not None and run.engineVersion in S3_ENGINES:
        lines = (await db.execute(select(S.EsgScope3LineResult).where(S.EsgScope3LineResult.runId == run.id, S.EsgScope3LineResult.fy == fy,
                                                                     S.EsgScope3LineResult.category == n))).scalars().all()
        lines = sorted(lines, key=lambda r: (r.tco2e is None, -(r.tco2e or 0), r.lineKey))
    by_m: dict[str, dict] = {m: {"method": m, "label": METHOD_LABEL[m], "lines": 0, "tco2e": 0.0} for m in METHOD_KEYS}
    for x in lines:
        if x.method in by_m:
            by_m[x.method]["lines"] += 1
            by_m[x.method]["tco2e"] = round(by_m[x.method]["tco2e"] + (x.tco2e or 0), 6)
    r, d = res.get(f"GHG_S3_C{n}"), res.get(f"S3_DQI_C{n}")
    acts = [{"code": k, "label": v[0], "unit": v[1]} for k, v in ACTIVITIES.items() if v[2] == "S3" and (not v[3] or n in v[3])]
    return {"fy": fy, "n": n, "name": CATEGORIES[n][0], "side": CATEGORIES[n][1], "relevance": rel[0], "justification": rel[1],
            "run": _run_out(run), "resultId": r.id if r else None, "tco2e": r.value if r else None, "note": r.note if r else None,
            "dqi": d.value if d else None, "shares": _shares(res, f"C{n}"), "byMethod": list(by_m.values()),
            "lineCount": len(lines), "lines": [line_out(x) for x in lines[:1000]], "activities": acts}


class RelevanceIn(BaseModel):
    relevance: str = Field(pattern="^(RELEVANT|NOT_RELEVANT|UNDECIDED)$")
    justification: str | None = Field(None, max_length=2000)


@router.put("/relevance/{fy}/{n}")
async def set_relevance(fy: str, n: int, body: RelevanceIn, ctx: EsgCtx = Depends(_dep("ESG.REPORT")), db: AsyncSession = Depends(get_db)):
    if n not in CATEGORIES:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown category")
    if fy not in await _fys(db, ctx.partition):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown financial year")
    just = (body.justification or "").strip() or None
    if body.relevance == S.NOT_RELEVANT and (just is None or len(just) < 10):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Say why this category is not relevant, in at least 10 characters.")
    row = (await db.execute(select(S.EsgScope3Relevance).where(S.EsgScope3Relevance.partition == ctx.partition, S.EsgScope3Relevance.fy == fy,
                                                               S.EsgScope3Relevance.category == n))).scalar_one_or_none()
    before = {"relevance": row.relevance, "justification": row.justification} if row else None
    if row is None:
        row = S.EsgScope3Relevance(partition=ctx.partition, fy=fy, category=n)
        db.add(row)
    row.relevance, row.justification, row.updatedById, row.updatedAt = body.relevance, just, ctx.user.id, _now()
    await db.flush()
    await audit(db, ctx.partition, ctx.user, "S3_RELEVANCE", "EsgScope3Relevance", row.id, {"fy": fy, "category": n},
                before=before, after={"relevance": body.relevance, "justification": just}, reason=just)
    await db.commit()
    return {"fy": fy, "n": n, "relevance": row.relevance, "justification": row.justification}


# ── hotspots ────────────────────────────────────────────────────────────────
@router.get("/hotspots")
async def hotspots(fy: str | None = None, ctx: EsgCtx = Depends(_dep(READ)), db: AsyncSession = Depends(get_db)):
    fy = await _fy(db, ctx.partition, fy)
    run = await _run(db, ctx.partition, fy)
    if run is None or run.engineVersion not in S3_ENGINES:
        return {"fy": fy, "run": _run_out(run), "suppliers": [], "materials": [], "upgrades": [], "total": None}
    rows = (await db.execute(select(S.EsgScope3LineResult).where(S.EsgScope3LineResult.runId == run.id, S.EsgScope3LineResult.fy == fy,
                                                                S.EsgScope3LineResult.tco2e.is_not(None)))).scalars().all()
    total = sum(r.tco2e for r in rows) or 0.0
    sup: dict[str, dict] = {}
    mat: dict[str, dict] = {}
    up: dict[tuple, dict] = {}
    for r in rows:
        if r.partnerId or r.supplierName:
            k = r.partnerId or r.supplierName
            g = sup.setdefault(k, {"partnerId": r.partnerId, "name": r.supplierName or "Unnamed supplier", "tco2e": 0.0, "lines": 0,
                                   "methods": defaultdict(float), "categories": set()})
            g["tco2e"] += r.tco2e
            g["lines"] += 1
            g["methods"][r.method] += r.tco2e
            g["categories"].add(r.category)
        mk = r.materialGroup or activity_label(r.activityType) or "Other"
        g = mat.setdefault(mk, {"name": mk, "tco2e": 0.0, "lines": 0, "categories": set(), "methods": defaultdict(float)})
        g["tco2e"] += r.tco2e
        g["lines"] += 1
        g["categories"].add(r.category)
        g["methods"][r.method] += r.tco2e
        if r.method == "SPEND":
            uk = (r.category, r.partnerId or r.supplierName or "", mk)
            u = up.setdefault(uk, {"category": r.category, "partnerId": r.partnerId, "supplierName": r.supplierName, "material": mk, "tco2e": 0.0,
                                   "lines": 0})
            u["tco2e"] += r.tco2e
            u["lines"] += 1

    def fin(g: dict) -> dict:
        t = g["tco2e"]
        out = {**g, "tco2e": round(t, 6), "sharePct": round(t * 100 / total, 1) if total else None, "categories": sorted(g["categories"])}
        out["methods"] = {m: round(v * 100 / t, 1) if t else 0.0 for m, v in sorted(g["methods"].items())}
        out["mainMethod"] = max(g["methods"].items(), key=lambda kv: (kv[1], kv[0]))[0] if g["methods"] else None
        return out

    upgrades = []
    for u in sorted(up.values(), key=lambda u: (-u["tco2e"], u["material"]))[:20]:
        who = u["supplierName"]
        advice = (f"Ask {who} for its product carbon footprint or facility emissions (supplier-specific)" if who else
                  f"Collect quantities for {u['material']} (kg, tonne-km) to use average-data factors")
        upgrades.append({**u, "tco2e": round(u["tco2e"], 6), "sharePct": round(u["tco2e"] * 100 / total, 1) if total else None, "advice": advice})
    return {"fy": fy, "run": _run_out(run), "total": round(total, 6),
            "suppliers": [fin(g) for g in sorted(sup.values(), key=lambda g: (-g["tco2e"], g["name"]))[:20]],
            "materials": [fin(g) for g in sorted(mat.values(), key=lambda g: (-g["tco2e"], g["name"]))[:20]],
            "upgrades": upgrades}


# ── narrative ───────────────────────────────────────────────────────────────
@router.get("/narrative")
async def narrative(fy: str | None = None, ctx: EsgCtx = Depends(_dep(READ)), db: AsyncSession = Depends(get_db)):
    """The relevance screen and method mix in sentences, built from the run's figures only (no AI)."""
    o = await overview(fy=fy, ctx=ctx, db=db)
    cats, fy = o["categories"], o["fy"]
    rel = [c for c in cats if c["relevance"] == S.RELEVANT]
    notrel = [c for c in cats if c["relevance"] == S.NOT_RELEVANT]
    und = [c for c in cats if c["relevance"] == S.UNDECIDED]
    calc = [c for c in cats if c["tco2e"] is not None]
    paras = [f"For {fy}, {o['screened']} of the 15 GHG Protocol Scope 3 categories have been screened: {len(rel)} relevant, "
             f"{len(notrel)} not relevant" + (f" and {len(und)} not yet decided." if und else ".")]
    t = o["total"]
    if t["tco2e"] is not None:
        sh = t["shares"]
        mix = ", ".join(f"{METHOD_LABEL[m].lower()} {num(sh[m], 1)}%" for m in METHOD_KEYS if sh.get(m))
        paras.append(f"Scope 3 emissions are {num(t['tco2e'], 2)} tCO2e across {len(calc)} categories"
                     + (f" ({', '.join(f'Cat {c['n']}' for c in calc)})" if calc else "") + ". "
                     + (f"By method: {mix}. " if mix else "")
                     + (f"The emission-weighted data-quality score is {num(t['dqi'], 1)} on the GHG Protocol scale ({DQI_SCALE})." if t["dqi"] is not None else ""))
        top = sorted(calc, key=lambda c: -(c["tco2e"] or 0))[:3]
        if top:
            paras.append("The largest categories are " + "; ".join(
                f"Cat {c['n']} {c['name']} ({num(c['tco2e'], 2)} tCO2e, {num(c['tco2e'] * 100 / t['tco2e'], 1)}%)" for c in top if t["tco2e"]) + ".")
    else:
        paras.append("No Scope 3 figure has been calculated for this year yet.")
    if notrel:
        paras.append("Excluded as not relevant: " + "; ".join(f"Cat {c['n']} {c['name']}: {(c['justification'] or '').rstrip('. ')}" for c in notrel) + ".")
    gaps = [c for c in rel if c["tco2e"] is None]
    if gaps:
        paras.append("Relevant but not yet calculated: " + "; ".join(f"Cat {c['n']} {c['name']}" for c in gaps) + ".")
    return {"fy": fy, "runId": (o["run"] or {}).get("id"), "paragraphs": paras, "text": "\n\n".join(paras)}


# ── mapping table ───────────────────────────────────────────────────────────
async def flag_around(db: AsyncSession, ctx: EsgCtx, fys: list[str], before: list, reason: str, ref_id: str) -> tuple[list[dict], int]:
    """Diff the figures after a change against ``before``; flag the years already closed."""
    if not fys:
        return [], 0
    _, after, _, _ = await run_calculation(db, ctx.partition, fys, ctx.user.id, persist=False)
    diff = [d for d in diff_totals(before, after) if d["fy"] in fys]
    closed = await closed_fys(db, ctx.partition)
    flagged = await raise_flags(db, ctx.partition, [d for d in diff if d["fy"] in closed], reason, ref_id)
    return diff, flagged


async def _before(db: AsyncSession, ctx: EsgCtx, fys: list[str]) -> list:
    if not fys:
        return []
    _, before, _, _ = await run_calculation(db, ctx.partition, fys, ctx.user.id, persist=False)
    return before


@router.get("/mappings")
async def mappings(ctx: EsgCtx = Depends(_dep(READ)), db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(S.EsgScope3Mapping).where(S.EsgScope3Mapping.partition == ctx.partition)
                             .order_by(S.EsgScope3Mapping.category, S.EsgScope3Mapping.keyValue))).scalars().all()
    names = await user_names(db, {r.updatedById for r in rows} - {None})
    return [{"id": r.id, "category": r.category, "categoryName": category_name(r.category), "keyValue": r.keyValue, "activityType": r.activityType,
             "activityLabel": activity_label(r.activityType), "unit": ACTIVITIES.get(r.activityType, ("", ""))[1], "note": r.note,
             "updatedBy": names.get(r.updatedById), "updatedAt": r.updatedAt.isoformat() if r.updatedAt else None} for r in rows]


class MappingIn(BaseModel):
    category: int = Field(ge=1, le=15)
    keyValue: str = Field(min_length=1, max_length=120)
    activityType: str
    note: str | None = Field(None, max_length=500)


@router.put("/mappings")
async def put_mapping(body: MappingIn, ctx: EsgCtx = Depends(_dep("ESG.FACTOR_MANAGE")), db: AsyncSession = Depends(get_db)):
    act = ACTIVITIES.get(body.activityType)
    if act is None or act[2] != "S3" or (act[3] and body.category not in act[3]):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"{body.activityType} is not a Scope 3 activity of category {body.category}")
    key = body.keyValue.strip()
    rows = (await db.execute(select(S.EsgScope3Mapping).where(S.EsgScope3Mapping.partition == ctx.partition,
                                                              S.EsgScope3Mapping.category == body.category))).scalars().all()
    row = next((r for r in rows if r.keyValue.strip().lower() == key.lower()), None)
    fys = await _fys(db, ctx.partition)
    before_figs = await _before(db, ctx, fys)
    before = {"activityType": row.activityType, "note": row.note} if row else None
    if row is None:
        row = S.EsgScope3Mapping(partition=ctx.partition, category=body.category, keyValue=key)
        db.add(row)
    row.activityType, row.note, row.updatedById = body.activityType, body.note, ctx.user.id
    await db.flush()
    diff, flagged = await flag_around(db, ctx, fys, before_figs, "FACTOR_CHANGE", row.id)
    await audit(db, ctx.partition, ctx.user, "S3_MAPPING", "EsgScope3Mapping", row.id, {"category": body.category, "key": key, "changed": len(diff),
                                                                                         "flagged": flagged},
                before=before, after={"activityType": body.activityType, "note": body.note})
    await db.commit()
    return {"id": row.id, "changed": len(diff), "flagged": flagged, "restatementRequired": bool(flagged)}


@router.delete("/mappings/{mid}")
async def delete_mapping(mid: str, ctx: EsgCtx = Depends(_dep("ESG.FACTOR_MANAGE")), db: AsyncSession = Depends(get_db)):
    row = await db.get(S.EsgScope3Mapping, mid)
    if row is None or row.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Mapping not found")
    fys = await _fys(db, ctx.partition)
    before_figs = await _before(db, ctx, fys)
    snap = {"category": row.category, "keyValue": row.keyValue, "activityType": row.activityType}
    await db.delete(row)
    await db.flush()
    diff, flagged = await flag_around(db, ctx, fys, before_figs, "FACTOR_CHANGE", mid)
    await audit(db, ctx.partition, ctx.user, "S3_MAPPING_DELETE", "EsgScope3Mapping", mid, {"changed": len(diff), "flagged": flagged}, before=snap)
    await db.commit()
    return {"ok": True, "changed": len(diff), "flagged": flagged, "restatementRequired": bool(flagged)}


# ── line batches ────────────────────────────────────────────────────────────
def _can_import(ctx: EsgCtx) -> None:
    if not (ctx.has("ESG.VALUE_CHAIN") or ctx.has("ESG.IMPORT")):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Missing permission 'ESG.VALUE_CHAIN'")


def _batch_out(b: S.EsgScope3Batch, names: dict) -> dict:
    return {"id": b.id, "fy": b.fy, "name": b.name, "sourceType": b.sourceType, "sourceRef": b.sourceRef, "sha256": b.sha256, "status": b.status,
            "rowCount": b.rowCount, "rejectedCount": len(b.rejectedJson or []), "maker": names.get(b.makerId) or b.makerId, "makerId": b.makerId,
            "checker": names.get(b.checkerId), "decidedAt": b.decidedAt.isoformat() if b.decidedAt else None, "decisionNote": b.decisionNote,
            "createdAt": b.createdAt.isoformat() if b.createdAt else None}


@router.get("/batches")
async def batches(fy: str | None = None, ctx: EsgCtx = Depends(_dep(READ)), db: AsyncSession = Depends(get_db)):
    q = select(S.EsgScope3Batch).where(S.EsgScope3Batch.partition == ctx.partition)
    if fy:
        q = q.where(S.EsgScope3Batch.fy == fy)
    rows = (await db.execute(q.order_by(S.EsgScope3Batch.createdAt.desc()))).scalars().all()
    names = await user_names(db, ({b.makerId for b in rows} | {b.checkerId for b in rows}) - {None})
    return [_batch_out(b, names) for b in rows]


@router.get("/batches/template.csv")
async def batch_template(ctx: EsgCtx = Depends(_dep(READ))):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(BATCH_COLUMNS)
    w.writerow(["1", "Knitted fabric, PO 4500012345 (example)", "", "Example Fabrics", "Fabric", "", "250000", "INR", "", "IN", "", ""])
    w.writerow(["4", "Inbound yarn, road (example)", "", "", "", "freight.road", "1200", "tkm", "", "IN", "", "2"])
    return Response(buf.getvalue(), media_type="text/csv", headers={"Content-Disposition": 'attachment; filename="scope3-lines-template.csv"'})


@router.get("/batches/{bid}")
async def batch(bid: str, ctx: EsgCtx = Depends(_dep(READ)), db: AsyncSession = Depends(get_db)):
    b = await db.get(S.EsgScope3Batch, bid)
    if b is None or b.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Batch not found")
    lines = (await db.execute(select(S.EsgScope3Line).where(S.EsgScope3Line.batchId == b.id).order_by(S.EsgScope3Line.rowNo))).scalars().all()
    names = await user_names(db, {b.makerId, b.checkerId} - {None})
    sites = await site_map(db, ctx.partition)
    return {**_batch_out(b, names), "rejected": b.rejectedJson or [],
            "canDecide": ctx.has("ESG.CHECK") and b.status == S.B_SUBMITTED and b.makerId != ctx.user.id,
            "lines": [{"id": x.id, "rowNo": x.rowNo, "category": x.category, "description": x.description, "supplierName": x.supplierName,
                       "partnerId": x.partnerId, "materialGroup": x.materialGroup, "activityType": x.activityType,
                       "activityLabel": activity_label(x.activityType), "quantity": x.quantity, "unit": x.unit,
                       "siteCode": sites.get(x.plantId, {}).get("code") if x.plantId else None, "region": x.region, "methodHint": x.methodHint,
                       "completeness": x.completeness, "converted": (x.rawJson or {}).get("_converted")} for x in lines[:2000]]}


def _f(v) -> float | None:
    v = ("" if v is None else str(v)).strip().replace(",", "")
    return float(v) if v else None


async def parse_lines(db: AsyncSession, partition: str, fy: str, rows: list[dict]) -> tuple[list[dict], list[dict]]:
    """Rows into line values, and the rows refused with the reason."""
    partners: dict[str, M.ValueChainPartner] = {}
    for p in (await db.execute(select(M.ValueChainPartner).where(M.ValueChainPartner.partition == partition)
                               .order_by(M.ValueChainPartner.fyLabel))).scalars():
        if p.code.upper() not in partners or p.fyLabel == fy:
            partners[p.code.upper()] = p  # that year's record when there is one, else the latest
    sites = {(v.get("code") or "").upper(): k for k, v in (await site_map(db, partition)).items()}
    ok, bad = [], []
    for i, raw in enumerate(rows, start=2):
        r = {str(k).strip().lower(): ("" if v is None else str(v).strip()) for k, v in raw.items()}
        try:
            cat = int(float(r.get("category") or "0"))
            if cat not in CATEGORIES:
                raise ValueError("Category must be 1 to 15")
            q = _f(r.get("quantity"))
            if q is None or q < 0:
                raise ValueError("Quantity must be a number, zero or more")
            unit = r.get("unit") or ""
            unit = {"inr": "INR", "rs": "INR", "kgs": "kg", "tonne": "t", "tonnes": "t", "kl": "kL", "l": "L", "litre": "L", "mwh": "MWh",
                    "kwh": "kWh"}.get(unit.lower(), unit)
            at = r.get("activity_type") or None
            note = None
            if at:
                act = ACTIVITIES.get(at)
                if act is None or act[2] != "S3":
                    raise ValueError(f"Unknown Scope 3 activity '{at}'")
                if act[3] and cat not in act[3]:
                    raise ValueError(f"{act[0]} is not in category {cat}")
                if unit != act[1]:
                    k = CONVERT.get((unit, act[1]))
                    if k is None:
                        raise ValueError(f"{act[0]} is measured in {act[1]}; {unit or 'no unit'} cannot be converted")
                    note = f"{num(q, 6)} {unit} × {num(k, 6)} = {num(q * k, 6)} {act[1]}"
                    q, unit = round(q * k, 9), act[1]
            elif not r.get("material_group"):
                raise ValueError("Give the activity type, or a material group the mapping table knows")
            elif unit not in UNITS and unit not in ("MWh",):
                raise ValueError(f"Unknown unit '{unit}'")
            sc = (r.get("supplier_code") or "").upper()
            p = partners.get(sc) if sc else None
            if sc and p is None:
                raise ValueError(f"Unknown supplier code {sc}")
            st = (r.get("site_code") or "").upper()
            if st and st not in sites:
                raise ValueError(f"Unknown site code {st}")
            hint = (r.get("method_hint") or "").upper() or None
            if hint not in (None, "HYBRID"):
                raise ValueError("method_hint is empty or HYBRID")
            compl = int(float(r["completeness"])) if r.get("completeness") else None
            if compl is not None and not 1 <= compl <= 5:
                raise ValueError("completeness is 1 (complete) to 5")
        except ValueError as e:
            bad.append({"row": i, "reason": str(e)[:300], "values": {k: r.get(k) for k in BATCH_COLUMNS if r.get(k)}})
            continue
        ok.append(dict(rowNo=i, category=cat, description=(r.get("description") or None), partnerId=p.id if p else None,
                       supplierName=(p.name if p else None) or r.get("supplier_name") or None, materialGroup=r.get("material_group") or None,
                       activityType=at, quantity=q, unit=unit, plantId=sites.get(st) if st else None, region=(r.get("region") or "IN").upper(),
                       methodHint=hint, completeness=compl, rawJson={**{k: r.get(k) for k in BATCH_COLUMNS if r.get(k)}, **({"_converted": note} if note else {})}))
    return ok, bad


async def make_batch(db: AsyncSession, partition: str, fy: str, name: str, source_type: str, source_ref: str | None, maker_id: str | None,
                     content: bytes | None, ok: list[dict], bad: list[dict]) -> S.EsgScope3Batch:
    import hashlib

    b = S.EsgScope3Batch(partition=partition, fy=fy, name=name, sourceType=source_type, sourceRef=source_ref,
                         sha256=hashlib.sha256(content).hexdigest() if content else None, status=S.B_SUBMITTED, rowCount=len(ok),
                         rejectedJson=bad or None, makerId=maker_id)
    db.add(b)
    await db.flush()
    for x in ok:
        db.add(S.EsgScope3Line(partition=partition, batchId=b.id, fy=fy, **x))
    await db.flush()
    return b


@router.post("/batches/import")
async def import_batch(file: UploadFile = File(...), fy: str = Form(...), name: str | None = Form(None),
                       ctx: EsgCtx = Depends(_dep(None)), db: AsyncSession = Depends(get_db)):
    from .. import jobs
    from ..connectors.service import read_table

    _can_import(ctx)
    if fy not in await _fys(db, ctx.partition):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown financial year")
    content = await file.read()
    if len(content) > MAX_UPLOAD:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "The file is larger than 10 MB")
    try:
        cols, rows = read_table(content, file.filename or "lines.csv")
    except (jobs.Permanent, UnicodeDecodeError) as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(e) or "The file could not be read") from e
    low = {c.strip().lower() for c in cols}
    if missing := [c for c in ("category", "quantity", "unit") if c not in low]:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Missing {noun(len(missing), 'column')}: {', '.join(missing)}. Download the template for the layout.")
    if len(rows) > 50_000:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "At most 50,000 lines per file")
    ok, bad = await parse_lines(db, ctx.partition, fy, rows)
    if not ok:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, {"message": "No line in the file could be taken.", "rejected": bad[:50]})
    b = await make_batch(db, ctx.partition, fy, (name or file.filename or "Scope 3 lines").strip()[:160], "manual", file.filename, ctx.user.id,
                         content, ok, bad)
    await audit(db, ctx.partition, ctx.user, "S3_BATCH_SUBMIT", "EsgScope3Batch", b.id, {"fy": fy, "file": file.filename, "lines": len(ok),
                                                                                         "rejected": len(bad), "sha256": b.sha256})
    await db.commit()
    await db.refresh(b)
    return {**_batch_out(b, {}), "rejected": bad}


class DecideIn(BaseModel):
    note: str | None = Field(None, max_length=1000)


async def _decidable(db: AsyncSession, ctx: EsgCtx, bid: str) -> S.EsgScope3Batch:
    b = await db.get(S.EsgScope3Batch, bid)
    if b is None or b.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Batch not found")
    if b.status != S.B_SUBMITTED:
        raise HTTPException(status.HTTP_409_CONFLICT, "Only a batch waiting for approval can be decided")
    if b.makerId == ctx.user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "The person who sent this batch cannot also approve or return it")
    return b


@router.post("/batches/{bid}/approve")
async def approve_batch(bid: str, body: DecideIn, ctx: EsgCtx = Depends(_dep("ESG.CHECK")), db: AsyncSession = Depends(get_db)):
    b = await _decidable(db, ctx, bid)
    before = await _before(db, ctx, [b.fy])
    b.status, b.checkerId, b.decidedAt, b.decisionNote = S.B_APPROVED, ctx.user.id, _now(), body.note
    await db.flush()
    diff, flagged = await flag_around(db, ctx, [b.fy], before, "SCOPE3_DATA", b.id)
    await audit(db, ctx.partition, ctx.user, "S3_BATCH_APPROVE", "EsgScope3Batch", b.id, {"fy": b.fy, "lines": b.rowCount, "changed": len(diff),
                                                                                          "flagged": flagged},
                before={"status": S.B_SUBMITTED}, after={"status": S.B_APPROVED}, reason=body.note)
    await db.commit()
    names = await user_names(db, {b.makerId, b.checkerId} - {None})
    return {**_batch_out(b, names), "changed": len(diff), "flagged": flagged, "restatementRequired": bool(flagged), "diff": diff}


@router.post("/batches/{bid}/return")
async def return_batch(bid: str, body: DecideIn, ctx: EsgCtx = Depends(_dep("ESG.CHECK")), db: AsyncSession = Depends(get_db)):
    b = await _decidable(db, ctx, bid)
    if not (body.note or "").strip():
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Say what has to change")
    b.status, b.checkerId, b.decidedAt, b.decisionNote = S.B_RETURNED, ctx.user.id, _now(), body.note.strip()
    await audit(db, ctx.partition, ctx.user, "S3_BATCH_RETURN", "EsgScope3Batch", b.id, {"fy": b.fy},
                before={"status": S.B_SUBMITTED}, after={"status": S.B_RETURNED}, reason=b.decisionNote)
    await db.commit()
    names = await user_names(db, {b.makerId, b.checkerId} - {None})
    return _batch_out(b, names)


# ── GWP set and end-of-life split ───────────────────────────────────────────
async def _setting(db: AsyncSession, partition: str) -> M.EsgTenantSetting:
    return (await db.execute(select(M.EsgTenantSetting).where(M.EsgTenantSetting.partition == partition))).scalar_one()


def _eol(s: M.EsgTenantSetting) -> dict | None:
    return (s.settingsJson or {}).get("scope3Eol") if hasattr(s, "settingsJson") else None


@router.get("/settings")
async def get_settings(ctx: EsgCtx = Depends(_dep(READ)), db: AsyncSession = Depends(get_db)):
    s = await _setting(db, ctx.partition)
    return {"gwpSet": s.gwpSet or "AR5", "gwpSets": [{"code": k, "citation": G.CITATION.get(k), "gases": G.GWP[k]} for k in sorted(G.GWP)],
            "eol": _eol(s), "eolRoutes": list(EOL_ROUTES), "canEdit": ctx.has("ESG.FACTOR_APPROVE"),
            "gwpNote": "The GWP set turns gas amounts in library factors into CO2e. Scope 1 and 2 use the published factor set's CO2e values."}


class SettingsIn(BaseModel):
    gwpSet: str | None = Field(None, pattern="^(AR5|AR6)$")
    eol: dict[str, float] | None = None
    reason: str = Field(min_length=10, max_length=1000)


def _check_eol(eol: dict[str, float] | None) -> dict[str, float] | None:
    if not eol:
        return None
    if bad := [k for k in eol if k not in EOL_ROUTES]:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Unknown end-of-life route {', '.join(bad)}")
    if any(v < 0 for v in eol.values()) or abs(sum(eol.values()) - 100) > 0.01:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The end-of-life shares must add up to 100%.")
    return {k: float(eol[k]) for k in sorted(eol)}


class SettingsPreviewIn(BaseModel):
    gwpSet: str | None = Field(None, pattern="^(AR5|AR6)$")


@router.post("/settings/impact")
async def settings_impact(body: SettingsPreviewIn, ctx: EsgCtx = Depends(_dep(READ)), db: AsyncSession = Depends(get_db)):
    fys = await _fys(db, ctx.partition)
    if body.gwpSet:
        return await impact(db, ctx.partition, ctx.user.id, fys, {"gwp": body.gwpSet})
    raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Preview is for a GWP set change; save the end-of-life split to see its effect.")


@router.put("/settings")
async def put_settings(body: SettingsIn, ctx: EsgCtx = Depends(_dep("ESG.FACTOR_APPROVE")), db: AsyncSession = Depends(get_db)):
    s = await _setting(db, ctx.partition)
    eol = _check_eol(body.eol) if body.eol is not None else _eol(s)
    gwp = body.gwpSet or s.gwpSet or "AR5"
    before = {"gwpSet": s.gwpSet or "AR5", "eol": _eol(s)}
    if before == {"gwpSet": gwp, "eol": eol}:
        return {"gwpSet": gwp, "eol": eol, "changed": 0, "flagged": 0, "restatementRequired": False}
    fys = await _fys(db, ctx.partition)
    figs = await _before(db, ctx, fys)
    s.gwpSet = gwp
    s.settingsJson = {**(s.settingsJson or {}), "scope3Eol": eol}
    await db.flush()
    _, after, _, _ = await run_calculation(db, ctx.partition, fys, ctx.user.id, persist=False)
    diff = diff_totals(figs, after)
    reason = "GWP_CHANGE" if gwp != before["gwpSet"] else "FACTOR_CHANGE"
    flagged = await raise_flags(db, ctx.partition, diff, reason, "settings:scope3")
    await audit(db, ctx.partition, ctx.user, "S3_SETTINGS", "EsgTenantSetting", s.id, {"changed": len(diff), "flagged": flagged},
                before=before, after={"gwpSet": gwp, "eol": eol}, reason=body.reason.strip())
    await db.commit()
    return {"gwpSet": gwp, "eol": eol, "changed": len(diff), "flagged": flagged, "restatementRequired": bool(flagged), "diff": diff}
