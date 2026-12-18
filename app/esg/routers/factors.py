"""Factor library (WS3): every factor with its source, version, validity and citation,
custom factors with maker-checker approval, CSV import and the impact preview.

Behind ``ff_scope3_v2``. Reading needs ESG.READ; drafting needs ESG.FACTOR_MANAGE;
approving, returning and retiring need ESG.FACTOR_APPROVE and a different person
from the one who drafted the factor. Approving a Scope 3 factor never changes a
final run: the figures it moves are flagged, and the next run has to be a
restatement (see ``calc.RestatementRequired``).
"""

from __future__ import annotations

import csv
import io
import re
from datetime import date, datetime, timezone

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import get_db

from .. import models as M
from .. import models_scope3 as S
from ..access import EsgCtx, audit, fy_bounds, require_esg
from ..common import site_map, user_names
from ..flags import need_flag
from ..formatting import noun
from ..scope3 import gwp as G
from ..scope3.catalog import ACTIVITIES, CATEGORIES, UNITS
from ..scope3.service import approval_effect, factor_row, impact, library_out, raise_flags

router = APIRouter(prefix="/api/esg/factors/library", tags=["esg-factors"])
READ, MANAGE, APPROVE = "ESG.READ", "ESG.FACTOR_MANAGE", "ESG.FACTOR_APPROVE"
SOURCE_LABEL = {"CEA": "Central Electricity Authority (India)", "IPCC": "IPCC 2006 Guidelines", "DEFRA": "UK DEFRA / DESNZ",
                "GHG_PROTOCOL": "GHG Protocol", "EEIO": "India EEIO (Exiobase-derived)", "SUPPLIER": "Supplier-specific", "CUSTOM": "Custom"}
LEVEL_LABEL = {"SUPPLIER": "Supplier-specific", "SITE": "Site-specific", "NATIONAL": "National (for the period)", "DEFAULT": "Default (IPCC, DEFRA, EEIO)"}
CODE_RE = re.compile(r"^[A-Z0-9][A-Z0-9._-]{1,63}$")
# A citation that still says what to check: "To confirm: …" (older rows: "TODO").
PENDING_CITATION = re.compile(r"^\s*to confirm\b|\bTODO\b", re.I)
MAX_UPLOAD = 5 * 1024 * 1024
CSV_COLUMNS = ["code", "name", "source", "source_version", "region", "activity_type", "activity_unit", "scope", "scope3_category", "level",
               "supplier_code", "site_code", "kind", "co2e_per_unit", "gas_co2", "gas_ch4", "gas_n2o", "facility_tco2e", "share_pct",
               "valid_from", "valid_to", "published_date", "citation", "citation_url", "licence_note", "verified"]


def _dep(perm: str):
    dep = require_esg(perm)

    async def inner(ctx: EsgCtx = Depends(dep)) -> EsgCtx:
        need_flag(ctx, "ff_scope3_v2")
        return ctx
    return inner


def _now() -> datetime:
    return datetime.now(timezone.utc)


def needs_check(citation: str | None) -> bool:
    return not (citation or "").strip() or bool(PENDING_CITATION.search(citation or ""))


class FactorIn(BaseModel):
    code: str | None = Field(None, max_length=64)
    name: str = Field(min_length=3, max_length=200)
    source: str = Field("CUSTOM", pattern="^(" + "|".join(S.SOURCES) + ")$")
    sourceVersion: str | None = Field(None, max_length=80)
    region: str = Field("IN", pattern=r"^(GLOBAL|[A-Z]{2}(-[A-Z]{2,3})?)$")
    activityType: str = Field(min_length=1, max_length=60)
    activityUnit: str = Field(min_length=1, max_length=20)
    scope: str = Field("S3", pattern="^(S1|S2|S3)$")
    scope3Category: int | None = Field(None, ge=1, le=15)
    level: str = Field("DEFAULT", pattern="^(" + "|".join(S.LEVELS) + ")$")
    partnerId: str | None = None
    plantId: str | None = None
    kind: str = Field("PER_UNIT", pattern="^(PER_UNIT|ALLOCATION)$")
    co2ePerUnit: float | None = Field(None, ge=0)
    gases: dict[str, float] | None = None
    facilityTco2e: float | None = Field(None, ge=0)
    sharePct: float | None = Field(None, gt=0, le=100)
    validFrom: date
    validTo: date | None = None
    publishedDate: date | None = None
    citation: str = Field(min_length=3, max_length=2000)
    citationUrl: str | None = Field(None, max_length=500, pattern=r"^(https?://\S+)?$")
    licenceNote: str | None = Field(None, max_length=1000)
    verified: bool = False
    supersedesId: str | None = None


