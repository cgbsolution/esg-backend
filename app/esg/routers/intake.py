"""Bills and invoices read into draft entries (WS2A): upload, email-in, the confirmation screen, accuracy and site meters.

Everything here is behind ``ff_ocr``. Reading produces drafts only; the
contributor confirms, which files submitted entries for the review queue.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import re
from datetime import datetime, timezone

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import get_db
from app.models.user import User

from .. import models as M
from ..access import EsgCtx, _perm_set, audit, need_site, require_esg, resolve_partition
from ..common import read_bytes, site_map
from ..flags import load_flags, need_flag
from ..intake import service as S
from ..intake.doctypes import DOC_TYPES
from ..models_intake import CHANNELS, DOC_BUSY, DOC_PAGED, DOC_UPLOADED, METER_KINDS, EsgDocument, EsgExtractionField, EsgSiteMeter
from ..tenancy import bind_tenant

router = APIRouter(prefix="/api/esg/intake", tags=["esg-intake"])


def _ocr(perm: str):
    dep = require_esg(perm)

    async def _dep(ctx: EsgCtx = Depends(dep)) -> EsgCtx:
        need_flag(ctx, "ff_ocr")
        return ctx
    return _dep


# ── the inbound address ─────────────────────────────────────────────────────
def inbound_domain() -> str:
    return os.environ.get("ESG_INBOUND_EMAIL_DOMAIN", "inbound.esg.local")


def inbound_tag(setting: M.EsgTenantSetting) -> str:
    tag = (setting.settingsJson or {}).get("inboundTag") or setting.shortName or setting.partition
    return re.sub(r"[^a-z0-9-]", "", str(tag).lower().replace(" ", "-")) or "esg"


def inbound_address(setting: M.EsgTenantSetting) -> str:
    return f"bills+{inbound_tag(setting)}@{inbound_domain()}"


# ── reading a document ──────────────────────────────────────────────────────
async def _doc_for(db: AsyncSession, ctx: EsgCtx, doc_id: str) -> EsgDocument:
    doc = await db.get(EsgDocument, doc_id)
    if doc is None or doc.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Document not found")
    if doc.uploadedById != ctx.user.id and not (doc.plantId and ctx.can_see_site(doc.plantId)):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Document not found")
    return doc


def _can_change(ctx: EsgCtx, doc: EsgDocument) -> None:
    if doc.uploadedById != ctx.user.id and not ("ESG.ENTER" in ctx.perms and doc.plantId and ctx.can_see_site(doc.plantId)):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the person who uploaded this document, or someone entering data for its site, can change it.")


@router.get("/config")
async def config(ctx: EsgCtx = Depends(_ocr("ESG.READ")), db: AsyncSession = Depends(get_db)):
    sites = await site_map(db, ctx.partition)
    cap, used = await S.page_cap(db, ctx.partition), await S.pages_used(db, ctx.partition)
    return {"pageCap": cap, "pagesUsed": used, "capReached": used >= cap,
            "capMessage": S.cap_message(cap, datetime.now(timezone.utc)) if used >= cap else None,
            "inboundAddress": inbound_address(ctx.setting), "emailReady": bool(os.environ.get("ESG_INBOUND_EMAIL_SECRET")),
            "maxMb": S.MAX_BYTES // (1024 * 1024), "maxPages": 10, "aiEnabled": ctx.setting.aiEnabled, "provider": ctx.setting.aiProvider,
            "docTypes": [{"code": c, "label": d.label, "note": d.note} for c, d in DOC_TYPES.items()],
            "sites": [{"id": s["id"], "code": s["code"], "name": s["name"]} for p, s in sorted(sites.items(), key=lambda x: x[1]["code"])
                      if ctx.can_see_site(p)],
            "homeSite": ctx.user.plantId if ctx.can_see_site(ctx.user.plantId) else None}


@router.post("/documents")
async def upload(background: BackgroundTasks, file: UploadFile = File(...), plantId: str | None = Form(None), channel: str = Form("WEB"),
                 docType: str | None = Form(None), ctx: EsgCtx = Depends(_ocr("ESG.ENTER")), db: AsyncSession = Depends(get_db)):
    """Upload one file (the screen sends each dropped file on its own). Reading runs after the response."""
    if plantId:
        need_site(ctx, plantId)
        if plantId not in await site_map(db, ctx.partition):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Unknown site")
    if docType and docType not in DOC_TYPES:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Unknown document type")
    content = await file.read()
    try:
        doc = await S.ingest(db, partition=ctx.partition, user=ctx.user, content=content, filename=file.filename or "upload",
                             mime=file.content_type, channel=channel if channel in CHANNELS and channel != "EMAIL" else "WEB", plant_id=plantId)
    except S.Duplicate as e:
        raise HTTPException(status.HTTP_409_CONFLICT, {"code": "DUPLICATE_FILE", "existing": e.existing,
                                                       "message": f"This file was already uploaded as {e.existing['name']}. Open the earlier upload instead."}) from e
    except S.CapReached as e:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, {"code": "PAGE_CAP", "message": str(e)}) from e
    except ValueError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, {"code": "BAD_FILE", "message": str(e)}) from e
    if docType:
        doc.docType, doc.docTypeChosen = docType, True
    out = await S.doc_out(db, ctx, doc, brief=True)  # before the commit: nothing of this request may still be open when reading starts
    await db.commit()
    background.add_task(S.start, S.payload_of(doc))
    return out


@router.get("/documents")
async def documents(scope: str = Query("mine"), limit: int = Query(50, ge=1, le=200),
                    ctx: EsgCtx = Depends(_ocr("ESG.READ")), db: AsyncSession = Depends(get_db)):
    q = select(EsgDocument).where(EsgDocument.partition == ctx.partition)
    if scope == "all" and ("ESG.CHECK" in ctx.perms or "ESG.ADMIN" in ctx.perms):
        if not ctx.all_sites:
            q = q.where((EsgDocument.plantId.in_(ctx.site_ids or ["-"])) | (EsgDocument.uploadedById == ctx.user.id))
    else:
        q = q.where(EsgDocument.uploadedById == ctx.user.id)
    rows = (await db.execute(q.order_by(EsgDocument.createdAt.desc()).limit(limit))).scalars().all()
    return {"items": [await S.doc_out(db, ctx, d, brief=True) for d in rows]}


@router.get("/documents/{doc_id}")
async def document(doc_id: str, ctx: EsgCtx = Depends(_ocr("ESG.READ")), db: AsyncSession = Depends(get_db)):
    return await S.doc_out(db, ctx, await _doc_for(db, ctx, doc_id))


@router.get("/documents/{doc_id}/pages/{n}")
async def page_image(doc_id: str, n: int, ctx: EsgCtx = Depends(_ocr("ESG.READ")), db: AsyncSession = Depends(get_db)):
    doc = await _doc_for(db, ctx, doc_id)
    page = next((p for p in doc.pagesJson or [] if p["n"] == n), None)
    if page is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Page not found")
    return Response(read_bytes(page["key"]), media_type="image/png", headers={"Cache-Control": "private, max-age=3600"})


class FieldsIn(BaseModel):
    fields: dict[str, object] = Field(default_factory=dict)
    checked: list[str] = Field(default_factory=list)
    plantId: str | None = None


class ConfirmIn(FieldsIn):
    submit: list[str] = Field(default_factory=list, max_length=24)  # "METRIC|YYYY-MM-01"


@router.post("/documents/{doc_id}/fields")
async def save(doc_id: str, body: FieldsIn, ctx: EsgCtx = Depends(_ocr("ESG.ENTER")), db: AsyncSession = Depends(get_db)):
    """Keep corrections and ticks, check again and redo the drafts, without submitting anything."""
    doc = await _doc_for(db, ctx, doc_id)
    _can_change(ctx, doc)
    changed = await S.save_fields(db, ctx, doc, body.fields, body.checked, body.plantId)
    if changed or body.checked or body.plantId:
        await audit(db, ctx.partition, ctx.user, "DOCUMENT_EDIT", "EsgDocument", doc.id, {"changed": changed, "checked": body.checked,
                                                                                           "plantId": body.plantId})
    await db.commit()
    return await S.doc_out(db, ctx, doc)


@router.post("/documents/{doc_id}/confirm")
async def confirm(doc_id: str, body: ConfirmIn, ctx: EsgCtx = Depends(_ocr("ESG.ENTER")), db: AsyncSession = Depends(get_db)):
    doc = await _doc_for(db, ctx, doc_id)
    _can_change(ctx, doc)
    results = await S.confirm(db, ctx, doc, body.fields, body.checked, body.plantId, body.submit)
    await db.commit()
    return {"results": results, "document": await S.doc_out(db, ctx, doc)}


class RetryIn(BaseModel):
    docType: str | None = None


@router.post("/documents/{doc_id}/retry")
async def retry(doc_id: str, body: RetryIn, background: BackgroundTasks, ctx: EsgCtx = Depends(_ocr("ESG.ENTER")),
                db: AsyncSession = Depends(get_db)):
    """Read again, optionally as a chosen type. Not once values from it are submitted."""
    doc = await _doc_for(db, ctx, doc_id)
    _can_change(ctx, doc)
    if doc.status in DOC_BUSY:
        raise HTTPException(status.HTTP_409_CONFLICT, "This document is still being read.")
    if any(d["state"] in ("submitted", "approved") for d in await S.live_drafts(db, doc)):
        raise HTTPException(status.HTTP_409_CONFLICT, "Values from this document are already submitted, so it cannot be read again.")
    if body.docType and body.docType not in DOC_TYPES:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Unknown document type")
    await S.clear_drafts(db, doc)
    doc.run += 1
    if body.docType:
        doc.docType, doc.docTypeChosen = body.docType, True
    doc.fieldsJson = doc.todJson = doc.checksJson = doc.targetsJson = None
    doc.error = doc.errorCode = None
    doc.status = DOC_PAGED if doc.pagesJson else DOC_UPLOADED
    await audit(db, ctx.partition, ctx.user, "DOCUMENT_RETRY", "EsgDocument", doc.id, {"run": doc.run, "docType": body.docType})
    out = await S.doc_out(db, ctx, doc, brief=True)
    await db.commit()
    background.add_task(S.start, S.payload_of(doc), "document.classify" if doc.pagesJson else "document.uploaded")
    return out


# ── accuracy (administrators) ───────────────────────────────────────────────
@router.get("/accuracy")
async def accuracy(ctx: EsgCtx = Depends(_ocr("ESG.ADMIN")), db: AsyncSession = Depends(get_db)):
    """How often a read value was kept without a change, per document type and issuer, and per field."""
    F = EsgExtractionField
    kept = func.sum(case((F.edited.is_(False), 1), else_=0))
    rows = (await db.execute(select(F.docType, F.issuer, func.count(func.distinct(F.documentId)), func.count(), kept, func.avg(F.confidence))
                             .where(F.partition == ctx.partition).group_by(F.docType, F.issuer))).all()
    by_field = (await db.execute(select(F.docType, F.field, func.count(), kept, func.avg(F.confidence))
                                 .where(F.partition == ctx.partition).group_by(F.docType, F.field))).all()
    labels = {(c, f.name): f.label for c, d in DOC_TYPES.items() for f in d.fields}
    weak = (await db.execute(select(F.docType, F.field, F.confidence, F.edited).where(F.partition == ctx.partition, F.confidence.is_not(None)))).all()
    bands = []
    for lo, hi in ((0.0, 0.6), (0.6, 0.85), (0.85, 0.95), (0.95, 1.01)):
        sel = [e for *_, c, e in weak if lo <= c < hi]
        bands.append({"from": lo, "to": min(hi, 1.0), "fields": len(sel), "kept": sum(1 for e in sel if not e)})
    return {"groups": [{"docType": t, "docTypeLabel": DOC_TYPES[t].label if t in DOC_TYPES else t, "issuer": i, "documents": d, "fields": n,
                        "kept": int(k or 0), "rate": (int(k or 0) / n) if n else None, "confidence": float(c) if c is not None else None}
                       for t, i, d, n, k, c in sorted(rows, key=lambda r: (r[0], r[1] or ""))],
            "fields": [{"docType": t, "field": f, "label": labels.get((t, f), f), "count": n, "kept": int(k or 0), "rate": (int(k or 0) / n) if n else None,
                        "confidence": float(c) if c is not None else None} for t, f, n, k, c in sorted(by_field)],
            "bands": bands, "prompts": sorted({v for d in (await db.execute(select(EsgDocument.promptVersions).where(
                EsgDocument.partition == ctx.partition, EsgDocument.promptVersions.is_not(None)))).scalars() for v in (d or {}).values()})}


# ── site meters (administrators) ────────────────────────────────────────────
class MeterIn(BaseModel):
    plantId: str
    kind: str
    accountNo: str = Field(min_length=3, max_length=40)
    issuer: str | None = Field(None, max_length=40)
    meterNo: str | None = Field(None, max_length=40)
    label: str | None = Field(None, max_length=80)


def _meter_out(m: EsgSiteMeter, sites: dict) -> dict:
    s = sites.get(m.plantId, {})
    return {"id": m.id, "plantId": m.plantId, "siteCode": s.get("code"), "siteName": s.get("name"), "kind": m.kind, "issuer": m.issuer,
            "accountNo": m.accountNo, "meterNo": m.meterNo, "label": m.label, "active": m.active}


@router.get("/meters")
async def meters(ctx: EsgCtx = Depends(_ocr("ESG.READ")), db: AsyncSession = Depends(get_db)):
    sites = await site_map(db, ctx.partition)
    rows = (await db.execute(select(EsgSiteMeter).where(EsgSiteMeter.partition == ctx.partition, EsgSiteMeter.active)
                             )).scalars().all()
    # By site, then electricity before open access, water and gas, as an administrator walks the sites.
    rows = sorted(rows, key=lambda m: (sites.get(m.plantId, {}).get("code") or "", METER_KINDS.index(m.kind) if m.kind in METER_KINDS else 99, m.accountNo))
    return {"items": [_meter_out(m, sites) for m in rows if ctx.can_see_site(m.plantId)], "kinds": list(METER_KINDS)}


@router.post("/meters")
async def add_meter(body: MeterIn, ctx: EsgCtx = Depends(_ocr("ESG.ADMIN")), db: AsyncSession = Depends(get_db)):
    sites = await site_map(db, ctx.partition)
    if body.plantId not in sites:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Unknown site")
    if body.kind not in METER_KINDS:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"Kind must be one of {', '.join(METER_KINDS)}")
    acc = body.accountNo.strip().upper()
    from ..intake.parse import norm_ref
    same = [m for m in (await db.execute(select(EsgSiteMeter).where(EsgSiteMeter.partition == ctx.partition, EsgSiteMeter.kind == body.kind))).scalars()
            if norm_ref(m.accountNo) == norm_ref(acc)]
    if any(m.active for m in same):
        raise HTTPException(status.HTTP_409_CONFLICT, f"Account {acc} is already the meter of {sites.get(same[0].plantId, {}).get('code')}.")
    m = same[0] if same else EsgSiteMeter(partition=ctx.partition, kind=body.kind, accountNo=acc)
    m.plantId, m.issuer, m.meterNo, m.label, m.active = body.plantId, body.issuer, body.meterNo, body.label, True
    db.add(m)
    await db.flush()
    await audit(db, ctx.partition, ctx.user, "METER_ADD", "EsgSiteMeter", m.id, {}, after=_meter_out(m, sites))
    await db.commit()
    return _meter_out(m, sites)


@router.delete("/meters/{meter_id}")
async def remove_meter(meter_id: str, ctx: EsgCtx = Depends(_ocr("ESG.ADMIN")), db: AsyncSession = Depends(get_db)):
    m = await db.get(EsgSiteMeter, meter_id)
    if m is None or m.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Meter not found")
    sites = await site_map(db, ctx.partition)
    before = _meter_out(m, sites)
    m.active = False
    await audit(db, ctx.partition, ctx.user, "METER_REMOVE", "EsgSiteMeter", m.id, {}, before=before, after=_meter_out(m, sites))
    await db.commit()
    return {"ok": True}


# ── email-in ────────────────────────────────────────────────────────────────
class Attachment(BaseModel):
    filename: str = Field(max_length=200)
    contentType: str | None = None
    content: str  # base64


class InboundEmail(BaseModel):
    to: list[str] | str
    sender: str = Field(alias="from")
    subject: str | None = None
    attachments: list[Attachment] = Field(default_factory=list, max_length=10)


def _signed(raw: bytes, header: str | None) -> bool:
    secret = os.environ.get("ESG_INBOUND_EMAIL_SECRET")
    if not secret or not header or not header.startswith("sha256="):
        return False
    want = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(want, header.split("=", 1)[1].strip().lower())


def _address(s: str) -> str:
    m = re.search(r"<([^>]+)>", s)
    return (m.group(1) if m else s).strip().lower()


@router.post("/email")
async def email_in(request: Request, background: BackgroundTasks, db: AsyncSession = Depends(get_db)):
    """Inbound mail, posted by the mail provider as signed JSON: ``X-ESG-Signature: sha256=<hex HMAC of the body>``.
    The tenant comes from ``bills+<tag>@``; the sender must be a registered contributor of that tenant."""
    if not os.environ.get("ESG_INBOUND_EMAIL_SECRET"):
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Email-in is not configured.")
    raw = await request.body()
    if len(raw) > 25 * 1024 * 1024:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "Message too large")
    if not _signed(raw, request.headers.get("X-ESG-Signature")):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Bad signature")
    try:
        mail = InboundEmail.model_validate(json.loads(raw))
    except (ValueError, TypeError) as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Unreadable message") from e
    tags = [m.group(1).lower() for t in ([mail.to] if isinstance(mail.to, str) else mail.to)
            for m in [re.search(r"bills\+([a-z0-9-]+)@", _address(t))] if m and _address(t).endswith("@" + inbound_domain())]
    settings = {inbound_tag(s): s for s in (await db.execute(select(M.EsgTenantSetting))).scalars()}
    setting = next((settings[t] for t in tags if t in settings), None)
    if setting is None:
        return {"accepted": 0, "reason": "UNKNOWN_ADDRESS"}
    partition = setting.partition
    if not (await load_flags(db, partition)).get("ff_ocr"):
        return {"accepted": 0, "reason": "OFF"}
    sender = (await db.execute(select(User).where(func.lower(User.email) == _address(mail.sender), User.isActive))).scalar_one_or_none()
    if sender is None or await resolve_partition(db, sender) != partition or "ESG.ENTER" not in await _perm_set(db, sender.id):
        bind_tenant(db, partition)
        await audit(db, partition, None, "EMAIL_REJECTED", "EsgDocument", None, {"from": _address(mail.sender), "reason": "NOT_A_CONTRIBUTOR",
                                                                                   "attachments": len(mail.attachments)}, actor_label="email-in")
        await db.commit()
        return {"accepted": 0, "reason": "NOT_A_CONTRIBUTOR"}
    bind_tenant(db, partition)
    sites = await site_map(db, partition)
    home = sender.plantId if sender.plantId in sites else None
    out, started = [], []
    for a in mail.attachments:
        try:
            content = base64.b64decode(a.content, validate=True)
            doc = await S.ingest(db, partition=partition, user=sender, content=content, filename=a.filename, mime=a.contentType,
                                 channel="EMAIL", plant_id=home, sender=_address(mail.sender))
            out.append({"name": a.filename, "status": "accepted", "documentId": doc.id})
            started.append(S.payload_of(doc))
        except S.Duplicate as e:
            out.append({"name": a.filename, "status": "duplicate", "existing": e.existing})
        except S.CapReached as e:
            out.append({"name": a.filename, "status": "cap", "message": str(e)})
        except (ValueError, binascii.Error) as e:
            out.append({"name": a.filename, "status": "rejected", "message": str(e)})
    await audit(db, partition, sender, "EMAIL_RECEIVED", "EsgDocument", None, {"subject": (mail.subject or "")[:120], "files": out}, actor_label="email-in")
    await db.commit()
    for p in started:
        background.add_task(S.start, p)
    return {"accepted": len(started), "files": out}
