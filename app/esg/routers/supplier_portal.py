"""Supplier portal, PUBLIC side (WS7): what a supplier contact reaches without a company login.

Sign-in is by a link sent to the contact's email address, which works once; the
session it opens is carried in the ``x-supplier-session`` header (the web app
keeps it in an httpOnly cookie). With the company's setting on, a six-digit code
sent to the contact's mobile is needed as well.

A contact sees the questionnaires of their own partner in their own company and
nothing else: any other id gets the same 404 as one that does not exist. The
checks' internal workings (peer medians, other suppliers) are never shown; what
comes back is the reviewer's comments and, when the company shares it, the
scorecard of the supplier's own data.
"""

from __future__ import annotations

import ipaddress
import mimetypes
import os
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import get_db
from app.esg.committed import committed
from app.services.modules import is_enabled_for_plant

from .. import models as M
from ..access import audit
from ..common import store_bytes
from ..flags import load_flags
from ..models_supplier import (LOCALES, Q_ACCEPTED, Q_SUBMITTED, R_RETURNED, EsgOutboxSms, EsgSupplierCampaign, EsgSupplierContact,
                               EsgSupplierSession)
from ..suppliers import auth
from ..suppliers import service as S
from ..suppliers import templates as T
from ..tenancy import bind_tenant

router = APIRouter(prefix="/api/esg/portal/sp", tags=["esg-supplier-portal"])
UTC = timezone.utc
FLAG = "ff_supplier_portal"
MAX_UPLOAD = 10 * 1024 * 1024
ALLOWED_MIME = {"application/pdf", "text/csv", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                "application/vnd.ms-excel"}


def _now() -> datetime:
    return datetime.now(UTC)


def _trusted(host: str | None) -> bool:
    if not host:
        return False
    extra = {h.strip() for h in os.environ.get("ESG_TRUSTED_PROXIES", "").split(",") if h.strip()}
    if host in extra:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def supplier_ip(request: Request) -> str | None:
    """The supplier's address. ``x-forwarded-for`` is believed only from our own web server."""
    host = request.client.host if request.client else None
    fwd = request.headers.get("x-forwarded-for")
    if fwd and _trusted(host):
        last = fwd.split(",")[-1].strip()
        return last[:64] or host
    return host


def _nf() -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, "Not found")


def _label(c: EsgSupplierContact) -> str:
    return f"supplier:{c.email}"


async def _on(db: AsyncSession, partition: str) -> bool:
    return bool((await load_flags(db, partition)).get(FLAG)) and is_enabled_for_plant("ESG_VALUE_CHAIN", None) \
        and is_enabled_for_plant("ESG_CORE", None)


async def _who(request: Request, db: AsyncSession, *, pending_otp: bool = False) -> tuple[EsgSupplierSession, EsgSupplierContact]:
    s, c = await auth.session_of(db, request.headers.get(auth.HEADER), _now(), allow_pending_otp=pending_otp)
    if not await _on(db, c.partition):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "The supplier portal is not available.")
    bind_tenant(db, c.partition)
    return s, c


async def _mine(db: AsyncSession, c: EsgSupplierContact, qid: str) -> tuple[M.SupplierQuestionnaire, M.ValueChainPartner]:
    q = (await db.execute(select(M.SupplierQuestionnaire).where(M.SupplierQuestionnaire.id == qid))).scalar_one_or_none()
    if q is None or q.partition != c.partition:
        raise _nf()
    p = (await db.execute(select(M.ValueChainPartner).where(M.ValueChainPartner.id == q.partnerId))).scalar_one_or_none()
    if p is None or p.partition != c.partition or p.code != c.partnerCode:
        raise _nf()
    if S.state_label(q) == "EXPIRED":
        raise _nf()
    return q, p


async def _commit_and_raise(db: AsyncSession, e: HTTPException):
    await db.commit()
    raise e


# ── sign-in ─────────────────────────────────────────────────────────────────
class RequestIn(BaseModel):
    email: str = Field(..., max_length=200)


