"""Scope 3 by line item: what a calculation reads from the database, what it
keeps per run, and the impact preview of a factor or GWP change."""

from __future__ import annotations

from collections import defaultdict
from datetime import date

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession
from uuid import uuid4

from .. import models as M
from .. import models_scope3 as S
from ..access import fy_bounds
from .catalog import ACTIVITIES, CATEGORIES


def factor_row(f: S.EsgFactor) -> dict:
    """A library factor as the engine reads it (plain JSON, so it can be hashed and kept in the run manifest)."""
    return {"id": f.id, "code": f.code, "version": f.version, "name": f.name, "level": f.level, "at": f.activityType, "au": f.activityUnit,
            "cat": f.scope3Category, "region": f.region, "from": f.validFrom.isoformat(), "to": f.validTo.isoformat() if f.validTo else None,
            "source": f.source, "pid": f.partnerId, "plant": f.plantId, "kind": f.kind, "co2e": f.co2ePerUnit, "gases": f.gasesJson or {},
            "facility": f.facilityTco2e, "share": f.sharePct, "year": (f.publishedDate or f.validFrom).year, "verified": f.verified}


def approval_effect(candidate: S.EsgFactor, approved: list[S.EsgFactor]) -> dict[str, date | None | str]:
    """What approving ``candidate`` does to the approved versions of the same factor:
    a version starting on or after it is retired; one running past its start is cut short."""
    out: dict[str, date | None | str] = {}
    for p in approved:
        if p.code != candidate.code or p.id == candidate.id:
            continue
        if p.validFrom >= candidate.validFrom:
            out[p.id] = "retire"
        elif p.validTo is None or p.validTo > candidate.validFrom:
            out[p.id] = candidate.validFrom
    return out


async def tenant_gwp(db: AsyncSession, partition: str) -> str:
    s = (await db.execute(select(M.EsgTenantSetting).where(M.EsgTenantSetting.partition == partition))).scalar_one_or_none()
    return (s.gwpSet if s and s.gwpSet else "AR5")


async def relevance_by_fy(db: AsyncSession, partition: str, fys: list[str]) -> dict[str, dict[str, list]]:
    """Relevance per year and category; a category not screened for a year keeps the latest earlier year's screen."""
    rows = (await db.execute(select(S.EsgScope3Relevance).where(S.EsgScope3Relevance.partition == partition))).scalars().all()
    by_cat: dict[str, list[tuple[str, list]]] = defaultdict(list)
    for r in rows:
        by_cat[str(r.category)].append((r.fy, [r.relevance, r.justification]))
    out = {}
    for fy in fys:
        cur = {}
        for cat, entries in by_cat.items():
            earlier = sorted((e for e in entries if e[0] <= fy), key=lambda e: e[0])
            if earlier:
                cur[cat] = earlier[-1][1]
        out[fy] = dict(sorted(cur.items(), key=lambda kv: int(kv[0])))
    return out


async def extras(db: AsyncSession, partition: str, fys: list[str], overrides, change: dict | None = None) -> dict:
    """Everything engine 2 needs besides the version 1 inputs.

    ``change`` previews a change without making it: ``{"add": [factor_row], "cut": {id: date|"retire"}, "gwp": "AR6"}``."""
    change = change or {}
    facs = (await db.execute(select(S.EsgFactor).where(S.EsgFactor.partition == partition, S.EsgFactor.status == S.F_APPROVED,
                                                       S.EsgFactor.scope == "S3").order_by(S.EsgFactor.id))).scalars().all()
    rows = []
    for f in facs:
        r = factor_row(f)
        cut = (change.get("cut") or {}).get(f.id)
        if cut == "retire":
            continue
        if isinstance(cut, date):
            r["to"] = cut.isoformat()
        rows.append(r)
    rows += list(change.get("add") or [])
    lines = (await db.execute(select(S.EsgScope3Line, S.EsgScope3Batch.sourceType).join(S.EsgScope3Batch, S.EsgScope3Batch.id == S.EsgScope3Line.batchId)
                              .where(S.EsgScope3Line.partition == partition, S.EsgScope3Line.fy.in_(fys), S.EsgScope3Batch.status == S.B_APPROVED)
                              .order_by(S.EsgScope3Line.id))).all()
    maps = (await db.execute(select(S.EsgScope3Mapping).where(S.EsgScope3Mapping.partition == partition))).scalars().all()
    mappings: dict[str, dict[str, str]] = defaultdict(dict)
    for m in maps:
        mappings[str(m.category)][m.keyValue.strip().lower()] = m.activityType
    pids = sorted({o.partner_id for o in overrides})
    partner_fy = {}
    if pids:
        partner_fy = {p: fy for p, fy in (await db.execute(select(M.ValueChainPartner.id, M.ValueChainPartner.fyLabel).where(
            M.ValueChainPartner.partition == partition, M.ValueChainPartner.id.in_(pids)))).all()}
    named = sorted(set(pids) | {r["pid"] for r in rows if r.get("pid")} | {x.partnerId for x, _src in lines if x.partnerId})
    partner_code = {}
    if named:
        partner_code = {p: c for p, c in (await db.execute(select(M.ValueChainPartner.id, M.ValueChainPartner.code).where(
            M.ValueChainPartner.partition == partition, M.ValueChainPartner.id.in_(named)))).all()}
    setting = (await db.execute(select(M.EsgTenantSetting).where(M.EsgTenantSetting.partition == partition))).scalar_one_or_none()
    eol = ((setting.settingsJson or {}).get("scope3Eol") if setting else None) or None
    return {
        "gwp": change.get("gwp") or await tenant_gwp(db, partition),
        "factors": rows,
        "lines": [{"id": x.id, "fy": x.fy, "cat": x.category, "at": x.activityType, "q": x.quantity, "u": x.unit, "desc": x.description,
                   "mg": x.materialGroup, "pid": x.partnerId, "sup": x.supplierName, "plant": x.plantId, "region": x.region,
                   "src": src, "hint": x.methodHint, "compl": x.completeness} for x, src in lines],
        "mappings": {k: dict(sorted(v.items())) for k, v in sorted(mappings.items())},
        "relevance": await relevance_by_fy(db, partition, fys),
        "partnerFy": dict(sorted(partner_fy.items())),
        "partnerCode": dict(sorted(partner_code.items())),
        "eol": eol,
    }


