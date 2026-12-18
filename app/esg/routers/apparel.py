"""Apparel standards (WS4), behind ``ff_apparel``: Higg FEM imports with their review, and ZDHC
chemistry for suppliers (the conformance list, inventories, wastewater tests and limits).

Higg needs the value-chain permission; ZDHC sits with chemistry. A company without the flag
gets 404 from every route here, as from the Chemistry routes.
"""

from __future__ import annotations

import hashlib
import mimetypes
import re
from datetime import date, datetime, timezone

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import get_db

from .. import models as M
from ..access import EsgCtx, audit, client_ip, require_esg
from ..apparel import higg as H
from ..apparel import zdhc as Z
from ..committed import committed
from ..common import store_bytes, user_names
from ..flags import need_flag
from ..models_apparel import (C_CONFORMANT, C_NON_CONFORMANT, C_NOT_FOUND, C_UNSCREENED, H_ACCEPTED, H_RETURNED, H_SUBMITTED, H_SUPERSEDED,
                              H_UNMAPPED, EsgHiggAssessment, EsgHiggFacility, EsgHiggImport, EsgSupplierChemical, EsgSupplierWwTest, EsgZdhcList,
                              EsgZdhcProduct, EsgZdhcWwLimit)
from ..models_quality import REASON_CODES
from ..social.forms import corporate_site
from .assurance import _read_table

router = APIRouter(prefix="/api/esg", tags=["esg-apparel"])
FLAG = "ff_apparel"
MAX_FILE = 15 * 1024 * 1024


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _dep(perm: str, module: str):
    dep = require_esg(perm, module)

    async def inner(ctx: EsgCtx = Depends(dep)) -> EsgCtx:
        need_flag(ctx, FLAG)
        return ctx
    return inner


def vc():
    return _dep("ESG.VALUE_CHAIN", "ESG_VALUE_CHAIN")


def chem():
    return _dep("ESG.CHEMISTRY", "ESG_CHEMISTRY")


def _admin(ctx: EsgCtx) -> None:
    if not ctx.has("ESG.ADMIN"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only an ESG administrator can change this.")


async def _file(file: UploadFile, kinds: tuple[str, ...]) -> bytes:
    name = (file.filename or "").lower()
    if not name.endswith(kinds):
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, f"Upload a {' or '.join(k.lstrip('.').upper() for k in kinds)} file.")
    content = await file.read()
    if not content:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The file is empty.")
    if len(content) > MAX_FILE:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "The file is larger than 15 MB.")
    return content


async def _evidence(db: AsyncSession, ctx: EsgCtx, request: Request, content: bytes, name: str, use: str) -> M.EsgEvidence:
    """The uploaded file, kept as evidence (the same file uploaded twice is stored once)."""
    sha = hashlib.sha256(content).hexdigest()
    same = (await db.execute(select(M.EsgEvidence).where(M.EsgEvidence.partition == ctx.partition, M.EsgEvidence.sha256 == sha))).scalars().first()
    if same is not None:
        return same
    ext = "." + name.rsplit(".", 1)[-1].lower() if "." in name else ".bin"
    sha, key = store_bytes(ctx.partition, content, ext)
    e = M.EsgEvidence(partition=ctx.partition, plantId=await corporate_site(db, ctx.partition), storageKey=key, sha256=sha, sizeBytes=len(content),
                      mimeType=mimetypes.guess_type(name)[0] or "application/octet-stream", originalName=name, captureMethod="UPLOAD",
                      capturedById=ctx.user.id, capturedAt=_now())
    db.add(e)
    await db.flush()
    await audit(db, ctx.partition, ctx.user, "EVIDENCE_UPLOAD", "EsgEvidence", e.id, {"sha256": sha, "use": use, "ip": client_ip(request)})
    return e


def _table(content: bytes, name: str) -> tuple[list[str], list[dict]]:
    header, rows = _read_table(content, name)
    if not rows:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The file has a header but no rows.")
    return header, rows