@router.post("/auth/request")
@committed
async def request_link(body: RequestIn, request: Request, db: AsyncSession = Depends(get_db)):
    """Always the same answer, so the form does not tell who is a contact."""
    now, ip, email = _now(), supplier_ip(request), body.email.strip().lower()
    over = await auth.limited(db, "REQUEST", "ip", ip, now) | await auth.limited(db, "REQUEST", "email", email, now)
    if over:
        await _commit_and_raise(db, HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many requests. Wait a few minutes and try again."))
    for c in (await db.execute(select(EsgSupplierContact).where(EsgSupplierContact.email == email, EsgSupplierContact.isActive.is_(True))
                                .order_by(EsgSupplierContact.createdAt))).scalars().all()[:3]:
        if await _on(db, c.partition):
            await S.send_sign_in(db, c, now)
    return {"sent": True, "message": "If this address belongs to a supplier contact, a sign-in link is on its way. It works once, for 30 minutes."}


class ConsumeIn(BaseModel):
    token: str = Field(..., max_length=200)


@router.post("/auth/consume")
@committed
async def consume(body: ConsumeIn, request: Request, db: AsyncSession = Depends(get_db)):
    now, ip = _now(), supplier_ip(request)
    signed = await auth.consume(db, body.token, now, ip, request.headers.get("user-agent"), otp_on=False)
    c = signed.contact
    if not await _on(db, c.partition):
        signed.row.revokedAt = now
        await _commit_and_raise(db, HTTPException(status.HTTP_410_GONE, {"code": "LINK_USED_OR_EXPIRED",
                                                                         "message": "The supplier portal is not available."}))
    settings = S.portal_settings(await S.tenant_setting(db, c.partition))
    signed.row.otpRequired = bool(settings["otp"] and c.mobile)
    await db.flush()
    if signed.row.otpRequired:
        await _send_otp(db, signed.row, c, now)
    await audit(db, c.partition, None, "SUPPLIER_SIGN_IN", "EsgSupplierContact", c.id, {"ip": ip, "otp": signed.row.otpRequired},
                actor_label=_label(c))
    return {"session": signed.session, "expiresAt": signed.row.expiresAt.isoformat(), "otpRequired": signed.row.otpRequired,
            "mobileHint": auth.mask_mobile(c.mobile) if signed.row.otpRequired else None, "next": signed.next_questionnaire,
            "locale": c.locale}


async def _send_otp(db: AsyncSession, s: EsgSupplierSession, c: EsgSupplierContact, now: datetime) -> None:
    code = auth.new_otp(s, now)
    company = await S.company_name(db, c.partition)
    db.add(EsgOutboxSms(partition=c.partition, toNumber=c.mobile, template="supplier.otp",
                        body=f"{code} is your {company} supplier portal code. It expires in 10 minutes. Do not share it.",
                        refKind="EsgSupplierSession", refId=s.id))


class OtpIn(BaseModel):
    code: str = Field(..., max_length=12)


@router.post("/auth/otp")
@committed
async def otp(body: OtpIn, request: Request, db: AsyncSession = Depends(get_db)):
    s, c = await _who(request, db, pending_otp=True)
    try:
        auth.check_otp(s, body.code, _now())
    except HTTPException as e:  # a wrong code still counts
        await _commit_and_raise(db, e)
    return {"ok": True}


@router.post("/auth/otp/resend")
@committed
async def otp_resend(request: Request, db: AsyncSession = Depends(get_db)):
    s, c = await _who(request, db, pending_otp=True)
    now = _now()
    if not s.otpRequired or s.otpVerifiedAt is not None:
        return {"sent": False}
    if await auth.limited(db, "REQUEST", "email", c.email, now):
        await _commit_and_raise(db, HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many codes. Wait a few minutes and try again."))
    await _send_otp(db, s, c, now)
    return {"sent": True, "mobileHint": auth.mask_mobile(c.mobile)}


@router.post("/auth/logout")
@committed
async def logout(request: Request, db: AsyncSession = Depends(get_db)):
    try:
        s, _ = await auth.session_of(db, request.headers.get(auth.HEADER), _now(), allow_pending_otp=True)
    except HTTPException:
        return {"ok": True}
    s.revokedAt = _now()
    return {"ok": True}


# ── the contact and their requests ──────────────────────────────────────────
@router.get("/me")
async def me(request: Request, db: AsyncSession = Depends(get_db)):
    _, c = await _who(request, db)
    partners = (await db.execute(select(M.ValueChainPartner).where(M.ValueChainPartner.partition == c.partition,
                                                                   M.ValueChainPartner.code == c.partnerCode))).scalars().all()
    by_id = {p.id: p for p in partners}
    qs = (await db.execute(select(M.SupplierQuestionnaire).where(M.SupplierQuestionnaire.partnerId.in_(list(by_id) or ["-"]))
                           .order_by(M.SupplierQuestionnaire.createdAt.desc()))).scalars().all()
    cams = {x.id: x.name for x in (await db.execute(select(EsgSupplierCampaign).where(
        EsgSupplierCampaign.id.in_([q.campaignId for q in qs if q.campaignId] or ["-"])))).scalars()}
    items = []
    for q in qs:
        st = S.state_label(q)
        if st == "EXPIRED":
            continue
        defn = await S.definition(db, c.partition, q.templateCode, q.templateVersion)
        rs = S.plain(await S.responses(db, q.id))
        done, asked = T.completeness(defn, rs)
        items.append({"id": q.id, "fy": by_id[q.partnerId].fyLabel, "state": st, "dueDate": q.dueDate.isoformat() if q.dueDate else None,
                      "campaign": cams.get(q.campaignId), "answered": done, "asked": asked,
                      "submittedAt": q.submittedAt.isoformat() if q.submittedAt else None,
                      "returnedFields": sum(1 for r in (await S.responses(db, q.id)).values() if r.reviewStatus == R_RETURNED)})
    order = {"RETURNED": 0, "NOT_OPENED": 1, "IN_PROGRESS": 1, "SUBMITTED": 2, "ACCEPTED": 3}
    items.sort(key=lambda x: (order.get(x["state"], 9), x["dueDate"] or ""))
    return {"contact": {"name": c.name, "email": c.email, "designation": c.designation, "locale": c.locale,
                        "remindersOff": c.remindersOff},
            "company": await S.company_name(db, c.partition), "partnerName": partners[0].name if partners else None,
            "requests": items}


class MeIn(BaseModel):
    locale: str | None = Field(None, pattern="^(en|hi|kn|ta)$")
    remindersOff: bool | None = None


@router.patch("/me")
@committed
async def update_me(body: MeIn, request: Request, db: AsyncSession = Depends(get_db)):
    _, c = await _who(request, db)
    if body.locale:
        c.locale = body.locale
    if body.remindersOff is not None and body.remindersOff != c.remindersOff:
        c.remindersOff, c.remindersOffAt = body.remindersOff, _now() if body.remindersOff else None
        await audit(db, c.partition, None, "SUPPLIER_REMINDERS", "EsgSupplierContact", c.id, {"off": c.remindersOff}, actor_label=_label(c))
    return {"locale": c.locale, "remindersOff": c.remindersOff}


def _answer_out(q: dict, r: M.SupplierResponse) -> dict:
    numeric = q["kind"] in ("number", "percent")
    return {"questionCode": r.questionCode,
            "numericValue": (r.enteredValue if r.enteredValue is not None else r.numericValue) if numeric else None,
            "unit": (r.enteredUnit or q.get("unit")) if numeric else None, "answer": r.answer, "evidenceId": r.evidenceId,
            "prefillSource": r.prefillSource, "reviewStatus": r.reviewStatus,
            "reviewComment": r.reviewComment if r.reviewStatus == R_RETURNED else None,
            "savedAt": (r.updatedAt or r.answeredAt).isoformat() if (r.updatedAt or r.answeredAt) else None}


@router.get("/requests/{qid}")
async def get_request(qid: str, request: Request, locale: str | None = None, db: AsyncSession = Depends(get_db)):
    _, c = await _who(request, db)
    q, p = await _mine(db, c, qid)
    now = _now()
    if q.openedAt is None:
        q.openedAt = now
    q.accessCount = (q.accessCount or 0) + 1
    loc = locale if locale in LOCALES else c.locale
    settings = S.portal_settings(await S.tenant_setting(db, c.partition))
    defn = await S.definition(db, c.partition, q.templateCode, q.templateVersion)
    shown, how = await S.localised(db, c.partition, q.templateCode, defn, loc, settings["machineTranslations"])
    rs = await S.responses(db, q.id)
    qs = T.by_code(defn)
    ev = await S.evidence_of(db, q.id)
    editable = q.status not in (Q_SUBMITTED, Q_ACCEPTED)
    offered = await S.offered(db, q, p, defn) if editable else {}
    for code, o in offered.items():  # the offered figure in the unit the question shows
        o["unit"] = qs[code].get("unit") if qs[code]["kind"] in ("number", "percent") else None
    probs = T.problems(defn, S.plain(rs), {e.id for e in ev}) if editable else []
    done, asked = T.completeness(defn, S.plain(rs))
    cam = (await db.execute(select(EsgSupplierCampaign).where(EsgSupplierCampaign.id == q.campaignId))).scalar_one_or_none() if q.campaignId else None
    return {
        "id": q.id, "company": await S.company_name(db, c.partition), "partnerName": p.name, "fy": p.fyLabel,
        "dueDate": q.dueDate.isoformat() if q.dueDate else None, "state": S.state_label(q), "editable": editable,
        "round": q.submitCount, "submittedAt": q.submittedAt.isoformat() if q.submittedAt else None,
        "attestation": {"name": q.attestName, "designation": q.attestDesignation, "at": q.attestedAt.isoformat() if q.attestedAt else None}
        if q.attestedAt else None,
        "reviewNote": q.reviewNote if q.status in ("RETURNED", Q_ACCEPTED) else None,
        "locale": loc, "translation": {"machine": sum(1 for v in how.values() if v == "machine"),
                                       "english": sum(1 for v in how.values() if v == "english") if loc != "en" else 0},
        "template": {"code": q.templateCode, "version": q.templateVersion, **shown},
        "answers": [_answer_out(qs[c_], r) for c_, r in rs.items() if c_ in qs],
        "offered": [{"questionCode": k, **v} for k, v in offered.items() if k not in rs],
        "evidence": [{"id": e.id, "name": e.originalName, "sizeBytes": e.sizeBytes, "mimeType": e.mimeType} for e in ev],
        "problems": probs, "answered": done, "asked": asked,
        "attributes": T.attribute_coverage(defn, S.plain(rs)),
        "scorecard": bool(settings["scorecard"] and (cam is None or cam.shareScorecard)),
    }


class ItemIn(BaseModel):
    questionCode: str = Field(..., max_length=60)
    numericValue: float | None = None
    unit: str | None = Field(None, max_length=40)
    answer: str | None = Field(None, max_length=2000)
    evidenceId: str | None = Field(None, max_length=60)
    prefillSource: str | None = Field(None, max_length=20)


class SaveIn(BaseModel):
    items: list[ItemIn] = Field(..., max_length=100)


@router.put("/requests/{qid}/answers")
@committed
async def save_answers(qid: str, body: SaveIn, request: Request, db: AsyncSession = Depends(get_db)):
    _, c = await _who(request, db)
    q, p = await _mine(db, c, qid)
    now = _now()
    defn = await S.definition(db, c.partition, q.templateCode, q.templateVersion)
    bad = await S.save(db, q, defn, [i.model_dump() for i in body.items], now)
    rs = await S.responses(db, q.id)
    done, asked = T.completeness(defn, S.plain(rs))
    # figures worked out from the answers (totals, intensities, shares), to show beside them
    derived = [{"questionCode": x["code"], "numericValue": rs[x["code"]].numericValue if x["code"] in rs else None, "unit": x.get("unit")}
               for x in T.questions(defn) if T.is_derived(x)]
    return {"savedAt": now.isoformat(), "state": S.state_label(q), "rejected": bad, "answered": done, "asked": asked,
            "problems": T.problems(defn, S.plain(rs), {e.id for e in await S.evidence_of(db, q.id)}), "derived": derived,
            "attributes": T.attribute_coverage(defn, S.plain(rs))}


@router.post("/requests/{qid}/evidence")
@committed
async def upload(qid: str, request: Request, file: UploadFile = File(...), questionCode: str | None = Form(None),
                 db: AsyncSession = Depends(get_db)):
    _, c = await _who(request, db)
    q, p = await _mine(db, c, qid)
    if q.status in (Q_SUBMITTED, Q_ACCEPTED):
        raise HTTPException(status.HTTP_409_CONFLICT, "These answers have been submitted and can no longer be changed.")
    defn = await S.definition(db, c.partition, q.templateCode, q.templateVersion)
    if questionCode and questionCode not in T.by_code(defn):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Unknown question")
    content = await file.read(MAX_UPLOAD + 1)
    if not content:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "The file is empty")
    if len(content) > MAX_UPLOAD:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "Files up to 10 MB are accepted")
    mime = (file.content_type or mimetypes.guess_type(file.filename or "")[0] or "application/octet-stream").split(";")[0]
    if not (mime in ALLOWED_MIME or mime in ("image/jpeg", "image/png", "image/webp")):
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "Upload a PDF, a photo, or a CSV / XLSX file")
    sha, key = store_bytes(q.partition, content, mimetypes.guess_extension(mime) or "")
    name = (file.filename or "evidence").replace("\\", "/").split("/")[-1][:200]
    e = M.EsgEvidence(partition=q.partition, plantId=None, storageKey=key, sha256=sha, sizeBytes=len(content), mimeType=mime,
                      originalName=name, captureMethod="UPLOAD", capturedById=_label(c), capturedAt=_now())
    db.add(e)
    await db.flush()
    db.add(M.EsgEvidenceLink(evidenceId=e.id, recordId=q.id, recordKind="SUPPLIER_QUESTIONNAIRE"))
    db.add(M.EsgEvidenceAccess(evidenceId=e.id, userId=None, actorLabel=_label(c), action="UPLOAD", ip=supplier_ip(request)))
    await audit(db, q.partition, None, "SUPPLIER_EVIDENCE_UPLOAD", "EsgEvidence", e.id,
                {"questionnaireId": q.id, "questionCode": questionCode, "sha256": sha, "ip": supplier_ip(request)}, actor_label=_label(c))
    return {"id": e.id, "name": e.originalName, "sizeBytes": e.sizeBytes, "mimeType": mime, "questionCode": questionCode}