async def check_factor(db: AsyncSession, partition: str, b: FactorIn) -> list[str]:
    """Everything wrong with a factor, in words a person can act on."""
    errs: list[str] = []
    if b.code and not CODE_RE.match(b.code):
        errs.append("The code takes capital letters, digits, dot, dash and underscore.")
    if b.activityType != "*" and b.activityType not in ACTIVITIES:
        errs.append(f"Unknown activity '{b.activityType}'.")
    elif b.activityType == "*" and b.level != "SUPPLIER":
        errs.append("Only a supplier-specific factor can cover every activity of that supplier.")
    act = ACTIVITIES.get(b.activityType)
    if act:
        if b.kind == "PER_UNIT" and b.activityUnit != act[1]:
            errs.append(f"{act[0]} is measured in {act[1]}, not {b.activityUnit}.")
        if b.scope != act[2]:
            errs.append(f"{act[0]} is a Scope {act[2][1]} activity.")
        if b.scope3Category is not None and act[3] and b.scope3Category not in act[3]:
            errs.append(f"{act[0]} belongs to category {', '.join(str(c) for c in act[3])}, not {b.scope3Category}.")
    elif b.activityUnit not in UNITS:
        errs.append(f"Unknown unit '{b.activityUnit}'.")
    if b.scope != "S3" and b.scope3Category is not None:
        errs.append("A Scope 1 or 2 factor has no Scope 3 category.")
    if b.validTo is not None and b.validTo <= b.validFrom:
        errs.append("Valid to must be after valid from.")
    if b.kind == "PER_UNIT":
        if b.co2ePerUnit is None and not b.gases and not needs_check(b.citation):
            errs.append("Give the value as kg CO2e per unit or as kg of each gas per unit.")
        if b.gases:
            known = set(G.GWP["AR5"]) | set(G.GWP["AR6"])
            if bad := sorted(k for k in b.gases if k not in known):
                errs.append(f"Unknown gas {', '.join(bad)}.")
            if any(v < 0 for v in b.gases.values()):
                errs.append("A gas amount cannot be negative.")
    else:
        if b.level != "SUPPLIER":
            errs.append("Allocation is for a supplier's facility total.")
        if (b.facilityTco2e is None or b.sharePct is None) and not needs_check(b.citation):
            errs.append("Allocation needs the facility total (tCO2e) and the company's share of its output (%).")
    if b.level == "SUPPLIER":
        if not b.partnerId:
            errs.append("A supplier-specific factor names the supplier.")
        elif (await db.execute(select(M.ValueChainPartner.id).where(M.ValueChainPartner.partition == partition,
                                                                     M.ValueChainPartner.id == b.partnerId))).scalar_one_or_none() is None:
            errs.append("Unknown supplier.")
    elif b.partnerId:
        errs.append("Only a supplier-specific factor names a supplier.")
    if b.level == "SITE":
        if not b.plantId or b.plantId not in await site_map(db, partition):
            errs.append("A site-specific factor names one of the company's sites.")
    elif b.plantId:
        errs.append("Only a site-specific factor names a site.")
    return errs


async def _get(db: AsyncSession, ctx: EsgCtx, fid: str) -> S.EsgFactor:
    f = await db.get(S.EsgFactor, fid)
    if f is None or f.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Factor not found")
    return f