async def _partners(db: AsyncSession, partition: str) -> dict[str, M.ValueChainPartner]:
    """Each partner code with its latest year's record."""
    out: dict[str, M.ValueChainPartner] = {}
    for p in (await db.execute(select(M.ValueChainPartner).where(M.ValueChainPartner.partition == partition)
                               .order_by(M.ValueChainPartner.fyLabel))).scalars():
        out[p.code] = p
    return out


async def _partner(db: AsyncSession, ctx: EsgCtx, code: str) -> M.ValueChainPartner:
    p = (await _partners(db, ctx.partition)).get(code)
    if p is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such value-chain partner")
    return p


# ── Higg: column template ───────────────────────────────────────────────────
@router.get("/apparel/higg/template")
async def higg_template(ctx: EsgCtx = Depends(vc())):
    t = H.template_of(ctx.setting)
    return {"template": t, "fields": [{**f} for f in H.FIELDS], "units": {k: list(v) for k, v in H.UNITS.items()},
            "default": {"columns": H.DEFAULT_COLUMNS, "verifiedValues": H.DEFAULT_VERIFIED_VALUES}, "problems": H.check_template(t),
            "canEdit": ctx.has("ESG.ADMIN")}


class TemplateIn(BaseModel):
    columns: dict[str, dict]
    verifiedValues: list[str] = Field(..., max_length=20)
    reason: str = Field(..., min_length=5, max_length=500)


@router.put("/apparel/higg/template")
@committed
async def put_higg_template(body: TemplateIn, ctx: EsgCtx = Depends(vc()), db: AsyncSession = Depends(get_db)):
    _admin(ctx)
    cols = {k: {"header": (str(v.get("header") or "").strip() or None), **({"unit": v["unit"]} if v.get("unit") else {})}
            for k, v in body.columns.items() if k in H.BY_KEY}
    t = {"columns": {**H.DEFAULT_COLUMNS, **cols}, "verifiedValues": [v.strip() for v in body.verifiedValues if v.strip()]}
    problems = H.check_template(t)
    if problems:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, {"code": "BAD_TEMPLATE", "message": " ".join(problems), "problems": problems})
    s = ctx.setting
    before = (s.settingsJson or {}).get("higgColumns")
    s.settingsJson = {**(s.settingsJson or {}), "higgColumns": t}
    await audit(db, ctx.partition, ctx.user, "CONFIG_CHANGE", "EsgTenantSetting", s.id, {"setting": "higgColumns"}, before=before, after=t,
                reason=body.reason.strip())
    return {"template": t, "problems": []}


@router.get("/apparel/higg/sample")
async def higg_sample(ctx: EsgCtx = Depends(vc())):
    """A synthetic export of five fictional facilities, in the company's column layout."""
    return Response(H.sample_csv(H.template_of(ctx.setting)), media_type="text/csv",
                    headers={"Content-Disposition": 'attachment; filename="higg-fem-sample.csv"'})


# ── Higg: facilities ────────────────────────────────────────────────────────
@router.get("/apparel/higg/facilities")
async def higg_facilities(ctx: EsgCtx = Depends(vc()), db: AsyncSession = Depends(get_db)):
    parts = await _partners(db, ctx.partition)
    counts: dict[str, dict[str, int]] = {}
    for hid, st, n in (await db.execute(select(EsgHiggAssessment.higgId, EsgHiggAssessment.status, func.count()).where(
            EsgHiggAssessment.partition == ctx.partition).group_by(EsgHiggAssessment.higgId, EsgHiggAssessment.status))).all():
        counts.setdefault(hid, {})[st] = n
    fac = (await db.execute(select(EsgHiggFacility).where(EsgHiggFacility.partition == ctx.partition).order_by(EsgHiggFacility.higgId))).scalars().all()
    return {"items": [{"higgId": f.higgId, "facilityName": f.facilityName, "country": f.country, "partnerCode": f.partnerCode,
                       "partnerName": parts[f.partnerCode].name if f.partnerCode in parts else None, "sharePct": f.sharePct,
                       "counts": counts.get(f.higgId, {})} for f in fac],
            "partners": [{"code": p.code, "name": p.name, "category": p.category} for p in sorted(parts.values(), key=lambda p: p.code)
                         if p.side == "UPSTREAM"]}