async def persist_lines(db: AsyncSession, run: M.EsgCalculationRun, inp) -> int:
    """Keep what each line came to in this run."""
    from ..calc_v2 import line_outputs

    outs = line_outputs(inp)
    pids = sorted({o.line.pid for o in outs if o.line.pid})
    names = {}
    if pids:
        names = dict((await db.execute(select(M.ValueChainPartner.id, M.ValueChainPartner.name).where(M.ValueChainPartner.id.in_(pids)))).all())
    rows = [dict(id=uuid4().hex, runId=run.id, partition=run.partition, lineKey=o.line.key, fy=o.line.fy, category=o.line.cat,
                 activityType=o.line.at, description=o.line.desc, partnerId=o.line.pid, supplierName=o.line.sup or names.get(o.line.pid),
                 materialGroup=o.line.mg, quantity=o.line.q, unit=o.line.u,
                 factorId=o.factor.id if o.factor is not None and o.factor.real else None,
                 factorLabel=o.factor.label if o.factor is not None else ("Reported by the supplier" if o.line.reported is not None else None),
                 method=o.method, tco2e=o.t, dqi=o.dqi, dqiJson=o.parts or None, recordIds=list(o.line.records) or None, note=o.note)
            for o in outs]
    for i in range(0, len(rows), 2000):
        await db.execute(insert(S.EsgScope3LineResult), rows[i:i + 2000])
    return len(rows)


def library_out(f: S.EsgFactor) -> dict:
    return {"id": f.id, "code": f.code, "version": f.version, "name": f.name, "source": f.source, "sourceVersion": f.sourceVersion,
            "level": f.level, "region": f.region, "activityType": f.activityType, "activityLabel": activity_label(f.activityType),
            "activityUnit": f.activityUnit, "scope": f.scope, "scope3Category": f.scope3Category, "kind": f.kind,
            "co2ePerUnit": f.co2ePerUnit, "gases": f.gasesJson or {}, "facilityTco2e": f.facilityTco2e, "sharePct": f.sharePct,
            "validFrom": f.validFrom.isoformat(), "validTo": f.validTo.isoformat() if f.validTo else None,
            "publishedDate": f.publishedDate.isoformat() if f.publishedDate else None, "citation": f.citation, "citationUrl": f.citationUrl,
            "licenceNote": f.licenceNote, "verified": f.verified, "status": f.status, "partnerId": f.partnerId, "plantId": f.plantId}


def line_out(x: S.EsgScope3LineResult) -> dict:
    return {"id": x.id, "lineKey": x.lineKey, "fy": x.fy, "category": x.category, "activityType": x.activityType,
            "activityLabel": activity_label(x.activityType), "description": x.description, "partnerId": x.partnerId,
            "supplierName": x.supplierName, "materialGroup": x.materialGroup, "quantity": x.quantity, "unit": x.unit,
            "factorId": x.factorId, "factorLabel": x.factorLabel, "method": x.method, "tco2e": x.tco2e, "dqi": x.dqi,
            "dqiParts": x.dqiJson, "note": x.note}