class SubmitIn(BaseModel):
    name: str = Field(..., max_length=200)
    designation: str = Field(..., max_length=200)
    agreed: bool


@router.post("/requests/{qid}/submit")
@committed
async def submit(qid: str, body: SubmitIn, request: Request, db: AsyncSession = Depends(get_db)):
    _, c = await _who(request, db)
    q, p = await _mine(db, c, qid)
    defn = await S.definition(db, c.partition, q.templateCode, q.templateVersion)
    out = await S.submit(db, q, p, defn, contact=c, name=body.name, designation=body.designation, agreed=body.agreed,
                         ip=supplier_ip(request), now=_now(), actor_label=_label(c))
    return out


@router.get("/requests/{qid}/scorecard")
async def scorecard(qid: str, request: Request, db: AsyncSession = Depends(get_db)):
    _, c = await _who(request, db)
    q, p = await _mine(db, c, qid)
    settings = S.portal_settings(await S.tenant_setting(db, c.partition))
    cam = (await db.execute(select(EsgSupplierCampaign).where(EsgSupplierCampaign.id == q.campaignId))).scalar_one_or_none() if q.campaignId else None
    if not settings["scorecard"] or (cam is not None and not cam.shareScorecard):
        raise _nf()
    defn = await S.definition(db, c.partition, q.templateCode, q.templateVersion)
    return await S.scorecard(db, q, p, defn)


# ── stop reminders (no sign-in: the link in every reminder) ─────────────────
class OptOutIn(BaseModel):
    c: str = Field(..., max_length=60)
    s: str = Field(..., max_length=60)
    off: bool = True


@router.post("/reminders")
@committed
async def reminders_off(body: OptOutIn, db: AsyncSession = Depends(get_db)):
    if not auth.optout_ok(body.c, body.s):
        raise _nf()
    c = (await db.execute(select(EsgSupplierContact).where(EsgSupplierContact.id == body.c))).scalar_one_or_none()
    if c is None:
        raise _nf()
    if c.remindersOff != body.off:
        c.remindersOff, c.remindersOffAt = body.off, _now() if body.off else None
        await audit(db, c.partition, None, "SUPPLIER_REMINDERS", "EsgSupplierContact", c.id, {"off": body.off, "via": "email link"},
                    actor_label=_label(c))
    return {"remindersOff": c.remindersOff, "company": await S.company_name(db, c.partition)}