async def _out(db: AsyncSession, f: S.EsgFactor, names: dict | None = None, partners: dict | None = None, sites: dict | None = None) -> dict:
    names = names if names is not None else await user_names(db, {f.makerId, f.checkerId} - {None})
    if partners is None:
        partners = {}
        if f.partnerId:
            p = await db.get(M.ValueChainPartner, f.partnerId)
            partners = {p.id: p} if p else {}
    sites = sites if sites is not None else await site_map(db, f.partition)
    p = partners.get(f.partnerId) if f.partnerId else None
    kg, why = (f.co2ePerUnit, None) if f.co2ePerUnit is not None else (G.co2e(f.gasesJson, "AR5") if f.gasesJson else (None, None))
    kg6, _ = (f.co2ePerUnit, None) if f.co2ePerUnit is not None else (G.co2e(f.gasesJson, "AR6") if f.gasesJson else (None, None))
    return {**library_out(f), "sourceLabel": SOURCE_LABEL.get(f.source, f.source), "levelLabel": LEVEL_LABEL.get(f.level, f.level),
            "scope3CategoryName": CATEGORIES[f.scope3Category][0] if f.scope3Category else None,
            "partnerName": p.name if p else None, "partnerCode": p.code if p else None,
            "siteName": sites.get(f.plantId, {}).get("name") if f.plantId else None,
            "co2eAr5": kg, "co2eAr6": kg6, "gwpNote": why,
            "maker": names.get(f.makerId) or (f.makerId if f.makerId and ":" in f.makerId else None), "makerId": f.makerId,
            "checker": names.get(f.checkerId), "checkerId": f.checkerId,
            "submittedAt": f.submittedAt.isoformat() if f.submittedAt else None, "decidedAt": f.decidedAt.isoformat() if f.decidedAt else None,
            "decisionNote": f.decisionNote, "impact": f.impactJson, "supersedesId": f.supersedesId,
            "needsSourceCheck": f.status == S.F_CHECK, "usedByScope3": f.scope == "S3",
            "createdAt": f.createdAt.isoformat() if f.createdAt else None, "updatedAt": f.updatedAt.isoformat() if f.updatedAt else None}


@router.get("/meta")
async def meta(ctx: EsgCtx = Depends(_dep(READ)), db: AsyncSession = Depends(get_db)):
    partners = (await db.execute(select(M.ValueChainPartner).where(M.ValueChainPartner.partition == ctx.partition)
                                 .order_by(M.ValueChainPartner.name, M.ValueChainPartner.fyLabel.desc()))).scalars().all()
    seen, sup = set(), []
    for p in partners:  # one entry per supplier: its latest year's record
        if p.code not in seen:
            seen.add(p.code)
            sup.append({"id": p.id, "code": p.code, "name": p.name, "fy": p.fyLabel, "category": p.category})
    sites = await site_map(db, ctx.partition)
    return {"sources": [{"code": c, "label": SOURCE_LABEL[c]} for c in S.SOURCES],
            "levels": [{"code": c, "label": LEVEL_LABEL[c]} for c in S.LEVELS],
            "activities": [{"code": k, "label": v[0], "unit": v[1], "scope": v[2], "categories": list(v[3])} for k, v in ACTIVITIES.items()],
            "categories": [{"n": n, "name": v[0], "side": v[1]} for n, v in CATEGORIES.items()],
            "units": list(UNITS), "gases": sorted(set(G.GWP["AR5"]) | set(G.GWP["AR6"])), "gwpSets": sorted(G.GWP), "gwpCitation": G.CITATION,
            "suppliers": sup, "sites": [{"id": k, "code": v.get("code"), "name": v.get("name")} for k, v in sorted(sites.items(), key=lambda kv: kv[1].get("code") or "")],
            "statuses": list(S.F_STATUSES), "csvColumns": CSV_COLUMNS,
            "canManage": ctx.has(MANAGE), "canApprove": ctx.has(APPROVE)}


@router.get("")
async def list_factors(status_: str | None = Query(None, alias="status"), source: str | None = None, scope: str | None = None,
                       category: int | None = None, activityType: str | None = None, q: str | None = None, latest: bool = False,
                       ctx: EsgCtx = Depends(_dep(READ)), db: AsyncSession = Depends(get_db)):
    base = select(S.EsgFactor).where(S.EsgFactor.partition == ctx.partition)
    counts = {s: n for s, n in (await db.execute(select(S.EsgFactor.status, func.count()).where(S.EsgFactor.partition == ctx.partition)
                                                 .group_by(S.EsgFactor.status))).all()}
    if status_:
        base = base.where(S.EsgFactor.status == status_)
    if source:
        base = base.where(S.EsgFactor.source == source)
    if scope:
        base = base.where(S.EsgFactor.scope == scope)
    if category:
        base = base.where(S.EsgFactor.scope3Category == category)
    if activityType:
        base = base.where(S.EsgFactor.activityType == activityType)
    if q:
        like = f"%{q.strip()}%"
        base = base.where(S.EsgFactor.name.ilike(like) | S.EsgFactor.code.ilike(like) | S.EsgFactor.citation.ilike(like))
    rows = (await db.execute(base.order_by(S.EsgFactor.code, S.EsgFactor.version.desc()))).scalars().all()
    if latest:
        seen, keep = set(), []
        for f in rows:
            if f.code not in seen:
                seen.add(f.code)
                keep.append(f)
        rows = keep
    names = await user_names(db, ({f.makerId for f in rows} | {f.checkerId for f in rows}) - {None})
    pids = {f.partnerId for f in rows if f.partnerId}
    partners = {p.id: p for p in (await db.execute(select(M.ValueChainPartner).where(M.ValueChainPartner.id.in_(pids or {"-"})))).scalars()}
    sites = await site_map(db, ctx.partition)
    return {"items": [await _out(db, f, names, partners, sites) for f in rows[:1000]], "total": len(rows),
            "counts": {s: counts.get(s, 0) for s in S.F_STATUSES}}