def category_of(code: str) -> int | None:
    """The Scope 3 category a result code belongs to (GHG_S3_C4, S3_DQI_C4, S3_SHARE_SPEND_C4), else None."""
    if code.startswith("GHG_S3_C") or (code.startswith("S3_") and "_C" in code):
        tail = code.rsplit("_C", 1)[-1]
        return int(tail) if tail.isdigit() else None
    return None


async def lineage_extra(db: AsyncSession, run: M.EsgCalculationRun, x: M.EsgCalcResult) -> dict:
    """For a Scope 3 result of an engine 2 run: the library factors it used and its line items.
    For the Scope 3 total: what each category came to."""
    from ..calc import S3_ENGINES

    if run.engineVersion not in S3_ENGINES or not (x.resultCode.startswith("GHG_S3_") or x.resultCode.startswith("S3_")):
        return {}
    lib = (await db.execute(select(S.EsgFactor).where(S.EsgFactor.id.in_(x.factorIds or ["-"])))).scalars().all()
    out: dict = {"libraryFactors": [library_out(f) for f in sorted(lib, key=lambda f: (f.code, f.version))]}
    cat = category_of(x.resultCode)
    q = select(S.EsgScope3LineResult).where(S.EsgScope3LineResult.runId == run.id, S.EsgScope3LineResult.fy == x.fy)
    if cat is not None:
        rows = (await db.execute(q.where(S.EsgScope3LineResult.category == cat))).scalars().all()
        rows = sorted(rows, key=lambda r: (r.tco2e is None, -(r.tco2e or 0), r.lineKey))
        out |= {"scope3Category": {"n": cat, "name": category_name(cat)}, "scope3LineCount": len(rows),
                "scope3Lines": [line_out(r) for r in rows[:500]]}
    else:
        rows = (await db.execute(q)).scalars().all()
        by: dict[int, dict] = {}
        for r in rows:
            g = by.setdefault(r.category, {"n": r.category, "name": category_name(r.category), "lines": 0, "tco2e": 0.0, "missing": 0})
            g["lines"] += 1
            if r.tco2e is None:
                g["missing"] += 1
            else:
                g["tco2e"] = round(g["tco2e"] + r.tco2e, 6)
        out |= {"scope3LineCount": len(rows), "scope3Categories": [by[k] for k in sorted(by)]}
    return out


def affected_fys(all_fys: list[str], valid_from: date, valid_to: date | None) -> list[str]:
    """Years whose last month falls in the factor's validity (the month a year's factor is chosen for)."""
    return [fy for fy in all_fys if valid_from <= fy_bounds(fy)[1] and (valid_to is None or fy_bounds(fy)[1] < valid_to)]


async def impact(db: AsyncSession, partition: str, user_id: str, fys: list[str], change: dict) -> dict:
    """What a change would do to the figures, without changing anything:
    ``{"fys", "diff": [...], "changed": n, "summary": "..."}``."""
    from ..calc import diff_totals, run_calculation

    if not fys:
        return {"fys": [], "diff": [], "changed": 0, "summary": "No reporting year falls in this factor's validity, so no figure changes."}
    _, before, _, _ = await run_calculation(db, partition, fys, user_id, persist=False)
    _, after, _, _ = await run_calculation(db, partition, fys, user_id, persist=False, s3_change=change)
    diff = [d for d in diff_totals(before, after) if d["fy"] in fys]
    tco2e = [d for d in diff if d["unit"] == "tCO2e" and d["before"] is not None and d["after"] is not None]
    b = sum(d["before"] for d in tco2e if d["resultCode"] == "GHG_S3_TOTAL")
    a = sum(d["after"] for d in tco2e if d["resultCode"] == "GHG_S3_TOTAL")
    pct = round((a - b) * 100 / b, 1) if b else None
    if not diff:
        summary = "No calculated figure would change."
    elif pct is not None:
        summary = f"This change would restate {len(diff)} results; Scope 3 total {'+' if pct >= 0 else ''}{pct}%."
    else:
        summary = f"This change would restate {len(diff)} results."
    return {"fys": fys, "diff": diff, "changed": len(diff), "scope3Before": b or None, "scope3After": a or None, "scope3Pct": pct, "summary": summary}


async def raise_flags(db: AsyncSession, partition: str, diff: list[dict], reason: str, ref_id: str) -> int:
    """Mark the figures a change affects. They wait for a restatement run, which resolves them."""
    for d in diff:
        db.add(M.EsgDisclosureFlag(partition=partition, fy=d["fy"], resultCode=d["resultCode"], reason=reason, refId=ref_id,
                                   beforeValue=d["before"], afterValue=d["after"]))
    return len(diff)


def category_name(n: int) -> str:
    return CATEGORIES[n][0]


def activity_label(at: str | None) -> str | None:
    return ACTIVITIES[at][0] if at in ACTIVITIES else at
