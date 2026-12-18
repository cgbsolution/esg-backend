"""Supplier portal, COMPANY side (WS7): contacts, campaigns and their status board,
questionnaire versions and their translations, and the review of supplier answers.

Everything here needs the value-chain permission and the ``ff_supplier_portal``
flag; settings, questionnaire versions and reviewing translations need ESG.ADMIN.
Supplier answers are only used once a reviewer accepts them here; a blocking
check needs a reason and a justification of at least 20 characters to accept.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import get_db
from app.esg.committed import committed
from .. import models as M
from ..access import EsgCtx, audit, require_esg
from ..ai.client import AiError
from ..common import user_names
from ..flags import need_flag
from ..models_quality import REASON_CODES
from ..models_supplier import (C_ACTIVE, C_CLOSED, C_DRAFT, LOCALES, Q_SUBMITTED, T_DRAFT, T_PUBLISHED, T_RETIRED, TR_REVIEWED, EsgQuestionnaireTemplate, EsgSupplierCampaign, EsgSupplierContact, EsgTranslation)
from ..suppliers import checks as C
from ..suppliers import service as S
from ..suppliers import templates as T
from ..suppliers import translate as TR

router = APIRouter(prefix="/api/esg/suppliers", tags=["esg-suppliers"])
UTC = timezone.utc
VC, VC_MOD, FLAG = "ESG.VALUE_CHAIN", "ESG_VALUE_CHAIN", "ff_supplier_portal"


def _now() -> datetime:
    return datetime.now(UTC)


def vc():
    dep = require_esg(VC, VC_MOD)

    async def _d(ctx: EsgCtx = Depends(dep)) -> EsgCtx:
        need_flag(ctx, FLAG)
        return ctx
    return _d


def _admin(ctx: EsgCtx) -> None:
    if not ctx.has("ESG.ADMIN"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only an ESG administrator can change this.")


def _iso(v) -> str | None:
    return v.isoformat() if v else None


# ── settings ────────────────────────────────────────────────────────────────
@router.get("/settings")
async def get_settings(ctx: EsgCtx = Depends(vc())):
    return {**S.portal_settings(ctx.setting), "canEdit": ctx.has("ESG.ADMIN")}


class SettingsIn(BaseModel):
    otp: bool | None = None
    scorecard: bool | None = None
    machineTranslations: bool | None = None


@router.put("/settings")
@committed
async def put_settings(body: SettingsIn, ctx: EsgCtx = Depends(vc()), db: AsyncSession = Depends(get_db)):
    _admin(ctx)
    before = S.portal_settings(ctx.setting)
    after = before | {k: v for k, v in body.model_dump().items() if v is not None}
    ctx.setting.settingsJson = {**(ctx.setting.settingsJson or {}), "supplierPortal": after}
    await audit(db, ctx.partition, ctx.user, "SUPPLIER_PORTAL_SETTINGS", "EsgTenantSetting", ctx.setting.id, None, before=before, after=after)
    return after


# ── contacts ────────────────────────────────────────────────────────────────
def _contact_out(c: EsgSupplierContact) -> dict:
    return {"id": c.id, "partnerCode": c.partnerCode, "name": c.name, "email": c.email, "mobile": c.mobile, "designation": c.designation,
            "locale": c.locale, "isActive": c.isActive, "remindersOff": c.remindersOff, "lastSignInAt": _iso(c.lastSignInAt)}


@router.get("/contacts")
async def contacts(partnerCode: str | None = None, ctx: EsgCtx = Depends(vc()), db: AsyncSession = Depends(get_db)):
    q = select(EsgSupplierContact).where(EsgSupplierContact.partition == ctx.partition)
    if partnerCode:
        q = q.where(EsgSupplierContact.partnerCode == partnerCode)
    return {"items": [_contact_out(c) for c in (await db.execute(q.order_by(EsgSupplierContact.partnerCode, EsgSupplierContact.email))).scalars()]}


class ContactIn(BaseModel):
    partnerCode: str = Field(..., max_length=60)
    name: str = Field(..., min_length=2, max_length=200)
    email: str = Field(..., pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$", max_length=200)
    mobile: str | None = Field(None, pattern=r"^\+[1-9][0-9]{7,14}$")
    designation: str | None = Field(None, max_length=200)
    locale: str = Field("en", pattern="^(en|hi|kn|ta)$")


@router.post("/contacts")
@committed
async def add_contact(body: ContactIn, ctx: EsgCtx = Depends(vc()), db: AsyncSession = Depends(get_db)):
    exists = (await db.execute(select(func.count()).select_from(M.ValueChainPartner).where(
        M.ValueChainPartner.partition == ctx.partition, M.ValueChainPartner.code == body.partnerCode))).scalar_one()
    if not exists:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Partner not found")
    email = body.email.strip().lower()
    dup = (await db.execute(select(EsgSupplierContact).where(EsgSupplierContact.partition == ctx.partition,
                                                             EsgSupplierContact.partnerCode == body.partnerCode,
                                                             EsgSupplierContact.email == email))).scalar_one_or_none()
    if dup is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "This person is already a contact of this partner.")
    c = EsgSupplierContact(partition=ctx.partition, partnerCode=body.partnerCode, name=body.name.strip(), email=email, mobile=body.mobile,
                           designation=body.designation, locale=body.locale, createdById=ctx.user.id)
    db.add(c)
    await db.flush()
    await audit(db, ctx.partition, ctx.user, "SUPPLIER_CONTACT_ADD", "EsgSupplierContact", c.id, None, after=_contact_out(c))
    return _contact_out(c)


class ContactPatch(BaseModel):
    name: str | None = Field(None, min_length=2, max_length=200)
    mobile: str | None = Field(None, pattern=r"^(\+[1-9][0-9]{7,14})?$")
    designation: str | None = Field(None, max_length=200)
    locale: str | None = Field(None, pattern="^(en|hi|kn|ta)$")
    isActive: bool | None = None


@router.patch("/contacts/{cid}")
@committed
async def edit_contact(cid: str, body: ContactPatch, ctx: EsgCtx = Depends(vc()), db: AsyncSession = Depends(get_db)):
    c = (await db.execute(select(EsgSupplierContact).where(EsgSupplierContact.id == cid))).scalar_one_or_none()
    if c is None or c.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Contact not found")
    before = _contact_out(c)
    for k, v in body.model_dump(exclude_unset=True).items():
        setattr(c, k, (v or None) if k == "mobile" else v)
    if body.isActive is False:  # a contact taken off can no longer sign in, including sessions already open
        from ..models_supplier import EsgSupplierSession
        for s in (await db.execute(select(EsgSupplierSession).where(EsgSupplierSession.contactId == c.id,
                                                                    EsgSupplierSession.revokedAt.is_(None)))).scalars():
            s.revokedAt = _now()
    await audit(db, ctx.partition, ctx.user, "SUPPLIER_CONTACT_EDIT", "EsgSupplierContact", c.id, None, before=before, after=_contact_out(c))
    return _contact_out(c)


# ── campaigns ───────────────────────────────────────────────────────────────
class FilterIn(BaseModel):
    flag: str | None = Field("FLAGGED", pattern="^(FLAGGED|TWO_PCT|TOP_TEN|MSME|ALL)$")
    category: str | None = Field(None, max_length=60)
    side: str | None = Field(None, pattern="^(UPSTREAM|DOWNSTREAM)$")
    partnerCodes: list[str] | None = Field(None, max_length=500)


class CampaignIn(BaseModel):
    name: str = Field(..., min_length=3, max_length=200)
    fy: str = Field(..., max_length=20)
    dueDate: date
    filter: FilterIn = FilterIn()
    templateVersion: int | None = None
    reminderDays: list[int] = Field([14, 7, 2], max_length=10)
    overdueEveryDays: int = Field(7, ge=1, le=60)
    managers: dict[str, str] | None = None  # partner category -> user id
    message: str | None = Field(None, max_length=2000)
    shareScorecard: bool = True


async def _cam(db: AsyncSession, ctx: EsgCtx, cid: str) -> EsgSupplierCampaign:
    c = (await db.execute(select(EsgSupplierCampaign).where(EsgSupplierCampaign.id == cid))).scalar_one_or_none()
    if c is None or c.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Campaign not found")
    return c


def _cam_out(c: EsgSupplierCampaign, counts: dict | None = None, names: dict | None = None) -> dict:
    return {"id": c.id, "name": c.name, "fy": c.fy, "templateCode": c.templateCode, "templateVersion": c.templateVersion,
            "dueDate": c.dueDate.isoformat(), "filter": c.filterJson, "reminderDays": c.reminderDaysJson, "overdueEveryDays": c.overdueEveryDays,
            "managers": c.managersJson or {}, "message": c.message, "shareScorecard": c.shareScorecard, "status": c.status,
            "createdBy": (names or {}).get(c.createdById), "launchedAt": _iso(c.launchedAt), "closedAt": _iso(c.closedAt),
            "counts": counts or {}}


@router.get("/campaigns")
async def campaigns(ctx: EsgCtx = Depends(vc()), db: AsyncSession = Depends(get_db)):
    cams = (await db.execute(select(EsgSupplierCampaign).where(EsgSupplierCampaign.partition == ctx.partition)
                             .order_by(EsgSupplierCampaign.createdAt.desc()))).scalars().all()
    counts: dict[str, dict] = defaultdict(lambda: defaultdict(int))
    for q in (await db.execute(select(M.SupplierQuestionnaire).where(M.SupplierQuestionnaire.campaignId.in_([c.id for c in cams] or ["-"])))).scalars():
        counts[q.campaignId][S.state_label(q)] += 1
    names = await user_names(db, {c.createdById for c in cams})
    fys = sorted({f for (f,) in (await db.execute(select(M.ValueChainPartner.fyLabel).where(M.ValueChainPartner.partition == ctx.partition).distinct())).all()})
    asked: dict[tuple, int] = {}
    items = []
    for c in cams:
        key = (c.templateCode, c.templateVersion)
        if key not in asked:
            asked[key] = T.attribute_coverage(await S.definition(db, ctx.partition, *key))["asked"]
        items.append({**_cam_out(c, dict(counts[c.id]), names), "attributesAsked": asked[key], "attributesTotal": len(T.ATTRIBUTES)})
    dv = await S.default_version(db, ctx.partition)
    return {"items": items, "fys": fys, "defaultVersion": dv,
            "defaultAttributesAsked": T.attribute_coverage(await S.definition(db, ctx.partition, T.CODE, dv))["asked"]}


async def _check(db: AsyncSession, ctx: EsgCtx, body: CampaignIn) -> tuple[int, list]:
    if body.dueDate < date.today():
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The due date cannot be in the past.")
    if any(d < 1 or d > 90 for d in body.reminderDays):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Reminders can be 1 to 90 days before the due date.")
    version = body.templateVersion
    if version is None:
        version = await S.default_version(db, ctx.partition)
    row = await S.template_row(db, ctx.partition, T.CODE, version)
    if row is not None and row.status != T_PUBLISHED or row is None and (T.CODE, version) not in T.BUILT_IN:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Version {version} of the questionnaire is not published.")
    if body.managers:
        from ..tenancy import tenant_user_ids
        ok = await tenant_user_ids(db, ctx.partition)
        if any(u not in ok for u in body.managers.values()):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "A category manager is not a person of your company.")
    f = body.filter.model_dump(exclude_none=True)
    partners = await S.targets(db, ctx.partition, body.fy, {**f, "flag": f.get("flag") if f.get("flag") != "ALL" else "NONE"})
    if not partners:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "No partner of that year matches this choice.")
    return version, partners


@router.post("/campaigns/preview")
async def preview(body: CampaignIn, ctx: EsgCtx = Depends(vc()), db: AsyncSession = Depends(get_db)):
    _, partners = await _check(db, ctx, body)
    contacts_by = defaultdict(int)
    for c in (await db.execute(select(EsgSupplierContact).where(EsgSupplierContact.partition == ctx.partition,
                                                                EsgSupplierContact.isActive.is_(True)))).scalars():
        contacts_by[c.partnerCode] += 1
    return {"partners": [{"code": p.code, "name": p.name, "category": p.category, "sharePct": p.sharePct, "contacts": contacts_by[p.code]}
                         for p in partners],
            "withoutContact": sum(1 for p in partners if not contacts_by[p.code])}


@router.post("/campaigns")
@committed
async def create_campaign(body: CampaignIn, ctx: EsgCtx = Depends(vc()), db: AsyncSession = Depends(get_db)):
    version, partners = await _check(db, ctx, body)
    await S.ensure_built_ins(db, ctx.partition, ctx.user.id)  # the version asked is stored, so it never changes under the campaign
    f = body.filter.model_dump(exclude_none=True)
    c = EsgSupplierCampaign(partition=ctx.partition, name=body.name.strip(), fy=body.fy, templateCode=T.CODE, templateVersion=version,
                            dueDate=body.dueDate, filterJson={**f, "flag": f.get("flag") if f.get("flag") != "ALL" else "NONE"},
                            reminderDaysJson=sorted(set(body.reminderDays), reverse=True), overdueEveryDays=body.overdueEveryDays,
                            managersJson=body.managers or None, message=body.message, shareScorecard=body.shareScorecard, status=C_DRAFT,
                            createdById=ctx.user.id)
    db.add(c)
    await db.flush()
    await audit(db, ctx.partition, ctx.user, "CAMPAIGN_CREATE", "EsgSupplierCampaign", c.id, {"partners": len(partners)}, after=_cam_out(c))
    return _cam_out(c)


@router.get("/campaigns/{cid}")
async def campaign(cid: str, ctx: EsgCtx = Depends(vc()), db: AsyncSession = Depends(get_db)):
    c = await _cam(db, ctx, cid)
    rows = await S.board(db, ctx.partition, c)
    counts: dict[str, int] = defaultdict(int)
    for r in rows:
        counts[r["state"]] += 1
    names = await user_names(db, {c.createdById, *(c.managersJson or {}).values()})
    out = _cam_out(c, dict(counts), names)
    out["managerNames"] = {k: names.get(v) for k, v in (c.managersJson or {}).items()}
    out["board"] = rows
    out["attributes"] = T.attribute_coverage(await S.definition(db, ctx.partition, c.templateCode, c.templateVersion))
    out["reminders"] = await S.reminder_plan(db, c, _now())
    if c.status == C_DRAFT:
        out["targets"] = [{"code": p.code, "name": p.name, "category": p.category, "sharePct": p.sharePct}
                          for p in await S.targets(db, ctx.partition, c.fy, c.filterJson or {})]
    return out


@router.post("/campaigns/{cid}/launch")
@committed
async def launch(cid: str, ctx: EsgCtx = Depends(vc()), db: AsyncSession = Depends(get_db)):
    c = await _cam(db, ctx, cid)
    if c.status != C_DRAFT:
        raise HTTPException(status.HTTP_409_CONFLICT, "This campaign has already been launched.")
    return await S.launch(db, ctx, c, _now())


@router.post("/campaigns/{cid}/close")
@committed
async def close(cid: str, ctx: EsgCtx = Depends(vc()), db: AsyncSession = Depends(get_db)):
    c = await _cam(db, ctx, cid)
    if c.status == C_CLOSED:
        raise HTTPException(status.HTTP_409_CONFLICT, "This campaign is already closed.")
    before = c.status
    c.status, c.closedAt = C_CLOSED, _now()
    await audit(db, ctx.partition, ctx.user, "CAMPAIGN_CLOSE", "EsgSupplierCampaign", c.id, None, before={"status": before}, after={"status": C_CLOSED})
    return _cam_out(c)


class RemindIn(BaseModel):
    questionnaireIds: list[str] | None = Field(None, max_length=500)


@router.post("/campaigns/{cid}/remind")
@committed
async def remind_now(cid: str, body: RemindIn, ctx: EsgCtx = Depends(vc()), db: AsyncSession = Depends(get_db)):
    """A reminder now, to everyone not yet submitted (or the ones chosen). Once per questionnaire a day."""
    c = await _cam(db, ctx, cid)
    if c.status != C_ACTIVE:
        raise HTTPException(status.HTTP_409_CONFLICT, "Only a running campaign sends reminders.")
    now = _now()
    rows = (await db.execute(select(M.SupplierQuestionnaire, M.ValueChainPartner).join(
        M.ValueChainPartner, M.ValueChainPartner.id == M.SupplierQuestionnaire.partnerId).where(
        M.SupplierQuestionnaire.campaignId == c.id, M.SupplierQuestionnaire.status.in_(S.OPEN_STATES)))).all()
    sent = 0
    for q, p in rows:
        if body.questionnaireIds and q.id not in body.questionnaireIds:
            continue
        left = (q.dueDate - now.astimezone(S.IST).date()).days
        kind = "reminder" if left >= 0 else "overdue"
        n = await S._mail_contacts(db, q, p, kind, now, extra={"days": abs(left)}, link_purpose="REMINDER",
                                   dedupe=f"sq:{q.id}:manual:{now.astimezone(S.IST).date().isoformat()}", only_reminders=True)
        if n:
            q.lastReminderAt = now
        sent += n
    await audit(db, ctx.partition, ctx.user, "CAMPAIGN_REMIND", "EsgSupplierCampaign", c.id, {"emails": sent})
    return {"emails": sent}


# ── questionnaire versions ──────────────────────────────────────────────────
def _tpl_out(t: EsgQuestionnaireTemplate, names: dict | None = None, full: bool = False) -> dict:
    out = {"id": t.id, "code": t.code, "version": t.version, "title": t.title, "status": t.status, "note": t.note,
           "questions": len(T.questions(t.definitionJson)), "sections": len(t.definitionJson.get("sections", [])),
           "attributesAsked": T.attribute_coverage(t.definitionJson)["asked"],
           "publishedAt": _iso(t.publishedAt), "publishedBy": (names or {}).get(t.publishedById), "fingerprint": T.fingerprint(t.definitionJson)}
    if full:
        out["definition"] = t.definitionJson
    return out


@router.get("/templates")
async def templates(ctx: EsgCtx = Depends(vc()), db: AsyncSession = Depends(get_db)):
    await S.ensure_built_ins(db, ctx.partition)  # a release can bring a new built-in version
    rows = (await db.execute(select(EsgQuestionnaireTemplate).where(EsgQuestionnaireTemplate.partition == ctx.partition)
                             .order_by(EsgQuestionnaireTemplate.code, EsgQuestionnaireTemplate.version.desc()))).scalars().all()
    names = await user_names(db, {t.publishedById for t in rows})
    return {"items": [_tpl_out(t, names) for t in rows], "canEdit": ctx.has("ESG.ADMIN"),
            "kinds": list(T.KINDS), "evidenceRules": list(T.EVIDENCE), "detailRules": list(T.DETAIL), "units": T.UNITS}


@router.get("/templates/{code}/{version}")
async def template(code: str, version: int, ctx: EsgCtx = Depends(vc()), db: AsyncSession = Depends(get_db)):
    t = await S.template_row(db, ctx.partition, code, version)
    if t is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Questionnaire version not found")
    return _tpl_out(t, await user_names(db, {t.publishedById}), full=True)


class TemplateIn(BaseModel):
    definition: dict
    note: str | None = Field(None, max_length=2000)


@router.post("/templates/{code}")
@committed
async def new_version(code: str, body: TemplateIn, ctx: EsgCtx = Depends(vc()), db: AsyncSession = Depends(get_db)):
    """A new draft version. Published versions never change: answers keep the version they were given against."""
    _admin(ctx)
    errs = T.validate(body.definition)
    if errs:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, {"message": errs[0], "errors": errs})
    await S.ensure_built_ins(db, ctx.partition, ctx.user.id)  # so a new version never takes a built-in version's number
    top = (await db.execute(select(func.max(EsgQuestionnaireTemplate.version)).where(
        EsgQuestionnaireTemplate.partition == ctx.partition, EsgQuestionnaireTemplate.code == code))).scalar_one()
    if top is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Questionnaire not found")
    t = EsgQuestionnaireTemplate(partition=ctx.partition, code=code, version=top + 1, title=body.definition["title"], status=T_DRAFT,
                                 definitionJson=body.definition, note=body.note, createdById=ctx.user.id)
    db.add(t)
    await db.flush()
    await audit(db, ctx.partition, ctx.user, "QUESTIONNAIRE_VERSION_ADD", "EsgQuestionnaireTemplate", t.id,
                {"code": code, "version": t.version, "fingerprint": T.fingerprint(body.definition)})
    return _tpl_out(t, full=True)


@router.post("/templates/{code}/{version}/publish")
@committed
async def publish(code: str, version: int, ctx: EsgCtx = Depends(vc()), db: AsyncSession = Depends(get_db)):
    _admin(ctx)
    t = await S.template_row(db, ctx.partition, code, version)
    if t is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Questionnaire version not found")
    if t.status != T_DRAFT:
        raise HTTPException(status.HTTP_409_CONFLICT, "Only a draft can be published.")
    t.status, t.publishedById, t.publishedAt = T_PUBLISHED, ctx.user.id, _now()
    await audit(db, ctx.partition, ctx.user, "QUESTIONNAIRE_VERSION_PUBLISH", "EsgQuestionnaireTemplate", t.id,
                {"code": code, "version": version, "fingerprint": T.fingerprint(t.definitionJson)}, before={"status": T_DRAFT},
                after={"status": T_PUBLISHED})
    return _tpl_out(t)


@router.post("/templates/{code}/{version}/retire")
@committed
async def retire(code: str, version: int, ctx: EsgCtx = Depends(vc()), db: AsyncSession = Depends(get_db)):
    _admin(ctx)
    t = await S.template_row(db, ctx.partition, code, version)
    if t is None or t.status != T_PUBLISHED:
        raise HTTPException(status.HTTP_409_CONFLICT, "Only a published version can be retired.")
    t.status = T_RETIRED
    await audit(db, ctx.partition, ctx.user, "QUESTIONNAIRE_VERSION_RETIRE", "EsgQuestionnaireTemplate", t.id, None,
                before={"status": T_PUBLISHED}, after={"status": T_RETIRED})
    return _tpl_out(t)


# ── translations ────────────────────────────────────────────────────────────
@router.get("/translations")
async def translations(code: str = T.CODE, version: int | None = None, locale: str = Query("kn", pattern="^(hi|kn|ta)$"),
                       ctx: EsgCtx = Depends(vc()), db: AsyncSession = Depends(get_db)):
    if version is None:
        version = await S.default_version(db, ctx.partition) if code == T.CODE else \
            getattr(await S.latest_published(db, ctx.partition, code), "version", 1)
    defn = await S.definition(db, ctx.partition, code, version)
    have = await TR.existing(db, ctx.partition, code)
    names = await user_names(db, {t.reviewedById for t in have.values()})
    items = []
    for k, english in T.text_keys(defn).items():
        t = have.get((k, locale))
        current = t is not None and t.sourceHash == T.source_hash(english)
        items.append({"key": k, "english": english, "id": t.id if t else None, "text": t.text if t else None,
                      "status": (t.status if current else "STALE") if t else "MISSING", "aiCallId": t.aiCallId if t else None,
                      "reviewedBy": names.get(t.reviewedById) if t else None, "reviewedAt": _iso(t.reviewedAt) if t else None})
    summary = defaultdict(int)
    for i in items:
        summary[i["status"]] += 1
    return {"code": code, "version": version, "locale": locale, "items": items, "summary": dict(summary), "canEdit": ctx.has("ESG.ADMIN"),
            "locales": [x for x in LOCALES if x != "en"]}


class TranslationIn(BaseModel):
    code: str = T.CODE
    version: int
    key: str = Field(..., max_length=120)
    locale: str = Field(..., pattern="^(hi|kn|ta)$")
    text: str = Field(..., min_length=1, max_length=4000)


@router.put("/translations")
@committed
async def save_translation(body: TranslationIn, ctx: EsgCtx = Depends(vc()), db: AsyncSession = Depends(get_db)):
    """A person's translation, or their check of a machine draft: stored as REVIEWED."""
    _admin(ctx)
    defn = await S.definition(db, ctx.partition, body.code, body.version)
    english = T.text_keys(defn).get(body.key)
    if english is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This text is not in that questionnaire version.")
    have = await TR.existing(db, ctx.partition, body.code)
    t = have.get((body.key, body.locale))
    before = {"text": t.text, "status": t.status} if t else None
    if t is None:
        t = EsgTranslation(partition=ctx.partition, namespace=f"qt:{body.code}", key=body.key, locale=body.locale, text="", sourceHash="")
        db.add(t)
    t.text, t.status, t.sourceHash, t.reviewedById, t.reviewedAt = body.text.strip(), TR_REVIEWED, T.source_hash(english), ctx.user.id, _now()
    await db.flush()
    await audit(db, ctx.partition, ctx.user, "TRANSLATION_REVIEW", "EsgTranslation", t.id, {"key": body.key, "locale": body.locale},
                before=before, after={"text": t.text, "status": TR_REVIEWED})
    return {"id": t.id, "status": t.status}