@router.get("/template.csv")
async def csv_template(ctx: EsgCtx = Depends(_dep(READ))):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(CSV_COLUMNS)
    w.writerow(["CUSTOM_FABRIC_KG", "Knitted cotton fabric, cradle-to-gate (example)", "CUSTOM", "", "IN", "material.cotton_fabric", "kg", "S3", "1",
                "DEFAULT", "", "", "PER_UNIT", "0.0", "", "", "", "", "", "2024-04-01", "", "", "To confirm: cite the study or database this value comes from",
                "", "", "false"])
    return Response(buf.getvalue(), media_type="text/csv", headers={"Content-Disposition": 'attachment; filename="factor-import-template.csv"'})


@router.get("/{fid}")
async def factor(fid: str, ctx: EsgCtx = Depends(_dep(READ)), db: AsyncSession = Depends(get_db)):
    f = await _get(db, ctx, fid)
    versions = (await db.execute(select(S.EsgFactor).where(S.EsgFactor.partition == ctx.partition, S.EsgFactor.code == f.code)
                                 .order_by(S.EsgFactor.version.desc()))).scalars().all()
    trail = (await db.execute(select(M.EsgAuditLog).where(M.EsgAuditLog.partition == ctx.partition, M.EsgAuditLog.entity == "EsgFactor",
                                                         M.EsgAuditLog.entityId.in_([v.id for v in versions]))
                              .order_by(M.EsgAuditLog.createdAt.desc()).limit(50))).scalars().all()
    names = await user_names(db, ({v.makerId for v in versions} | {v.checkerId for v in versions}) - {None})
    sites = await site_map(db, ctx.partition)
    return {**await _out(db, f, names, None, sites),
            "versions": [{"id": v.id, "version": v.version, "status": v.status, "validFrom": v.validFrom.isoformat(),
                          "validTo": v.validTo.isoformat() if v.validTo else None, "co2ePerUnit": v.co2ePerUnit, "gases": v.gasesJson or {},
                          "sourceVersion": v.sourceVersion, "maker": names.get(v.makerId), "checker": names.get(v.checkerId),
                          "decidedAt": v.decidedAt.isoformat() if v.decidedAt else None} for v in versions],
            "trail": [{"action": a.action, "actor": a.actorLabel, "at": a.createdAt.isoformat(), "detail": a.detailJson} for a in trail],
            "canEdit": ctx.has(MANAGE) and f.status in (S.F_DRAFT, S.F_RETURNED, S.F_CHECK),
            "canSubmit": ctx.has(MANAGE) and f.status in (S.F_DRAFT, S.F_RETURNED),
            "canDecide": ctx.has(APPROVE) and f.status == S.F_SUBMITTED and f.makerId != ctx.user.id,
            "canRetire": ctx.has(APPROVE) and f.status == S.F_APPROVED,
            "canNewVersion": ctx.has(MANAGE) and f.status in (S.F_APPROVED, S.F_RETIRED, S.F_CHECK)}


def _apply(f: S.EsgFactor, b: FactorIn) -> None:
    f.name, f.source, f.sourceVersion, f.region = b.name, b.source, b.sourceVersion, b.region
    f.activityType, f.activityUnit, f.scope, f.scope3Category, f.level = b.activityType, b.activityUnit, b.scope, b.scope3Category, b.level
    f.partnerId, f.plantId, f.kind = b.partnerId, b.plantId, b.kind
    f.co2ePerUnit = b.co2ePerUnit if b.kind == "PER_UNIT" else None
    f.gasesJson = dict(sorted(b.gases.items())) if b.gases and b.kind == "PER_UNIT" else None
    f.facilityTco2e = b.facilityTco2e if b.kind == "ALLOCATION" else None
    f.sharePct = b.sharePct if b.kind == "ALLOCATION" else None
    f.validFrom, f.validTo, f.publishedDate = b.validFrom, b.validTo, b.publishedDate
    f.citation, f.citationUrl, f.licenceNote, f.verified = b.citation.strip(), b.citationUrl or None, b.licenceNote, b.verified