class MapIn(BaseModel):
    partnerCode: str | None = Field(None, max_length=60)
    sharePct: float | None = None


@router.put("/apparel/higg/facilities/{higg_id}")
@committed
async def map_higg_facility(higg_id: str, body: MapIn, ctx: EsgCtx = Depends(vc()), db: AsyncSession = Depends(get_db)):
    return await H.map_facility(db, ctx, higg_id, body.partnerCode, body.sharePct, _now())


# ── Higg: imports ───────────────────────────────────────────────────────────
def _import_out(i: EsgHiggImport, names: dict | None = None) -> dict:
    return {"id": i.id, "fileName": i.fileName, "sha256": i.sha256, "module": i.module, "rowsRead": i.rowsRead, "filed": i.filed,
            "unmapped": i.unmapped, "rejected": i.rejected, "duplicates": i.duplicates, "problems": i.problemsJson or [],
            "uploadedBy": (names or {}).get(i.uploadedById), "createdAt": i.createdAt.isoformat(), "evidenceId": i.evidenceId}


@router.post("/apparel/higg/imports")
@committed
async def higg_import(request: Request, file: UploadFile = File(...), fy: str | None = Form(None), ctx: EsgCtx = Depends(vc()),
                      db: AsyncSession = Depends(get_db)):
    if fy and not re.fullmatch(r"FY \d{4}-\d{2}", fy):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The year is written like FY 2025-26.")
    content = await _file(file, (".csv", ".xlsx"))
    name = file.filename or "higg-export.csv"
    header, rows = _table(content, name)
    ev = await _evidence(db, ctx, request, content, name, "higg_import")
    imp = await H.run_import(db, ctx, file_name=name, sha=ev.sha256, evidence_id=ev.id, header=header, rows=rows,
                             t=H.template_of(ctx.setting), fy=fy, now=_now())
    return _import_out(imp, {ctx.user.id: ctx.user.name})


@router.get("/apparel/higg/imports")
async def higg_imports(ctx: EsgCtx = Depends(vc()), db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(EsgHiggImport).where(EsgHiggImport.partition == ctx.partition)
                             .order_by(EsgHiggImport.createdAt.desc()).limit(50))).scalars().all()
    names = await user_names(db, {r.uploadedById for r in rows})
    return {"items": [_import_out(r, names) for r in rows]}


# ── Higg: review ────────────────────────────────────────────────────────────
STATES = {"WAITING": [H_SUBMITTED], "UNMAPPED": [H_UNMAPPED], "ACCEPTED": [H_ACCEPTED], "RETURNED": [H_RETURNED],
          "ALL": [H_SUBMITTED, H_UNMAPPED, H_ACCEPTED, H_RETURNED, H_SUPERSEDED]}


async def _out(db: AsyncSession, rows: list[EsgHiggAssessment], partition: str) -> list[dict]:
    """Assessments for the screen. One still waiting shows the share of output and the tCO2e that
    accepting it would use now (an accepted one keeps what was used)."""
    names = await user_names(db, {r.reviewedById for r in rows})
    parts = {c: p.name for c, p in (await _partners(db, partition)).items()}
    fmap = await H.facility_map(db, partition)
    out = []
    for a in rows:
        d = H.assessment_out(a, names, parts)
        if a.status in (H_SUBMITTED, H_UNMAPPED):
            share = await H.share_for(db, a, fmap.get(a.higgId))
            s12 = None if a.s1Tco2e is None or a.s2Tco2e is None else a.s1Tco2e + a.s2Tco2e
            d["sharePct"], d["allocatedTco2e"] = share, (round(s12 * share / 100, 3) if s12 is not None and share is not None else None)
        out.append(d)
    return out