class DraftIn(BaseModel):
    code: str = T.CODE
    version: int
    locales: list[str] = Field(["hi", "kn", "ta"], max_length=3)


@router.post("/translations/draft")
@committed
async def draft_translations(body: DraftIn, ctx: EsgCtx = Depends(vc()), db: AsyncSession = Depends(get_db)):
    _admin(ctx)
    defn = await S.definition(db, ctx.partition, body.code, body.version)
    try:
        out = await TR.draft(db, ctx.partition, body.code, defn, body.locales, user_id=ctx.user.id, now=_now())
    except AiError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(e)) from e
    await audit(db, ctx.partition, ctx.user, "TRANSLATION_DRAFT", "EsgTranslation", None, {"code": body.code, "version": body.version, **out})
    return out


# ── review of supplier answers ──────────────────────────────────────────────
@router.get("/review")
async def review_list(state: str = Query("SUBMITTED", pattern="^(SUBMITTED|RETURNED|ACCEPTED|ALL)$"), fy: str | None = None,
                      ctx: EsgCtx = Depends(vc()), db: AsyncSession = Depends(get_db)):
    want = {"SUBMITTED": [Q_SUBMITTED], "RETURNED": ["RETURNED"], "ACCEPTED": ["REVIEWED"], "ALL": [Q_SUBMITTED, "RETURNED", "REVIEWED"]}[state]
    q = (select(M.SupplierQuestionnaire, M.ValueChainPartner).join(M.ValueChainPartner, M.ValueChainPartner.id == M.SupplierQuestionnaire.partnerId)
         .where(M.SupplierQuestionnaire.partition == ctx.partition, M.SupplierQuestionnaire.status.in_(want)))
    if fy:
        q = q.where(M.ValueChainPartner.fyLabel == fy)
    rows = (await db.execute(q.order_by(M.SupplierQuestionnaire.submittedAt.desc().nulls_last()))).all()
    found = await S.findings(db, [x.id for x, _ in rows], open_only=state == "SUBMITTED")
    counts = {s: n for s, n in (await db.execute(select(M.SupplierQuestionnaire.status, func.count()).where(
        M.SupplierQuestionnaire.partition == ctx.partition).group_by(M.SupplierQuestionnaire.status))).all()}
    items = [{"questionnaireId": x.id, "partnerId": p.id, "partnerCode": p.code, "partnerName": p.name, "category": p.category,
              "fy": p.fyLabel, "sharePct": p.sharePct, "state": S.state_label(x), "round": x.submitCount,
              "submittedAt": _iso(x.submittedAt), "attestName": x.attestName, "attestDesignation": x.attestDesignation,
              "flags": len(found.get(x.id, [])), "blocking": sum(1 for a in found.get(x.id, []) if a.severity == C.BLOCK),
              "worst": C.worst([{"severity": a.severity} for a in found.get(x.id, [])])} for x, p in rows]
    return {"items": items, "counts": {"SUBMITTED": counts.get(Q_SUBMITTED, 0), "RETURNED": counts.get("RETURNED", 0),
                                       "ACCEPTED": counts.get("REVIEWED", 0)},
            "reasonCodes": REASON_CODES, "minJustification": S.MIN_JUSTIFICATION}