def _snapshot(f: S.EsgFactor) -> dict:
    return {k: (v.isoformat() if isinstance(v, date) else v) for k, v in factor_row(f).items() if k != "id"} | {"status": f.status, "citation": f.citation}


async def _next_code(db: AsyncSession, partition: str, b: FactorIn) -> str:
    stem = re.sub(r"[^A-Z0-9]+", "_", f"CUSTOM {b.activityType.replace('*', 'ALL')}".upper()).strip("_")[:50]
    taken = {c for (c,) in (await db.execute(select(S.EsgFactor.code).where(S.EsgFactor.partition == partition,
                                                                            S.EsgFactor.code.like(f"{stem}%")))).all()}
    n = 1
    while f"{stem}_{n}" in taken:
        n += 1
    return f"{stem}_{n}"


async def create(db: AsyncSession, ctx_partition: str, user_id: str | None, b: FactorIn) -> S.EsgFactor:
    """A new draft, or a new version of an existing factor (``supersedesId``)."""
    if b.supersedesId:
        prev = await db.get(S.EsgFactor, b.supersedesId)
        if prev is None or prev.partition != ctx_partition:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "The factor this version replaces was not found")
        code = prev.code
    else:
        code = (b.code or "").strip().upper() or await _next_code(db, ctx_partition, b)
        if (await db.execute(select(S.EsgFactor.id).where(S.EsgFactor.partition == ctx_partition, S.EsgFactor.code == code))).first():
            raise HTTPException(status.HTTP_409_CONFLICT, f"A factor with code {code} exists: add a new version of it instead.")
    version = ((await db.execute(select(func.max(S.EsgFactor.version)).where(S.EsgFactor.partition == ctx_partition,
                                                                           S.EsgFactor.code == code))).scalar_one() or 0) + 1
    f = S.EsgFactor(partition=ctx_partition, code=code, version=version, makerId=user_id, supersedesId=b.supersedesId,
                    status=S.F_CHECK if needs_check(b.citation) else S.F_DRAFT)
    _apply(f, b)
    db.add(f)
    await db.flush()
    return f


@router.post("")
async def create_factor(body: FactorIn, ctx: EsgCtx = Depends(_dep(MANAGE)), db: AsyncSession = Depends(get_db)):
    if errs := await check_factor(db, ctx.partition, body):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, {"message": errs[0], "errors": errs})
    f = await create(db, ctx.partition, ctx.user.id, body)
    await audit(db, ctx.partition, ctx.user, "FACTOR_CREATE", "EsgFactor", f.id, {"code": f.code, "version": f.version}, after=_snapshot(f))
    await db.commit()
    await db.refresh(f)
    return await _out(db, f)


@router.put("/{fid}")
async def edit_factor(fid: str, body: FactorIn, ctx: EsgCtx = Depends(_dep(MANAGE)), db: AsyncSession = Depends(get_db)):
    f = await _get(db, ctx, fid)
    if f.status not in (S.F_DRAFT, S.F_RETURNED, S.F_CHECK):
        raise HTTPException(status.HTTP_409_CONFLICT, "Only a draft, a returned factor or one waiting for a source check can be changed. "
                                                      "Add a new version instead.")
    if errs := await check_factor(db, ctx.partition, body):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, {"message": errs[0], "errors": errs})
    before = _snapshot(f)
    _apply(f, body)
    if f.status == S.F_CHECK and not needs_check(f.citation):
        f.status = S.F_DRAFT  # the value now has a source a checker can follow
    f.makerId, f.impactJson = ctx.user.id, None
    await audit(db, ctx.partition, ctx.user, "FACTOR_UPDATE", "EsgFactor", f.id, {"code": f.code, "version": f.version}, before=before,
                after=_snapshot(f))
    await db.commit()
    await db.refresh(f)
    return await _out(db, f)


async def _all_fys(db: AsyncSession, partition: str) -> list[str]:
    return sorted({p for (p,) in (await db.execute(select(M.EsgReportingPeriod.fy).where(M.EsgReportingPeriod.partition == partition))).all()})


async def _change_for(db: AsyncSession, f: S.EsgFactor, *, retire: bool = False) -> tuple[dict, date]:
    """The engine change approving (or retiring) ``f`` makes, and the first date it touches."""
    if retire:
        return {"cut": {f.id: "retire"}}, f.validFrom
    approved = (await db.execute(select(S.EsgFactor).where(S.EsgFactor.partition == f.partition, S.EsgFactor.code == f.code,
                                                           S.EsgFactor.status == S.F_APPROVED))).scalars().all()
    effect = approval_effect(f, approved)
    start = min([f.validFrom] + [a.validFrom for a in approved if effect.get(a.id) == "retire"])
    return {"add": [factor_row(f)], "cut": effect}, start