@router.get("/apparel/higg/assessments")
async def higg_assessments(state: str = Query("WAITING", pattern="^(WAITING|UNMAPPED|ACCEPTED|RETURNED|ALL)$"), fy: str | None = None,
                           ctx: EsgCtx = Depends(vc()), db: AsyncSession = Depends(get_db)):
    A = EsgHiggAssessment
    q = select(A).where(A.partition == ctx.partition, A.status.in_(STATES[state]))
    if fy:
        q = q.where(A.fy == fy)
    rows = (await db.execute(q.order_by(A.fy.desc(), A.higgId, A.assessmentYear.desc()))).scalars().all()
    counts = {st: n for st, n in (await db.execute(select(A.status, func.count()).where(A.partition == ctx.partition).group_by(A.status))).all()}
    return {"items": await _out(db, rows, ctx.partition),
            "counts": {"WAITING": counts.get(H_SUBMITTED, 0), "UNMAPPED": counts.get(H_UNMAPPED, 0), "ACCEPTED": counts.get(H_ACCEPTED, 0),
                       "RETURNED": counts.get(H_RETURNED, 0)},
            "reasonCodes": [{"code": k, "label": v} for k, v in REASON_CODES.items()]}


@router.get("/apparel/higg/assessments/{aid}")
async def higg_assessment(aid: str, ctx: EsgCtx = Depends(vc()), db: AsyncSession = Depends(get_db)):
    a = await db.get(EsgHiggAssessment, aid)
    if a is None or a.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such Higg assessment")
    return (await _out(db, [a], ctx.partition))[0]


class AcceptIn(BaseModel):
    comment: str | None = Field(None, max_length=2000)
    reasonCode: str | None = Field(None, max_length=40)
    justification: str | None = Field(None, max_length=2000)


@router.post("/apparel/higg/assessments/{aid}/accept")
@committed
async def higg_accept(aid: str, body: AcceptIn, ctx: EsgCtx = Depends(vc()), db: AsyncSession = Depends(get_db)):
    return await H.accept(db, ctx, aid, body.comment, body.reasonCode, body.justification, _now())


class ReturnIn(BaseModel):
    comment: str = Field(..., min_length=5, max_length=2000)


@router.post("/apparel/higg/assessments/{aid}/return")
@committed
async def higg_return(aid: str, body: ReturnIn, ctx: EsgCtx = Depends(vc()), db: AsyncSession = Depends(get_db)):
    return await H.return_(db, ctx, aid, body.comment, _now())


# ── ZDHC: conformance list ──────────────────────────────────────────────────
def _list_out(lst: EsgZdhcList, names: dict | None = None) -> dict:
    return {"id": lst.id, "fileName": lst.fileName, "kind": lst.kind, "version": lst.listVersion, "rows": lst.rows, "isCurrent": lst.isCurrent,
            "problems": lst.problemsJson or [], "uploadedBy": (names or {}).get(lst.uploadedById), "createdAt": lst.createdAt.isoformat(),
            "sha256": lst.sha256, "evidenceId": lst.evidenceId}


@router.get("/chemistry/zdhc/list")
async def zdhc_list(q: str | None = Query(None, max_length=80), ctx: EsgCtx = Depends(chem()), db: AsyncSession = Depends(get_db)):
    lists = (await db.execute(select(EsgZdhcList).where(EsgZdhcList.partition == ctx.partition).order_by(EsgZdhcList.createdAt.desc()))).scalars().all()
    names = await user_names(db, {x.uploadedById for x in lists})
    cur = next((x for x in lists if x.isCurrent), None)
    items: list[dict] = []
    if cur is not None:
        sel = select(EsgZdhcProduct).where(EsgZdhcProduct.listId == cur.id)
        if q:
            sel = sel.where(EsgZdhcProduct.matchKey.contains(Z.match_key(q)))
        items = [{"id": p.id, "productName": p.productName, "formulator": p.formulator, "level": p.level,
                  "validUntil": p.validUntil.isoformat() if p.validUntil else None, "gatewayRef": p.gatewayRef}
                 for p in (await db.execute(sel.order_by(EsgZdhcProduct.productName).limit(500))).scalars()]
    return {"current": _list_out(cur, names) if cur else None, "history": [_list_out(x, names) for x in lists], "items": items,
            "canEdit": ctx.has("ESG.CHEMISTRY")}


