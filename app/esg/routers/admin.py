"""Administration: branding, site register, flags, parameters, AI usage, jobs, notifications."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import get_db
from app.models.plant import Plant

from .. import jobs, params
from .. import models as M
from .. import models_platform as P
from ..access import EsgCtx, audit, require_esg
from ..catalog import RESULTS
from ..common import site_map, user_names
from ..flags import FLAGS, set_flag
from ..formatting import DISPLAY_DEFAULTS, display_rules
from ..notify import mail_ready
from ..xbrl import NCNAME, company_map

router = APIRouter(prefix="/api/esg", tags=["esg-admin"])
ADMIN = require_esg("ESG.ADMIN")


# ── company ─────────────────────────────────────────────────────────────────
class SettingsIn(BaseModel):
    companyName: str | None = Field(None, min_length=2, max_length=200)
    shortName: str | None = Field(None, min_length=1, max_length=40)
    cin: str | None = Field(None, pattern=r"^([LU]\d{5}[A-Z]{2}\d{4}[A-Z]{3}\d{6})?$")
    logoUrl: str | None = Field(None, max_length=500, pattern=r"^(https://.+|/.*)?$")
    display: dict[str, int] | None = None
    xbrlEntryPoint: str | None = Field(None, max_length=500)
    xbrlTaxonomyVersion: str | None = Field(None, max_length=60)
    aiEnabled: bool | None = None
    aiProvider: str | None = Field(None, pattern="^(mock|anthropic|azure_openai)$")
    defaultLocale: str | None = Field(None, pattern="^(en|hi|kn|ta)$")
    assessorDownloads: bool | None = None  # off: assessors open evidence in the browser only


def _settings(s: M.EsgTenantSetting) -> dict:
    return {"companyName": s.companyName, "shortName": s.shortName or s.companyName, "cin": s.cin, "logoUrl": s.logoUrl, "fyStartMonth": s.fyStartMonth,
            "display": display_rules(s.displayJson), "xbrlEntryPoint": s.xbrlEntryPoint, "xbrlTaxonomyVersion": s.xbrlTaxonomyVersion,
            "aiEnabled": s.aiEnabled, "aiProvider": s.aiProvider, "defaultLocale": s.defaultLocale,
            "assessorDownloads": bool(s.assessorDownloads), "xbrlMap": _xbrl_map_out(s)}


def _xbrl_map_out(s: M.EsgTenantSetting) -> dict | None:
    m = company_map(s.settingsJson)
    if m is None:
        return None
    return {"namespace": m["namespace"], "prefix": m["prefix"], "taxonomyVersion": m.get("taxonomyVersion"),
            "elements": len(m["elements"]), "loadedAt": m.get("loadedAt"), "loadedBy": m.get("loadedBy")}


@router.get("/settings")
async def get_settings(ctx: EsgCtx = Depends(require_esg("ESG.READ"))):
    return _settings(ctx.setting)


@router.patch("/settings")
async def patch_settings(body: SettingsIn, ctx: EsgCtx = Depends(ADMIN), db: AsyncSession = Depends(get_db)):
    s = await db.get(M.EsgTenantSetting, ctx.setting.id)
    changes = {k: (v or None) if isinstance(v, str) else v for k, v in body.model_dump(exclude_unset=True).items()}
    if "display" in changes:
        d = changes.pop("display") or {}
        if bad := [k for k, v in d.items() if k not in DISPLAY_DEFAULTS or not 0 <= v <= 6]:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"Decimals must be between 0 and 6 ({', '.join(bad)}).")
        changes["displayJson"] = d
    for k in ("companyName", "shortName", "aiEnabled", "aiProvider", "defaultLocale", "assessorDownloads"):
        if k in changes and changes[k] is None:
            changes.pop(k)
    before = {k: getattr(s, k) for k in changes}
    for k, v in changes.items():
        setattr(s, k, v)
    await audit(db, ctx.partition, ctx.user, "SETTINGS_UPDATE", "EsgTenantSetting", s.id, before=before, after=changes)
    await db.commit()
    return {"ok": True, **_settings(s)}


class XbrlMapIn(BaseModel):
    namespace: str = Field(min_length=8, max_length=300, pattern=r"^(https?://|urn:)\S+$")
    prefix: str = Field(min_length=1, max_length=40)
    taxonomyVersion: str | None = Field(None, max_length=60)
    elements: dict[str, str] = Field(min_length=1, max_length=2000)


@router.put("/settings/xbrl-map")
async def put_xbrl_map(body: XbrlMapIn, ctx: EsgCtx = Depends(ADMIN), db: AsyncSession = Depends(get_db)):
    """The element map of the SEBI BRSR taxonomy: which taxonomy element carries each figure. Replaces the one loaded before."""
    elements = {k.strip(): v.strip() for k, v in body.elements.items() if k.strip() and v.strip()}
    unknown = sorted(k for k in elements if k not in RESULTS)
    bad = sorted(v for v in set(elements.values()) | {body.prefix} if not NCNAME.match(v))
    if unknown or bad:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, {
            "message": " ".join(x for x in (
                f"{len(unknown)} figure code{'s are' if len(unknown) != 1 else ' is'} not in the portal (use the template's resultCode column)."
                if unknown else "",
                f"{len(bad)} name{'s are' if len(bad) != 1 else ' is'} not a valid XBRL element or prefix name." if bad else "") if x),
            "unknownCodes": unknown[:50], "badNames": bad[:50]})
    s = await db.get(M.EsgTenantSetting, ctx.setting.id)
    before = _xbrl_map_out(s)
    m = {"namespace": body.namespace.strip(), "prefix": body.prefix.strip(), "taxonomyVersion": (body.taxonomyVersion or "").strip() or None,
         "elements": elements, "loadedAt": datetime.now(timezone.utc).isoformat(), "loadedBy": ctx.user.name}
    s.settingsJson = {**(s.settingsJson or {}), "xbrlMap": m}
    await audit(db, ctx.partition, ctx.user, "XBRL_MAP_LOAD", "EsgTenantSetting", s.id, {"elements": len(elements)},
                before=before, after=_xbrl_map_out(s))
    await db.commit()
    return _xbrl_map_out(s)


@router.delete("/settings/xbrl-map")
async def delete_xbrl_map(ctx: EsgCtx = Depends(ADMIN), db: AsyncSession = Depends(get_db)):
    s = await db.get(M.EsgTenantSetting, ctx.setting.id)
    before = _xbrl_map_out(s)
    if before is None:
        return {"ok": True}
    s.settingsJson = {k: v for k, v in (s.settingsJson or {}).items() if k != "xbrlMap"}
    await audit(db, ctx.partition, ctx.user, "XBRL_MAP_CLEAR", "EsgTenantSetting", s.id, {}, before=before)
    await db.commit()
    return {"ok": True}


class SiteIn(BaseModel):
    name: str = Field(min_length=2, max_length=200)
    town: str = Field(min_length=1, max_length=120)
    state: str = Field(min_length=2, max_length=60)
    siteType: str = Field(pattern="^(MANUFACTURING|OFFICE|WAREHOUSE)$")
    headcount: int | None = Field(None, ge=0)


@router.put("/admin/sites/{plant_id}")
async def update_site(plant_id: str, body: SiteIn, ctx: EsgCtx = Depends(ADMIN), db: AsyncSession = Depends(get_db)):
    prof = (await db.execute(select(M.EsgSiteProfile).where(M.EsgSiteProfile.partition == ctx.partition, M.EsgSiteProfile.plantId == plant_id))).scalar_one_or_none()
    if prof is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Site not found")
    plant = await db.get(Plant, plant_id)
    before = {"name": plant.name, "town": prof.town, "state": prof.state, "siteType": prof.siteType, "headcount": prof.headcount}
    plant.name, plant.location, plant.state = body.name, body.town, body.state
    prof.town, prof.state, prof.siteType, prof.headcount = body.town, body.state, body.siteType, body.headcount
    await audit(db, ctx.partition, ctx.user, "SITE_UPDATE", "EsgSiteProfile", prof.id, {"code": plant.code}, before=before, after=body.model_dump())
    await db.commit()
    return (await site_map(db, ctx.partition))[plant_id]


# ── flags ───────────────────────────────────────────────────────────────────
@router.get("/admin/flags")
async def flags(ctx: EsgCtx = Depends(ADMIN)):
    return [{"code": c, "label": label, "enabled": ctx.flags[c]} for c, label in FLAGS.items()]


class FlagIn(BaseModel):
    enabled: bool


@router.put("/admin/flags/{code}")
async def put_flag(code: str, body: FlagIn, ctx: EsgCtx = Depends(ADMIN), db: AsyncSession = Depends(get_db)):
    if code not in FLAGS:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown feature")
    before = await set_flag(db, ctx.partition, code, body.enabled, ctx.user.id)
    await audit(db, ctx.partition, ctx.user, "FLAG_UPDATE", "EsgFeatureFlag", code, before={"enabled": bool(before)}, after={"enabled": body.enabled})
    await db.commit()
    out: dict = {"code": code, "enabled": body.enabled}
    if code == "ff_anomaly" and body.enabled and not before:
        # Values submitted while the checks were off were never scored; score them now, so the
        # review queue and the close show their blocks at once instead of after the nightly run.
        run = await jobs.emit("quality.rescore", {"partition": ctx.partition})
        out["rescore"] = run.resultJson if run is not None else {"queued": True}
    return out


# ── parameters ──────────────────────────────────────────────────────────────
def _param(code: str, p: P.EsgParameter | None) -> dict:
    s = params.SPECS[code]
    return {"code": code, "label": s.label, "unit": s.unit, "help": s.help, "default": s.default, "value": p.value if p else None,
            "version": p.version if p else 0, "source": p.source if p else None, "sourceYear": p.sourceYear if p else None,
            "status": p.status if p else "default", "note": p.note if p else None}


@router.get("/admin/parameters")
async def parameters(ctx: EsgCtx = Depends(require_esg("ESG.READ")), db: AsyncSession = Depends(get_db)):
    cur = await params.current(db, ctx.partition)
    return [_param(c, cur.get(c)) for c in params.SPECS]


class ParamIn(BaseModel):
    value: float | None = None
    source: str | None = Field(None, max_length=500)
    sourceYear: str | None = Field(None, max_length=20)
    note: str | None = Field(None, max_length=1000)


@router.put("/admin/parameters/{code}")
async def put_parameter(code: str, body: ParamIn, ctx: EsgCtx = Depends(ADMIN), db: AsyncSession = Depends(get_db)):
    if code not in params.SPECS:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown parameter")
    old = (await params.current(db, ctx.partition)).get(code)
    before = {"value": old.value, "source": old.source, "version": old.version} if old else None
    p = await params.set_value(db, ctx.partition, code, body.value, source=body.source, year=body.sourceYear, note=body.note, user_id=ctx.user.id)
    await audit(db, ctx.partition, ctx.user, "PARAMETER_UPDATE", "EsgParameter", p.id, {"code": code}, before=before,
                after={"value": p.value, "source": p.source, "version": p.version})
    await db.commit()
    return _param(code, p)


# ── AI calls, jobs, outbox ──────────────────────────────────────────────────
@router.get("/admin/ai-calls")
async def ai_calls(limit: int = 50, ctx: EsgCtx = Depends(ADMIN), db: AsyncSession = Depends(get_db)):
    C = P.EsgAiCall
    tot = (await db.execute(select(C.purpose, C.model, func.count(), func.sum(C.inputTokens), func.sum(C.outputTokens), func.sum(C.pages),
                                   func.avg(C.latencyMs), func.count().filter(C.status != "OK"))
                            .where(C.partition == ctx.partition).group_by(C.purpose, C.model).order_by(C.purpose))).all()
    rows = (await db.execute(select(C).where(C.partition == ctx.partition).order_by(C.createdAt.desc()).limit(min(max(limit, 1), 200)))).scalars().all()
    names = await user_names(db, {r.userId for r in rows})
    return {"totals": [{"purpose": a, "model": b, "calls": n, "inputTokens": i or 0, "outputTokens": o or 0, "pages": pg or 0,
                        "avgLatencyMs": round(float(lat or 0)), "failed": f} for a, b, n, i, o, pg, lat, f in tot],
            "calls": [{"id": r.id, "at": r.createdAt.isoformat(), "purpose": r.purpose, "provider": r.provider, "model": r.model,
                       "promptVersion": r.promptVersion, "inputHash": r.inputHash, "latencyMs": r.latencyMs, "inputTokens": r.inputTokens,
                       "outputTokens": r.outputTokens, "pages": r.pages, "status": r.status, "error": r.error, "user": names.get(r.userId)} for r in rows]}


@router.get("/admin/jobs")
async def job_runs(limit: int = 50, ctx: EsgCtx = Depends(ADMIN), db: AsyncSession = Depends(get_db)):
    J = P.EsgJobRun
    rows = (await db.execute(select(J).where((J.partition == ctx.partition) | J.partition.is_(None)).order_by(J.startedAt.desc())
                             .limit(min(max(limit, 1), 200)))).scalars().all()
    return {"runner": "inngest" if jobs.inngest_on() else "in-process",
            "schedules": [{"job": j.name, "cron": j.cron} for j in jobs.JOBS.values() if j.cron],
            # A run that covers every company may name others, so its result is not shown.
            "runs": [{"id": r.id, "job": r.job, "status": r.status, "attempt": r.attempt, "startedAt": r.startedAt.isoformat(),
                      "finishedAt": r.finishedAt.isoformat() if r.finishedAt else None,
                      "result": r.resultJson if r.partition else None, "error": r.error if r.partition else None} for r in rows]}


@router.get("/admin/outbox")
async def outbox(limit: int = 50, ctx: EsgCtx = Depends(ADMIN), db: AsyncSession = Depends(get_db)):
    O = P.EsgOutboxEmail
    rows = (await db.execute(select(O).where(O.partition == ctx.partition).order_by(O.createdAt.desc()).limit(min(max(limit, 1), 200)))).scalars().all()
    return {"sending": mail_ready(), "messages": [{"id": r.id, "to": r.toAddress, "template": r.template, "locale": r.locale, "subject": r.subject,
                                                   "status": r.status, "createdAt": r.createdAt.isoformat(), "sensitive": r.sensitive} for r in rows]}


def _shows_links() -> bool:
    """A held sign-in link would let whoever reads it sign in as the supplier, so its text
    is shown only on a local demo, where nothing is ever sent."""
    from app.core.config import get_settings
    return get_settings().is_local and not mail_ready()


@router.get("/admin/outbox/{mid}")
async def outbox_message(mid: str, ctx: EsgCtx = Depends(ADMIN), db: AsyncSession = Depends(get_db)):
    r = (await db.execute(select(P.EsgOutboxEmail).where(P.EsgOutboxEmail.id == mid))).scalar_one_or_none()
    if r is None or r.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Message not found")
    hidden = r.sensitive and not _shows_links()
    return {"id": r.id, "to": r.toAddress, "template": r.template, "locale": r.locale, "subject": r.subject, "status": r.status,
            "createdAt": r.createdAt.isoformat(), "sentAt": r.sentAt.isoformat() if r.sentAt else None, "headers": r.headersJson or {},
            "body": "(This message carries a sign-in link, so its text is not shown.)" if hidden else r.body, "hidden": hidden,
            "ref": {"kind": r.refKind, "id": r.refId}}


@router.get("/admin/sms")
async def sms_outbox(limit: int = 50, ctx: EsgCtx = Depends(ADMIN), db: AsyncSession = Depends(get_db)):
    from ..models_supplier import EsgOutboxSms as X
    rows = (await db.execute(select(X).where(X.partition == ctx.partition).order_by(X.createdAt.desc()).limit(min(max(limit, 1), 200)))).scalars().all()
    show = _shows_links()
    return {"messages": [{"id": r.id, "to": f"{'•' * max(len(r.toNumber) - 4, 0)}{r.toNumber[-4:]}", "template": r.template,
                          "status": r.status, "createdAt": r.createdAt.isoformat(), "body": r.body if show else None} for r in rows]}


# ── notifications ───────────────────────────────────────────────────────────
@router.get("/notifications")
async def notifications(ctx: EsgCtx = Depends(require_esg(None)), db: AsyncSession = Depends(get_db)):
    N = P.EsgNotification
    mine = (N.partition == ctx.partition, N.userId == ctx.user.id)
    rows = (await db.execute(select(N).where(*mine).order_by(N.createdAt.desc()).limit(30))).scalars().all()
    unread = (await db.execute(select(func.count()).select_from(N).where(*mine, N.readAt.is_(None)))).scalar_one()
    return {"unread": unread, "items": [{"id": r.id, "kind": r.kind, "title": r.title, "body": r.body, "href": r.href,
                                         "read": r.readAt is not None, "at": r.createdAt.isoformat()} for r in rows]}


@router.post("/notifications/read")
async def read_notifications(ctx: EsgCtx = Depends(require_esg(None)), db: AsyncSession = Depends(get_db)):
    N = P.EsgNotification
    for r in (await db.execute(select(N).where(N.partition == ctx.partition, N.userId == ctx.user.id, N.readAt.is_(None)))).scalars():
        r.readAt = datetime.now(timezone.utc)
    await db.commit()
    return {"ok": True}