async def preview(db: AsyncSession, partition: str, user_id: str, f: S.EsgFactor, *, retire: bool = False) -> dict:
    if f.scope != "S3":
        return {"fys": [], "diff": [], "changed": 0, "summary": "A Scope 1 or 2 reference factor: those scopes are calculated from the published "
                                                                  "factor set, so this changes no figure."}
    change, start = await _change_for(db, f, retire=retire)
    fys = [fy for fy in await _all_fys(db, partition) if fy_bounds(fy)[1] >= start]
    return await impact(db, partition, user_id, fys, change)


@router.get("/{fid}/impact")
async def factor_impact(fid: str, ctx: EsgCtx = Depends(_dep(READ)), db: AsyncSession = Depends(get_db)):
    """What approving this factor (or, for an approved one, retiring it) would change, without changing anything."""
    f = await _get(db, ctx, fid)
    if f.status == S.F_CHECK:
        raise HTTPException(status.HTTP_409_CONFLICT, "This value has not been checked against its source, so it has no impact to preview.")
    return await preview(db, ctx.partition, ctx.user.id, f, retire=f.status == S.F_APPROVED)


@router.post("/impact")
async def draft_impact(body: FactorIn, ctx: EsgCtx = Depends(_dep(MANAGE)), db: AsyncSession = Depends(get_db)):
    """The impact of a factor before it is saved."""
    if errs := await check_factor(db, ctx.partition, body):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, {"message": errs[0], "errors": errs})
    f = S.EsgFactor(id="candidate", partition=ctx.partition, version=1, status=S.F_DRAFT, makerId=ctx.user.id)
    if body.supersedesId:
        prev = await db.get(S.EsgFactor, body.supersedesId)
        if prev is None or prev.partition != ctx.partition:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "The factor this version replaces was not found")
        f.code = prev.code
    else:
        f.code = (body.code or "").strip().upper() or "CANDIDATE"
    _apply(f, body)
    return await preview(db, ctx.partition, ctx.user.id, f)


@router.post("/{fid}/submit")
async def submit(fid: str, ctx: EsgCtx = Depends(_dep(MANAGE)), db: AsyncSession = Depends(get_db)):
    f = await _get(db, ctx, fid)
    if f.status == S.F_CHECK:
        raise HTTPException(status.HTTP_409_CONFLICT, "Check this value against its source and give the citation before sending it for approval.")
    if f.status not in (S.F_DRAFT, S.F_RETURNED):
        raise HTTPException(status.HTTP_409_CONFLICT, "Only a draft or a returned factor can be sent for approval")
    f.impactJson = await preview(db, ctx.partition, ctx.user.id, f)
    f.status, f.submittedAt, f.makerId = S.F_SUBMITTED, _now(), ctx.user.id
    await audit(db, ctx.partition, ctx.user, "FACTOR_SUBMIT", "EsgFactor", f.id, {"code": f.code, "version": f.version,
                                                                                    "impact": f.impactJson.get("summary")})
    await db.commit()
    await db.refresh(f)
    return await _out(db, f)


class DecideIn(BaseModel):
    note: str | None = Field(None, max_length=1000)


def _not_maker(ctx: EsgCtx, f: S.EsgFactor) -> None:
    if f.makerId == ctx.user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "The person who drafted this factor cannot also approve or return it")