@router.post("/chemistry/zdhc/list")
@committed
async def upload_zdhc_list(request: Request, file: UploadFile = File(...), version: str = Form(..., min_length=1, max_length=80),
                           kind: str = Form("MRSL_CONFORMANCE", pattern="^(MRSL_CONFORMANCE|GATEWAY)$"), ctx: EsgCtx = Depends(chem()),
                           db: AsyncSession = Depends(get_db)):
    content = await _file(file, (".csv", ".xlsx"))
    name = file.filename or "zdhc-list.csv"
    header, rows = _table(content, name)
    ev = await _evidence(db, ctx, request, content, name, "zdhc_list")
    lst = await Z.save_list(db, ctx, file_name=name, sha=ev.sha256, evidence_id=ev.id, kind=kind, version=version.strip(), header=header,
                            rows=rows, now=_now())
    return _list_out(lst, {ctx.user.id: ctx.user.name})


# ── ZDHC: wastewater limits ─────────────────────────────────────────────────
def _limit_out(r: EsgZdhcWwLimit) -> dict:
    return {"id": r.id, "parameter": r.parameter, "unit": r.unit, "limitMin": r.limitMin, "limitMax": r.limitMax, "level": r.level,
            "status": r.status, "citation": r.citation, "limit": Z.limit_text(r.limitMin, r.limitMax, r.unit)}


@router.get("/chemistry/zdhc/limits")
@committed
async def zdhc_limits(ctx: EsgCtx = Depends(chem()), db: AsyncSession = Depends(get_db)):
    await Z.ensure_limits(db, ctx.partition)
    rows = (await db.execute(select(EsgZdhcWwLimit).where(EsgZdhcWwLimit.partition == ctx.partition).order_by(EsgZdhcWwLimit.sortOrder))).scalars().all()
    return {"items": [_limit_out(r) for r in rows], "canEdit": ctx.has("ESG.ADMIN")}


class LimitIn(BaseModel):
    limitMin: float | None = None
    limitMax: float | None = None
    status: str = Field(..., pattern="^(verified|needs_source_check)$")
    citation: str = Field(..., min_length=5, max_length=500)
    reason: str = Field(..., min_length=5, max_length=500)


@router.put("/chemistry/zdhc/limits/{lid}")
@committed
async def put_zdhc_limit(lid: str, body: LimitIn, ctx: EsgCtx = Depends(chem()), db: AsyncSession = Depends(get_db)):
    _admin(ctx)
    r = await db.get(EsgZdhcWwLimit, lid)
    if r is None or r.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such limit")
    if body.limitMin is None and body.limitMax is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Give a lower or an upper limit.")
    before = _limit_out(r)
    r.limitMin, r.limitMax, r.status, r.citation = body.limitMin, body.limitMax, body.status, body.citation.strip()
    await audit(db, ctx.partition, ctx.user, "CONFIG_CHANGE", "EsgZdhcWwLimit", r.id, {"setting": "zdhcLimit", "parameter": r.parameter},
                before=before, after=_limit_out(r), reason=body.reason.strip())
    return _limit_out(r)