async def _q(db: AsyncSession, ctx: EsgCtx, qid: str) -> M.SupplierQuestionnaire:
    q = (await db.execute(select(M.SupplierQuestionnaire).where(M.SupplierQuestionnaire.id == qid))).scalar_one_or_none()
    if q is None or q.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Questionnaire not found")
    return q


@router.get("/review/{qid}")
async def review_detail(qid: str, ctx: EsgCtx = Depends(vc()), db: AsyncSession = Depends(get_db)):
    q = await _q(db, ctx, qid)
    p = await S.partner_of(db, q)
    defn = await S.definition(db, ctx.partition, q.templateCode, q.templateVersion)
    rs = await S.responses(db, q.id)
    ev = {e.id: e for e in await S.evidence_of(db, q.id)}
    prev, prev_fy = await S.earlier(db, p, q)
    last = await S.responses(db, prev.id) if prev else {}
    found = (await S.findings(db, [q.id], open_only=False)).get(q.id, [])
    names = await user_names(db, {q.reviewedById, *(a.resolvedById for a in found), *(r.reviewedById for r in rs.values())})
    contact = (await db.execute(select(EsgSupplierContact).where(EsgSupplierContact.id == q.contactId))).scalar_one_or_none() if q.contactId else None
    by_q = defaultdict(list)
    for a in found:
        by_q[a.questionCode].append(S.finding_out(a, names))
    sections = []
    plain = S.plain(rs)
    for s in defn.get("sections", []):
        qs = []
        for x in s["questions"]:
            r = rs.get(x["code"])
            if r is None and not T.visible(x, plain):
                continue
            e = ev.get(r.evidenceId) if r and r.evidenceId else None
            lr = last.get(x["code"])
            qs.append({"code": x["code"], "text": x["text"], "kind": x["kind"], "unit": x.get("unit"), "required": x.get("required"),
                       "brsr": x.get("brsr"), "attribute": T.attribute_of(x), "derived": T.is_derived(x),
                       "answer": S.fmt_answer(x, r) if r else None,
                       "entered": f"{r.enteredValue} {r.enteredUnit}" if r and r.enteredUnit and r.enteredUnit != x.get("unit") else None,
                       "numericValue": r.numericValue if r else None, "answerText": r.answer if r else None,
                       "prefillSource": r.prefillSource if r else None,
                       "evidence": {"id": e.id, "name": e.originalName, "sizeBytes": e.sizeBytes, "mimeType": e.mimeType, "sha256": e.sha256}
                       if e else None,
                       "lastYear": S.fmt_answer(x, lr) if lr else None, "reviewStatus": r.reviewStatus if r else None,
                       "reviewComment": r.reviewComment if r else None, "contradictsAudit": bool(r and r.contradictsAudit),
                       "flags": by_q.get(x["code"], [])})
        sections.append({"code": s["code"], "title": s["title"], "questions": qs})
    return {"questionnaireId": q.id, "state": S.state_label(q), "round": q.submitCount, "templateVersion": q.templateVersion,
            "partner": {"id": p.id, "code": p.code, "name": p.name, "category": p.category, "fy": p.fyLabel, "sharePct": p.sharePct,
                        "spendInr": p.spendInr, "supplierScope3Tco2e": p.scope3EmissionsTco2e},
            "audit": p.auditFindingSummary, "lastYearFy": prev_fy,
            "attestation": {"name": q.attestName, "designation": q.attestDesignation, "at": _iso(q.attestedAt), "ip": q.attestIp,
                            "contact": contact.email if contact else None},
            "submittedAt": _iso(q.submittedAt), "reviewedBy": names.get(q.reviewedById), "reviewedAt": _iso(q.reviewedAt),
            "reviewNote": q.reviewNote, "sections": sections, "attributes": T.attribute_coverage(defn, plain),
            "flags": {"open": sum(1 for a in found if a.status == "OPEN"),
                      "blocking": sum(1 for a in found if a.status == "OPEN" and a.severity == C.BLOCK), "rulesVersion": C.RULES_VERSION},
            "reasonCodes": REASON_CODES, "minJustification": S.MIN_JUSTIFICATION}