@router.post("/{fid}/approve")
async def approve(fid: str, body: DecideIn, ctx: EsgCtx = Depends(_dep(APPROVE)), db: AsyncSession = Depends(get_db)):
    f = await _get(db, ctx, fid)
    if f.status != S.F_SUBMITTED:
        raise HTTPException(status.HTTP_409_CONFLICT, "Only a factor sent for approval can be approved")
    _not_maker(ctx, f)
    imp = await preview(db, ctx.partition, ctx.user.id, f)  # now, not as it was when submitted
    approved = (await db.execute(select(S.EsgFactor).where(S.EsgFactor.partition == ctx.partition, S.EsgFactor.code == f.code,
                                                           S.EsgFactor.status == S.F_APPROVED))).scalars().all()
    effect = approval_effect(f, approved)
    for a in approved:
        e = effect.get(a.id)
        if e == "retire":
            a.status, a.decidedAt, a.decisionNote = S.F_RETIRED, _now(), f"Replaced by version {f.version}"
        elif isinstance(e, date):
            a.validTo = e
    f.status, f.checkerId, f.decidedAt, f.decisionNote, f.impactJson = S.F_APPROVED, ctx.user.id, _now(), body.note, imp
    flagged = await raise_flags(db, ctx.partition, imp["diff"], "FACTOR_CHANGE", f.id) if f.scope == "S3" else 0
    await audit(db, ctx.partition, ctx.user, "FACTOR_APPROVE", "EsgFactor", f.id,
                {"code": f.code, "version": f.version, "changed": flagged, "fys": sorted({d["fy"] for d in imp["diff"]}),
                 "restatementRequired": bool(flagged), "superseded": {k: (v.isoformat() if isinstance(v, date) else v) for k, v in effect.items()}},
                before={"status": S.F_SUBMITTED}, after={"status": S.F_APPROVED}, reason=body.note)
    await db.commit()
    await db.refresh(f)
    return {**await _out(db, f), "restatementRequired": bool(flagged), "flagged": flagged}


@router.post("/{fid}/return")
async def return_factor(fid: str, body: DecideIn, ctx: EsgCtx = Depends(_dep(APPROVE)), db: AsyncSession = Depends(get_db)):
    f = await _get(db, ctx, fid)
    if f.status != S.F_SUBMITTED:
        raise HTTPException(status.HTTP_409_CONFLICT, "Only a factor sent for approval can be returned")
    _not_maker(ctx, f)
    if not (body.note or "").strip():
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Say what has to change")
    f.status, f.checkerId, f.decidedAt, f.decisionNote = S.F_RETURNED, ctx.user.id, _now(), body.note.strip()
    await audit(db, ctx.partition, ctx.user, "FACTOR_RETURN", "EsgFactor", f.id, {"code": f.code, "version": f.version},
                before={"status": S.F_SUBMITTED}, after={"status": S.F_RETURNED}, reason=f.decisionNote)
    await db.commit()
    await db.refresh(f)
    return await _out(db, f)


@router.post("/{fid}/retire")
async def retire(fid: str, body: DecideIn, ctx: EsgCtx = Depends(_dep(APPROVE)), db: AsyncSession = Depends(get_db)):
    f = await _get(db, ctx, fid)
    if f.status != S.F_APPROVED:
        raise HTTPException(status.HTTP_409_CONFLICT, "Only an approved factor can be retired")
    if not (body.note or "").strip():
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Say why this factor is retired")
    imp = await preview(db, ctx.partition, ctx.user.id, f, retire=True)
    f.status, f.decidedAt, f.decisionNote = S.F_RETIRED, _now(), body.note.strip()
    flagged = await raise_flags(db, ctx.partition, imp["diff"], "FACTOR_CHANGE", f.id) if f.scope == "S3" else 0
    await audit(db, ctx.partition, ctx.user, "FACTOR_RETIRE", "EsgFactor", f.id, {"code": f.code, "version": f.version, "changed": flagged},
                before={"status": S.F_APPROVED}, after={"status": S.F_RETIRED}, reason=f.decisionNote)
    await db.commit()
    await db.refresh(f)
    return {**await _out(db, f), "restatementRequired": bool(flagged), "flagged": flagged}


# ── CSV import ──────────────────────────────────────────────────────────────
def _num(v: str | None) -> float | None:
    v = (v or "").strip().replace(",", "")
    return float(v) if v else None


def _day(v: str | None) -> date | None:
    v = (v or "").strip()
    if not v:
        return None
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d-%b-%Y"):
        try:
            return datetime.strptime(v, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"'{v}' is not a date (use YYYY-MM-DD)")