# ── ZDHC: suppliers ─────────────────────────────────────────────────────────
@router.get("/chemistry/suppliers")
async def chem_suppliers(ctx: EsgCtx = Depends(chem()), db: AsyncSession = Depends(get_db)):
    parts = await _partners(db, ctx.partition)
    by: dict[str, dict] = {}
    for code, conf, n in (await db.execute(select(EsgSupplierChemical.partnerCode, EsgSupplierChemical.conformance, func.count()).where(
            EsgSupplierChemical.partition == ctx.partition).group_by(EsgSupplierChemical.partnerCode, EsgSupplierChemical.conformance))).all():
        by.setdefault(code, {"chemicals": 0, C_CONFORMANT: 0, C_NOT_FOUND: 0, C_NON_CONFORMANT: 0, Z.C_NEEDS_TEST: 0, C_UNSCREENED: 0, "tests": 0, "failed": 0})
        by[code]["chemicals"] += n
        by[code][conf] = by[code].get(conf, 0) + n
    for code, n, failed in (await db.execute(select(EsgSupplierWwTest.partnerCode, func.count(), func.count().filter(EsgSupplierWwTest.passed.is_(False)))
                                             .where(EsgSupplierWwTest.partition == ctx.partition).group_by(EsgSupplierWwTest.partnerCode))).all():
        d = by.setdefault(code, {"chemicals": 0, C_CONFORMANT: 0, C_NOT_FOUND: 0, C_NON_CONFORMANT: 0, Z.C_NEEDS_TEST: 0, C_UNSCREENED: 0, "tests": 0, "failed": 0})
        d["tests"], d["failed"] = n, failed
    items = []
    for code, d in sorted(by.items()):
        p = parts.get(code)
        nc = [f for f in ((p.auditFindingSummary or {}).get("findings") or [] if p else []) if f.get("source") in Z.FINDING_SOURCES]
        items.append({"partnerCode": code, "partnerName": p.name if p else None, "category": p.category if p else None, "chemicals": d["chemicals"],
                      "conformant": d[C_CONFORMANT], "notFound": d[C_NOT_FOUND], "nonConformant": d[C_NON_CONFORMANT], "needsTest": d[Z.C_NEEDS_TEST],
                      "unscreened": d[C_UNSCREENED], "tests": d["tests"], "failedParameters": d["failed"], "findings": len(nc)})
    return {"items": items, "partners": [{"code": p.code, "name": p.name, "category": p.category} for p in sorted(parts.values(), key=lambda p: p.code)
                                         if p.side == "UPSTREAM"]}


@router.get("/chemistry/suppliers/{code}")
async def chem_supplier(code: str, ctx: EsgCtx = Depends(chem()), db: AsyncSession = Depends(get_db)):
    p = await _partner(db, ctx, code)
    chems = (await db.execute(select(EsgSupplierChemical).where(EsgSupplierChemical.partition == ctx.partition, EsgSupplierChemical.partnerCode == code)
                              .order_by(EsgSupplierChemical.productName))).scalars().all()
    order = {C_NON_CONFORMANT: 0, Z.C_NEEDS_TEST: 1, C_NOT_FOUND: 2, C_UNSCREENED: 3, C_CONFORMANT: 4}
    chems = sorted(chems, key=lambda c: (order.get(c.conformance, 4), c.productName))
    tests = (await db.execute(select(EsgSupplierWwTest).where(EsgSupplierWwTest.partition == ctx.partition, EsgSupplierWwTest.partnerCode == code)
                              .order_by(EsgSupplierWwTest.sampleDate.desc(), EsgSupplierWwTest.parameter))).scalars().all()
    findings = [f for f in (p.auditFindingSummary or {}).get("findings") or []]
    return {"partner": {"code": p.code, "name": p.name, "category": p.category, "fy": p.fyLabel},
            "chemicals": [Z.chemical_out(c) for c in chems], "tests": [Z.ww_test_out(t) for t in tests],
            "findings": [{"area": f.get("area"), "result": f.get("result"), "note": f.get("note"), "by": f.get("by"), "source": f.get("source") or "AUDIT"}
                         for f in findings]}