class ReturnField(BaseModel):
    questionCode: str = Field(..., max_length=60)
    comment: str = Field(..., max_length=2000)


class ReturnIn(BaseModel):
    fields: list[ReturnField] = Field(..., max_length=100)
    message: str | None = Field(None, max_length=2000)


@router.post("/review/{qid}/return")
@committed
async def return_(qid: str, body: ReturnIn, ctx: EsgCtx = Depends(vc()), db: AsyncSession = Depends(get_db)):
    q = await _q(db, ctx, qid)
    return await S.return_fields(db, ctx, q, [f.model_dump() for f in body.fields], body.message, _now())


class AcceptIn(BaseModel):
    comment: str | None = Field(None, max_length=2000)
    reasonCode: str | None = Field(None, max_length=40)
    justification: str | None = Field(None, max_length=2000)


@router.post("/review/{qid}/accept")
@committed
async def accept(qid: str, body: AcceptIn, ctx: EsgCtx = Depends(vc()), db: AsyncSession = Depends(get_db)):
    q = await _q(db, ctx, qid)
    return await S.accept(db, ctx, q, body.comment, body.reasonCode, body.justification, _now())


@router.get("/people")
async def people(ctx: EsgCtx = Depends(vc()), db: AsyncSession = Depends(get_db)):
    """Who can be a category manager: people of the company who work on the value chain."""
    from ..notify import people_with
    return {"items": [{"id": u.id, "name": u.name, "email": u.email} for u in await people_with(db, ctx.partition, VC)]}