async def import_rows(db: AsyncSession, partition: str, user_id: str, rows: list[dict]) -> tuple[list[S.EsgFactor], list[dict]]:
    """Each row becomes a draft (or a NEEDS_SOURCE_CHECK row when its citation still starts "To confirm"); bad rows come back with the reason."""
    partners = {}
    for p in (await db.execute(select(M.ValueChainPartner).where(M.ValueChainPartner.partition == partition)
                               .order_by(M.ValueChainPartner.fyLabel))).scalars():
        partners[p.code.upper()] = p.id  # the latest year's record
    sites = {(v.get("code") or "").upper(): k for k, v in (await site_map(db, partition)).items()}
    made, rejected = [], []
    for i, r in enumerate(rows, start=2):
        r = {str(k).strip().lower(): (str(v).strip() if v is not None else "") for k, v in r.items()}
        try:
            gases = {g: v for g, v in (("CO2", _num(r.get("gas_co2"))), ("CH4", _num(r.get("gas_ch4"))), ("N2O", _num(r.get("gas_n2o")))) if v is not None}
            sc = (r.get("supplier_code") or "").upper()
            st = (r.get("site_code") or "").upper()
            if sc and sc not in partners:
                raise ValueError(f"Unknown supplier code {sc}")
            if st and st not in sites:
                raise ValueError(f"Unknown site code {st}")
            b = FactorIn(code=r.get("code") or None, name=r.get("name") or "", source=(r.get("source") or "CUSTOM").upper(),
                         sourceVersion=r.get("source_version") or None, region=(r.get("region") or "IN").upper(),
                         activityType=r.get("activity_type") or "", activityUnit=r.get("activity_unit") or "", scope=(r.get("scope") or "S3").upper(),
                         scope3Category=int(r["scope3_category"]) if r.get("scope3_category") else None, level=(r.get("level") or "DEFAULT").upper(),
                         partnerId=partners.get(sc) if sc else None, plantId=sites.get(st) if st else None, kind=(r.get("kind") or "PER_UNIT").upper(),
                         co2ePerUnit=_num(r.get("co2e_per_unit")), gases=gases or None, facilityTco2e=_num(r.get("facility_tco2e")),
                         sharePct=_num(r.get("share_pct")), validFrom=_day(r.get("valid_from")) or date(1900, 1, 1), validTo=_day(r.get("valid_to")),
                         publishedDate=_day(r.get("published_date")), citation=r.get("citation") or "", citationUrl=r.get("citation_url") or None,
                         licenceNote=r.get("licence_note") or None, verified=(r.get("verified") or "").lower() in ("1", "true", "yes", "y"))
            if not r.get("valid_from"):
                raise ValueError("valid_from is required")
        except (ValueError, TypeError) as e:
            msg = str(e)
            if hasattr(e, "errors"):
                msg = "; ".join(f"{'.'.join(str(x) for x in er['loc'])}: {er['msg']}" for er in e.errors())  # pydantic
            rejected.append({"row": i, "code": r.get("code"), "reason": msg[:300]})
            continue
        if errs := await check_factor(db, partition, b):
            rejected.append({"row": i, "code": r.get("code"), "reason": "; ".join(errs)[:300]})
            continue
        if b.code:
            prev = (await db.execute(select(S.EsgFactor).where(S.EsgFactor.partition == partition, S.EsgFactor.code == b.code.upper())
                                     .order_by(S.EsgFactor.version.desc()))).scalars().first()
            if prev is not None:
                if prev.status in (S.F_DRAFT, S.F_SUBMITTED, S.F_RETURNED, S.F_CHECK):
                    rejected.append({"row": i, "code": b.code, "reason": f"{b.code} v{prev.version} is still {prev.status.lower().replace('_', ' ')}"})
                    continue
                b.supersedesId = prev.id
        try:
            async with db.begin_nested():
                made.append(await create(db, partition, user_id, b))
        except HTTPException as e:
            rejected.append({"row": i, "code": b.code, "reason": str(e.detail)[:300]})
    return made, rejected


@router.post("/import")
async def import_csv(file: UploadFile = File(...), ctx: EsgCtx = Depends(_dep(MANAGE)), db: AsyncSession = Depends(get_db)):
    from ..connectors.service import read_table
    from .. import jobs

    content = await file.read()
    if len(content) > MAX_UPLOAD:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "The file is larger than 5 MB")
    try:
        cols, rows = read_table(content, file.filename or "factors.csv")
    except (jobs.Permanent, UnicodeDecodeError) as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(e) or "The file could not be read") from e
    missing = [c for c in ("name", "activity_type", "activity_unit", "valid_from", "citation") if c not in {c.strip().lower() for c in cols}]
    if missing:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Missing {noun(len(missing), 'column')}: {', '.join(missing)}. Download the template for the layout.")
    if len(rows) > 2000:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "At most 2,000 factors per file")
    made, rejected = await import_rows(db, ctx.partition, ctx.user.id, rows)
    await audit(db, ctx.partition, ctx.user, "FACTOR_IMPORT", "EsgFactor", None,
                {"file": file.filename, "created": len(made), "rejected": len(rejected), "needsSourceCheck": sum(1 for f in made if f.status == S.F_CHECK)})
    await db.commit()
    return {"created": [{"id": f.id, "code": f.code, "version": f.version, "status": f.status} for f in made], "rejected": rejected}