class ChemicalIn(BaseModel):
    productName: str = Field(..., min_length=2, max_length=200)
    formulator: str = Field(..., min_length=2, max_length=200)
    casNumber: str | None = Field(None, max_length=20)
    quantityKg: float = Field(0, ge=0)
    usage: str | None = Field(None, max_length=60)
    facilityName: str | None = Field(None, max_length=200)


CAS = re.compile(r"^\d{2,7}-\d{2}-\d$")


def _cas(v: str | None) -> str | None:
    v = (v or "").strip()
    if v and not CAS.fullmatch(v):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"{v} is not a CAS number (like 50-00-0).")
    return v or None


@router.post("/chemistry/suppliers/{code}/inventory")
@committed
async def add_supplier_chemical(code: str, body: ChemicalIn, ctx: EsgCtx = Depends(chem()), db: AsyncSession = Depends(get_db)):
    await _partner(db, ctx, code)
    now = _now()
    c = EsgSupplierChemical(partition=ctx.partition, partnerCode=code, facilityName=(body.facilityName or "").strip() or None,
                            productName=body.productName.strip(), formulator=body.formulator.strip(), casNumber=_cas(body.casNumber),
                            quantityKg=body.quantityKg, usage=(body.usage or "").strip() or None, sourceType="manual", sourceRef="entered on the Chemistry page",
                            ingestedById=ctx.user.id, ingestedAt=now)
    db.add(c)
    await db.flush()
    await audit(db, ctx.partition, ctx.user, "SUPPLIER_CHEMICAL_ADD", "EsgSupplierChemical", c.id, {"partnerCode": code}, after=Z.chemical_out(c))
    return Z.chemical_out(c)


INV_HEADERS = {
    "product": ["product name", "product", "chemical product", "trade name", "commercial name"],
    "formulator": ["formulator", "chemical supplier", "supplier", "manufacturer", "formulator name"],
    "cas": ["cas", "cas number", "cas no", "cas no.", "cas #"],
    "quantity": ["quantity (kg)", "quantity kg", "qty (kg)", "quantity"],
    "usage": ["usage", "process", "use"],
    "facility": ["facility", "facility name", "site", "unit"],
}


@router.post("/chemistry/suppliers/{code}/inventory/upload")
@committed
async def upload_supplier_inventory(code: str, request: Request, file: UploadFile = File(...), ctx: EsgCtx = Depends(chem()),
                                    db: AsyncSession = Depends(get_db)):
    """A supplier's inventory as a spreadsheet: it replaces the lines the last upload brought in."""
    await _partner(db, ctx, code)
    content = await _file(file, (".csv", ".xlsx"))
    name = file.filename or "inventory.csv"
    header, rows = _table(content, name)
    lower = {h.strip().lower(): h for h in header}
    col = {k: next((lower[a] for a in names if a in lower), None) for k, names in INV_HEADERS.items()}
    if not col["product"] or not col["formulator"]:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The file needs a product name column and a formulator (chemical supplier) column.")
    ev = await _evidence(db, ctx, request, content, name, "supplier_chemical_inventory")
    now = _now()
    lines, bad = [], []
    for i, r in enumerate(rows):
        prod = str(r.get(col["product"]) or "").strip()
        if not prod:
            continue
        try:
            cas = _cas(str(r.get(col["cas"]) or "") if col["cas"] else None)
            qty = float(str(r.get(col["quantity"]) or 0).replace(",", "")) if col["quantity"] else 0.0
        except (HTTPException, ValueError) as e:
            bad.append({"row": i + 2, "message": f"{prod}: {e.detail if isinstance(e, HTTPException) else 'the quantity is not a number'}"})
            continue
        lines.append(EsgSupplierChemical(
            partition=ctx.partition, partnerCode=code, facilityName=(str(r.get(col["facility"]) or "").strip() or None) if col["facility"] else None,
            productName=prod, formulator=str(r.get(col["formulator"]) or "").strip() or "Not stated", casNumber=cas, quantityKg=qty,
            usage=(str(r.get(col["usage"]) or "").strip() or None) if col["usage"] else None, sourceType="manual", sourceRef=f"{name}#row {i + 2}",
            evidenceIds=[ev.id], ingestedById=ctx.user.id, ingestedAt=now, rawPayloadHash=hashlib.sha256(repr(sorted(r.items())).encode()).hexdigest()))
    if not lines:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, {"code": "NO_LINES", "message": "No inventory line could be read.", "rows": bad[:50]})
    old = (await db.execute(select(EsgSupplierChemical).where(EsgSupplierChemical.partition == ctx.partition, EsgSupplierChemical.partnerCode == code,
                                                              EsgSupplierChemical.sourceRef.like("%#row %")))).scalars().all()
    for o in old:
        await db.delete(o)
    for c in lines:
        db.add(c)
    await db.flush()
    await audit(db, ctx.partition, ctx.user, "SUPPLIER_CHEMICAL_UPLOAD", "EsgSupplierChemical", None,
                {"partnerCode": code, "fileName": name, "sha256": ev.sha256, "lines": len(lines), "replaced": len(old), "rowsLeftOut": len(bad)})
    return {"lines": len(lines), "replaced": len(old), "problems": bad}


class WwResult(BaseModel):
    parameter: str = Field(..., min_length=1, max_length=80)
    value: float
    unit: str = Field(..., max_length=20)


class WwIn(BaseModel):
    facilityName: str | None = Field(None, max_length=200)
    sampleDate: date
    labName: str = Field(..., min_length=2, max_length=200)
    results: list[WwResult] = Field(..., min_length=1, max_length=60)
    evidenceId: str | None = None


@router.post("/chemistry/suppliers/{code}/wastewater")
@committed
async def add_supplier_test(code: str, body: WwIn, ctx: EsgCtx = Depends(chem()), db: AsyncSession = Depends(get_db)):
    await _partner(db, ctx, code)
    if body.sampleDate > _now().date():
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The sample date is in the future.")
    if body.evidenceId:
        e = await db.get(M.EsgEvidence, body.evidenceId)
        if e is None or e.partition != ctx.partition:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "That report is not one of your company's files.")
    await Z.ensure_limits(db, ctx.partition)
    rows = await Z.record_tests(db, ctx, partner_code=code, facility=(body.facilityName or "").strip() or None, sample_date=body.sampleDate,
                                lab=body.labName.strip(), results=[r.model_dump() for r in body.results], evidence_id=body.evidenceId, now=_now())
    return {"items": [Z.ww_test_out(t) for t in rows], "failed": [t.parameter for t in rows if t.passed is False],
            "noLimit": [t.parameter for t in rows if t.passed is None]}


@router.post("/chemistry/suppliers/{code}/screen")
@committed
async def screen_supplier(code: str, ctx: EsgCtx = Depends(chem()), db: AsyncSession = Depends(get_db)):
    """Screen one supplier's inventory (the Chemistry page's "Screen inventory" screens everyone)."""
    await _partner(db, ctx, code)
    rules, lst = await Z.screen_rules(db, ctx.partition, _now().date())
    now = _now()
    n = 0
    for c in (await db.execute(select(EsgSupplierChemical).where(EsgSupplierChemical.partition == ctx.partition,
                                                                 EsgSupplierChemical.partnerCode == code))).scalars():
        c.conformance, c.zdhcLevel, p, hit, c.screenNote = rules.line(c.productName, c.formulator, c.casNumber)
        c.zdhcProductId, c.matchedSubstanceId, c.screenedAt = p.id if p else None, hit.id if hit else None, now
        n += 1
    await db.flush()
    findings = await Z.sync_findings(db, ctx, {code}, now)
    await audit(db, ctx.partition, ctx.user, "CHEMISTRY_SCREEN", "EsgSupplierChemical", None,
                {"partnerCode": code, "screened": n, "zdhcList": lst.id if lst else None, "findings": findings.get(code, 0)})
    return {"screened": n, "findings": findings.get(code, 0), "zdhcList": lst.listVersion if lst else None}
