"""Connectors (WS2B): mapping templates, connectors, runs, rejected rows and the meter webhook.

Everything is behind ``ff_connectors``. Setting connectors and templates up
needs ESG.ADMIN; running them and reading their runs needs ESG.IMPORT (the
sustainability lead and the HR, finance and procurement owners).
"""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import re
import secrets as pysecrets
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, BackgroundTasks, Depends, File, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import get_db

from .. import jobs
from ..access import EsgCtx, audit, require_esg
from ..catalog import METRIC_BY_CODE, METRICS
from ..common import read_bytes, site_map, user_names
from ..connectors import mapping as MP
from ..connectors import service as S
from ..connectors.library import LIBRARY, sample_rows, to_csv
from ..connectors.transports import ref_name, secret, secret_status
from ..flags import load_flags, need_flag
from ..formatting import IST
from ..models_connectors import (CONN_ACTIVE, CONN_DRAFT, CONN_PAUSED, FAMILIES, KINDS, ROW_REJECTED, TPL_DRAFT, TPL_PUBLISHED, TPL_RETIRED,
                                 EsgConnector, EsgConnectorRow, EsgConnectorRun, EsgMappingTemplate, EsgMappingTemplateVersion)
from ..tenancy import bind_tenant
from ..units import allowed_units

router = APIRouter(prefix="/api/esg/connectors", tags=["esg-connectors"])
OPERATE, MANAGE = "ESG.IMPORT", "ESG.ADMIN"
KIND_LABEL = {"sftp_csv": "SFTP folder (CSV or Excel files)", "https_pull": "HTTPS pull", "webhook_push": "Webhook push (meters, BMS)",
              "excel_template": "Excel template, uploaded", "odata": "OData service"}
CONFIG_KEYS = {"sftp_csv": ("host", "port", "path", "pattern"), "https_pull": ("url", "format", "rowsPath"),
               "odata": ("url", "entity", "filter", "select"), "excel_template": (), "webhook_push": ()}
MAX_UPLOAD = 25 * 1024 * 1024


def _dep(perm: str):
    dep = require_esg(perm)

    async def inner(ctx: EsgCtx = Depends(dep)) -> EsgCtx:
        need_flag(ctx, "ff_connectors")
        return ctx
    return inner


def _iso(d: datetime | None) -> str | None:
    return d.isoformat() if d else None


# ── schedules in words ──────────────────────────────────────────────────────
_CRON_FIELD = re.compile(r"^(\*|\d+(-\d+)?)(/\d+)?(,(\*|\d+(-\d+)?)(/\d+)?)*$")
_DAYS = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]


def check_cron(expr: str) -> str:
    parts = (expr or "").split()
    if len(parts) != 5 or not all(_CRON_FIELD.match(p) for p in parts):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "A schedule is five fields: minute hour day month weekday, e.g. 0 6 * * *.")
    limits = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 6))
    for p, (lo, hi) in zip(parts, limits):
        for n in re.findall(r"\d+", re.sub(r"/\d+", "", p)):
            if not lo <= int(n) <= hi:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"{n} is out of range in '{p}' ({lo}–{hi}).")
    try:
        jobs.cron_matches(" ".join(parts), datetime.now(timezone.utc))
    except ValueError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "That schedule cannot be read.") from e
    return " ".join(parts)


def cron_words(expr: str | None) -> str | None:
    if not expr:
        return None
    mi, h, dom, mon, dow = expr.split()
    at = f"{int(h):02d}:{int(mi):02d}" if mi.isdigit() and h.isdigit() else None
    if mi.startswith("*/") and h == dom == mon == dow == "*":
        return f"Every {mi[2:]} minutes"
    if mi.isdigit() and h.startswith("*/") and dom == mon == dow == "*":
        return f"Every {h[2:]} hours, at minute {int(mi)}"
    if at and dom == mon == "*" and dow == "*":
        return f"Daily at {at} IST"
    if at and dom == mon == "*" and dow.isdigit():
        return f"Every {_DAYS[int(dow)]} at {at} IST"
    if at and dom.isdigit() and mon == dow == "*":
        return f"Monthly on day {int(dom)} at {at} IST"
    return f"Schedule {expr} (IST)"


def next_run(expr: str | None, now: datetime) -> datetime | None:
    if not expr:
        return None
    t = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
    for _ in range(8 * 24 * 60):
        if jobs.cron_matches(expr, t):
            return t
        t += timedelta(minutes=1)
    return None


# ── output ──────────────────────────────────────────────────────────────────
def _hook_path(c: EsgConnector) -> str | None:
    return f"/api/esg/connectors/hooks/{c.hookId}" if c.kind == "webhook_push" and c.hookId else None


async def _conn_out(db: AsyncSession, ctx: EsgCtx, c: EsgConnector, *, names: dict | None = None, detail: bool = False) -> dict:
    tpl = await db.get(EsgMappingTemplate, c.templateId)
    ver = await S.published(db, c.templateId)
    last = await db.get(EsgConnectorRun, c.lastRunId) if c.lastRunId else None
    names = names if names is not None else await user_names(db, {c.ownerId, c.createdById})
    out = {"id": c.id, "name": c.name, "kind": c.kind, "kindLabel": KIND_LABEL.get(c.kind, c.kind), "status": c.status,
           "template": {"id": tpl.id, "name": tpl.name, "family": tpl.family, "publishedVersion": ver.version if ver else None} if tpl else None,
           "schedule": c.schedule, "scheduleText": cron_words(c.schedule) if c.kind in S.PULL_KINDS else None,
           "nextRunAt": _iso(next_run(c.schedule, datetime.now(timezone.utc))) if c.status == CONN_ACTIVE and c.kind in S.PULL_KINDS else None,
           "owner": {"id": c.ownerId, "name": names.get(c.ownerId)} if c.ownerId else None, "failures": c.failures,
           "lastRun": S.run_out(last) if last else None, "lastRunAt": _iso(c.lastRunAt), "lastRunStatus": c.lastRunStatus,
           "hookPath": _hook_path(c), "canManage": MANAGE in ctx.perms, "createdAt": _iso(c.createdAt)}
    if detail:
        out |= {"config": c.configJson or {}, "credentialsRef": c.credentialsRef,
                "credentialEnv": f"ESG_CONN_{ref_name(c.credentialsRef)}_*" if c.credentialsRef else None,
                "heldRows": await S.held_rows(db, c.id)}
        if MANAGE in ctx.perms:
            out["credentialsSet"] = secret_status(c.credentialsRef)
    return out


def _version_out(v: EsgMappingTemplateVersion, names: dict, *, spec: bool = False) -> dict:
    out = {"id": v.id, "version": v.version, "status": v.status, "note": v.note, "createdBy": names.get(v.createdById),
           "createdAt": _iso(v.createdAt), "publishedBy": names.get(v.publishedById), "publishedAt": _iso(v.publishedAt),
           "preview": v.previewJson, "problems": MP.check(v.specJson)}
    if spec:
        out["spec"] = MP.normalise(v.specJson)
    return out


async def _tpl_out(db: AsyncSession, t: EsgMappingTemplate, *, spec: bool = False) -> dict:
    vers = (await db.execute(select(EsgMappingTemplateVersion).where(EsgMappingTemplateVersion.templateId == t.id)
                             .order_by(EsgMappingTemplateVersion.version.desc()))).scalars().all()
    used = [c for (c,) in (await db.execute(select(EsgConnector.name).where(EsgConnector.templateId == t.id).order_by(EsgConnector.name))).all()]
    names = await user_names(db, {v.createdById for v in vers} | {v.publishedById for v in vers})
    pub = next((v for v in vers if v.status == TPL_PUBLISHED), None)
    return {"id": t.id, "name": t.name, "family": t.family, "libraryKey": t.libraryKey, "description": t.description,
            "publishedVersion": pub.version if pub else None, "usedBy": used,
            "versions": [_version_out(v, names, spec=spec) for v in vers]}


# ── meta ────────────────────────────────────────────────────────────────────
@router.get("/meta")
async def meta(ctx: EsgCtx = Depends(_dep(OPERATE)), db: AsyncSession = Depends(get_db)):
    sites = await site_map(db, ctx.partition)
    return {
        "kinds": [{"code": k, "label": KIND_LABEL[k], "config": list(CONFIG_KEYS[k]), "pull": k in S.PULL_KINDS} for k in KINDS],
        "families": list(FAMILIES), "aggregates": list(MP.AGGREGATES), "dateFormats": list(MP.DATE_FORMATS), "siteBy": list(MP.SITE_BY),
        "metricBy": list(MP.METRIC_BY), "signs": list(MP.SIGNS), "filterOps": list(MP.FILTER_OPS), "meterMetrics": MP.METER_METRIC,
        "metrics": [{"code": m["code"], "name": m["name"], "unit": m["unit"], "frequency": m["frequency"], "siteScope": m["siteScope"],
                     "units": allowed_units(m["unit"])} for m in METRICS],
        "sites": [{"id": s["id"], "code": s["code"], "name": s["name"]} for s in sorted(sites.values(), key=lambda s: s["code"])],
        "canManage": MANAGE in ctx.perms,
    }


# ── templates ───────────────────────────────────────────────────────────────
async def _tpl(db: AsyncSession, ctx: EsgCtx, tid: str) -> EsgMappingTemplate:
    t = await db.get(EsgMappingTemplate, tid)
    if t is None or t.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Template not found")
    return t


async def _version(db: AsyncSession, t: EsgMappingTemplate, vid: str) -> EsgMappingTemplateVersion:
    v = await db.get(EsgMappingTemplateVersion, vid)
    if v is None or v.templateId != t.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Version not found")
    return v


@router.get("/templates")
async def templates(ctx: EsgCtx = Depends(_dep(OPERATE)), db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(EsgMappingTemplate).where(EsgMappingTemplate.partition == ctx.partition)
                             .order_by(EsgMappingTemplate.family, EsgMappingTemplate.name))).scalars().all()
    return {"items": [await _tpl_out(db, t) for t in rows]}


@router.get("/library")
async def library(ctx: EsgCtx = Depends(_dep(MANAGE))):
    return {"items": [{"key": k, "name": v["name"], "family": v["family"], "kind": v["kind"], "description": v["description"],
                       "columns": v["columns"]} for k, v in LIBRARY.items()]}


class TemplateIn(BaseModel):
    name: str = Field(min_length=3, max_length=120)
    libraryKey: str | None = None
    family: str = "CUSTOM"
    description: str | None = Field(None, max_length=1000)
    spec: dict | None = None


@router.post("/templates")
async def create_template(body: TemplateIn, ctx: EsgCtx = Depends(_dep(MANAGE)), db: AsyncSession = Depends(get_db)):
    lib = LIBRARY.get(body.libraryKey) if body.libraryKey else None
    if body.libraryKey and lib is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Unknown pre-built template")
    family = lib["family"] if lib else body.family
    if family not in FAMILIES:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Family must be one of {', '.join(FAMILIES)}")
    name = body.name.strip()
    if (await db.execute(select(EsgMappingTemplate.id).where(EsgMappingTemplate.partition == ctx.partition, EsgMappingTemplate.name == name))).first():
        raise HTTPException(status.HTTP_409_CONFLICT, "A template with that name already exists")
    t = EsgMappingTemplate(partition=ctx.partition, name=name, family=family, libraryKey=body.libraryKey,
                           description=body.description or (lib["description"] if lib else None), createdById=ctx.user.id)
    db.add(t)
    await db.flush()
    v = EsgMappingTemplateVersion(partition=ctx.partition, templateId=t.id, version=1, status=TPL_DRAFT,
                                  specJson=MP.normalise(body.spec or (lib["spec"] if lib else {})), note="First version",
                                  createdById=ctx.user.id, createdAt=datetime.now(timezone.utc))
    db.add(v)
    await db.flush()
    await audit(db, ctx.partition, ctx.user, "TEMPLATE_CREATE", "EsgMappingTemplate", t.id, {"name": name, "library": body.libraryKey})
    out = await _tpl_out(db, t, spec=True)
    await db.commit()
    return out


@router.get("/templates/{tid}")
async def template(tid: str, ctx: EsgCtx = Depends(_dep(OPERATE)), db: AsyncSession = Depends(get_db)):
    return await _tpl_out(db, await _tpl(db, ctx, tid), spec=True)


class VersionIn(BaseModel):
    spec: dict
    note: str | None = Field(None, max_length=500)


@router.post("/templates/{tid}/versions")
async def save_version(tid: str, body: VersionIn, ctx: EsgCtx = Depends(_dep(MANAGE)), db: AsyncSession = Depends(get_db)):
    """Save the mapping as the template's draft. Published versions never change: an edit to one starts the next version."""
    t = await _tpl(db, ctx, tid)
    latest = (await db.execute(select(EsgMappingTemplateVersion).where(EsgMappingTemplateVersion.templateId == t.id)
                               .order_by(EsgMappingTemplateVersion.version.desc()).limit(1))).scalar_one_or_none()
    spec = MP.normalise(body.spec)
    if latest is not None and latest.status == TPL_DRAFT:
        before = latest.specJson
        latest.specJson, latest.note, latest.previewJson = spec, body.note or latest.note, None
        v = latest
    else:
        before = latest.specJson if latest else None
        v = EsgMappingTemplateVersion(partition=ctx.partition, templateId=t.id, version=(latest.version + 1) if latest else 1, status=TPL_DRAFT,
                                      specJson=spec, note=body.note, createdById=ctx.user.id, createdAt=datetime.now(timezone.utc))
        db.add(v)
    await db.flush()
    await audit(db, ctx.partition, ctx.user, "TEMPLATE_VERSION_SAVE", "EsgMappingTemplateVersion", v.id,
                {"template": t.name, "version": v.version}, before=before, after=spec)
    names = await user_names(db, {v.createdById})
    out = _version_out(v, names, spec=True)
    await db.commit()
    return out


async def _read_upload(file: UploadFile) -> tuple[str, bytes, list[str], list[dict]]:
    content = await file.read()
    if len(content) > MAX_UPLOAD:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "The file is larger than 25 MB")
    name = file.filename or "upload.csv"
    try:
        if name.lower().endswith(".json"):
            rows = S.json_rows(json.loads(content))
            return name, content, list(dict.fromkeys(k for r in rows for k in r)), rows
        cols, rows = S.read_table(content, name)
        return name, content, cols, rows
    except (jobs.Permanent, json.JSONDecodeError, UnicodeDecodeError) as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(e) or "The file could not be read") from e


@router.post("/templates/{tid}/versions/{vid}/preview")
async def preview(tid: str, vid: str, file: UploadFile = File(...), ctx: EsgCtx = Depends(_dep(MANAGE)), db: AsyncSession = Depends(get_db)):
    """The first 50 rows of a sample file as this version reads them, with every error. A draft remembers it: it can be
    published only after a preview of its current mapping."""
    t = await _tpl(db, ctx, tid)
    v = await _version(db, t, vid)
    name, content, cols, rows = await _read_upload(file)
    lk = await S.lookups(db, ctx.partition, S.today_ist(datetime.now(timezone.utc)))
    res = MP.preview(cols, rows, v.specJson, lk, limit=50)
    res["columns"] = cols
    res["fileName"] = name
    if v.status == TPL_DRAFT:
        v.previewJson = S.preview_record(name, content, v.specJson, res, datetime.now(timezone.utc))
        await db.commit()
    return res


@router.post("/templates/{tid}/versions/{vid}/publish")
async def publish(tid: str, vid: str, ctx: EsgCtx = Depends(_dep(MANAGE)), db: AsyncSession = Depends(get_db)):
    t = await _tpl(db, ctx, tid)
    v = await _version(db, t, vid)
    if v.status != TPL_DRAFT:
        raise HTTPException(status.HTTP_409_CONFLICT, "Only a draft can be published")
    problems = MP.check(v.specJson)
    if problems:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, {"code": "SPEC", "message": " ".join(problems), "problems": problems})
    p = v.previewJson or {}
    if p.get("specHash") != MP.spec_hash(v.specJson) or not p.get("ok"):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, {"code": "PREVIEW_FIRST",
                                                                   "message": "Preview a sample file with this mapping before publishing it."})
    if not (p.get("summary") or {}).get("accepted"):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, {"code": "NOTHING_ACCEPTED",
                                                                   "message": "The preview accepted no rows. Fix the mapping until sample rows are accepted."})
    for old in (await db.execute(select(EsgMappingTemplateVersion).where(EsgMappingTemplateVersion.templateId == t.id,
                                                                         EsgMappingTemplateVersion.status == TPL_PUBLISHED))).scalars():
        old.status = TPL_RETIRED
    v.status, v.publishedById, v.publishedAt = TPL_PUBLISHED, ctx.user.id, datetime.now(timezone.utc)
    await db.flush()
    await audit(db, ctx.partition, ctx.user, "TEMPLATE_PUBLISH", "EsgMappingTemplateVersion", v.id,
                {"template": t.name, "version": v.version, "preview": p.get("summary")})
    out = await _tpl_out(db, t, spec=True)
    await db.commit()
    return out


@router.get("/templates/{tid}/sample.csv")
async def template_sample(tid: str, ctx: EsgCtx = Depends(_dep(OPERATE)), db: AsyncSession = Depends(get_db)):
    t = await _tpl(db, ctx, tid)
    sites = await site_map(db, ctx.partition)
    codes = [s["code"] for s in sorted(sites.values(), key=lambda s: s["code"]) if s.get("siteType") != "OFFICE"]
    today = S.today_ist(datetime.now(timezone.utc))
    last_month = (today.replace(day=1) - timedelta(days=1)).replace(day=1)
    rows = sample_rows(t.libraryKey, codes, last_month) if t.libraryKey else []
    if not rows:
        v = await S.published(db, t.id) or (await db.execute(select(EsgMappingTemplateVersion).where(
            EsgMappingTemplateVersion.templateId == t.id).order_by(EsgMappingTemplateVersion.version.desc()).limit(1))).scalar_one()
        c = MP.normalise(v.specJson)["columns"]
        header = [x for x in (c["site"], c["date"], *c["metric"], c["value"], c["unit"]) if x]
        body = (",".join(header) + "\n").encode()
    else:
        body = to_csv(rows)
    slug = re.sub(r"[^a-z0-9]+", "-", t.name.lower()).strip("-")
    return Response(body, media_type="text/csv", headers={"Content-Disposition": f'attachment; filename="{slug}-sample.csv"'})


# ── connectors ──────────────────────────────────────────────────────────────
async def _conn(db: AsyncSession, ctx: EsgCtx, cid: str) -> EsgConnector:
    c = await db.get(EsgConnector, cid)
    if c is None or c.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Connector not found")
    return c


def _check_config(kind: str, config: dict | None) -> dict:
    cfg = {k: v for k, v in (config or {}).items() if v not in (None, "")}
    extra = set(cfg) - set(CONFIG_KEYS[kind])
    if extra:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                            f"Not a setting of this connector: {', '.join(sorted(extra))}. Credentials go in the secret store, never here.")
    if "url" in cfg and not str(cfg["url"]).startswith("https://"):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Connectors fetch over HTTPS only")
    if "port" in cfg:
        try:
            cfg["port"] = int(cfg["port"])
        except (TypeError, ValueError) as e:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The port must be a number") from e
    if "format" in cfg and cfg["format"] not in ("csv", "json"):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Format must be csv or json")
    return cfg


def _check_ref(ref: str | None) -> str | None:
    if ref in (None, ""):
        return None
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{1,40}", ref):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The credentials reference is a name such as ERP_SFTP, not the secret itself.")
    return ref.upper()


class ConnectorIn(BaseModel):
    name: str = Field(min_length=3, max_length=120)
    kind: str
    templateId: str
    config: dict | None = None
    credentialsRef: str | None = None
    schedule: str | None = None
    ownerId: str | None = None


@router.get("")
async def connectors(ctx: EsgCtx = Depends(_dep(OPERATE)), db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(EsgConnector).where(EsgConnector.partition == ctx.partition).order_by(EsgConnector.name))).scalars().all()
    names = await user_names(db, {c.ownerId for c in rows} | {c.createdById for c in rows})
    return {"items": [await _conn_out(db, ctx, c, names=names) for c in rows], "canManage": MANAGE in ctx.perms}


async def _owner(db: AsyncSession, ctx: EsgCtx, owner_id: str | None) -> str | None:
    if not owner_id:
        return None
    from ..tenancy import tenant_user_ids

    if owner_id not in await tenant_user_ids(db, ctx.partition):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The owner must be someone in your company")
    return owner_id


@router.post("")
async def create_connector(body: ConnectorIn, ctx: EsgCtx = Depends(_dep(MANAGE)), db: AsyncSession = Depends(get_db)):
    if body.kind not in KINDS:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Kind must be one of {', '.join(KINDS)}")
    await _tpl(db, ctx, body.templateId)
    name = body.name.strip()
    if (await db.execute(select(EsgConnector.id).where(EsgConnector.partition == ctx.partition, EsgConnector.name == name))).first():
        raise HTTPException(status.HTTP_409_CONFLICT, "A connector with that name already exists")
    c = EsgConnector(partition=ctx.partition, name=name, kind=body.kind, status=CONN_DRAFT, templateId=body.templateId,
                     configJson=_check_config(body.kind, body.config), credentialsRef=_check_ref(body.credentialsRef),
                     schedule=check_cron(body.schedule) if body.schedule and body.kind in S.PULL_KINDS else None,
                     hookId=pysecrets.token_urlsafe(18) if body.kind == "webhook_push" else None,
                     ownerId=await _owner(db, ctx, body.ownerId) or ctx.user.id, createdById=ctx.user.id)
    db.add(c)
    await db.flush()
    await audit(db, ctx.partition, ctx.user, "CONNECTOR_CREATE", "EsgConnector", c.id,
                {"name": c.name, "kind": c.kind, "templateId": c.templateId, "schedule": c.schedule, "credentialsRef": c.credentialsRef})
    out = await _conn_out(db, ctx, c, detail=True)
    await db.commit()
    return out


@router.get("/{cid}")
async def connector(cid: str, ctx: EsgCtx = Depends(_dep(OPERATE)), db: AsyncSession = Depends(get_db)):
    c = await _conn(db, ctx, cid)
    runs = (await db.execute(select(EsgConnectorRun).where(EsgConnectorRun.connectorId == c.id)
                             .order_by(EsgConnectorRun.startedAt.desc()).limit(30))).scalars().all()
    names = await user_names(db, {r.triggeredById for r in runs} | {c.ownerId, c.createdById})
    out = await _conn_out(db, ctx, c, names=names, detail=True)
    out["runs"] = [S.run_out(r, names) for r in runs]
    return out


class ConnectorPatch(BaseModel):
    name: str | None = Field(None, min_length=3, max_length=120)
    templateId: str | None = None
    config: dict | None = None
    credentialsRef: str | None = None
    schedule: str | None = None
    ownerId: str | None = None


@router.patch("/{cid}")
async def update_connector(cid: str, body: ConnectorPatch, ctx: EsgCtx = Depends(_dep(MANAGE)), db: AsyncSession = Depends(get_db)):
    c = await _conn(db, ctx, cid)
    fields = body.model_dump(exclude_unset=True)
    before = {k: getattr(c, {"config": "configJson"}.get(k, k)) for k in fields}
    if "name" in fields and fields["name"]:
        c.name = fields["name"].strip()
    if "templateId" in fields and fields["templateId"]:
        await _tpl(db, ctx, fields["templateId"])
        c.templateId = fields["templateId"]
    if "config" in fields:
        c.configJson = _check_config(c.kind, fields["config"])
    if "credentialsRef" in fields:
        c.credentialsRef = _check_ref(fields["credentialsRef"])
    if "schedule" in fields:
        c.schedule = check_cron(fields["schedule"]) if fields["schedule"] and c.kind in S.PULL_KINDS else None
    if "ownerId" in fields:
        c.ownerId = await _owner(db, ctx, fields["ownerId"])
    after = {k: getattr(c, {"config": "configJson"}.get(k, k)) for k in fields}
    await audit(db, ctx.partition, ctx.user, "CONNECTOR_UPDATE", "EsgConnector", c.id, {"name": c.name}, before=before, after=after)
    out = await _conn_out(db, ctx, c, detail=True)
    await db.commit()
    return out


class StatusIn(BaseModel):
    status: str


@router.post("/{cid}/status")
async def set_status(cid: str, body: StatusIn, ctx: EsgCtx = Depends(_dep(MANAGE)), db: AsyncSession = Depends(get_db)):
    c = await _conn(db, ctx, cid)
    if body.status not in (CONN_ACTIVE, CONN_PAUSED):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Status must be ACTIVE or PAUSED")
    if body.status == CONN_ACTIVE:
        if await S.published(db, c.templateId) is None:
            raise HTTPException(status.HTTP_409_CONFLICT, "Publish a version of the mapping template before switching the connector on.")
        if c.kind in S.PULL_KINDS and not c.schedule:
            raise HTTPException(status.HTTP_409_CONFLICT, "Set a schedule before switching the connector on.")
        if c.kind in ("sftp_csv", "https_pull", "odata", "webhook_push") and not c.credentialsRef:
            raise HTTPException(status.HTTP_409_CONFLICT, "Name the credentials (the secret store entry) before switching the connector on.")
    before = c.status
    c.status = body.status
    await audit(db, ctx.partition, ctx.user, "CONNECTOR_STATUS", "EsgConnector", c.id, {"name": c.name},
                before={"status": before}, after={"status": c.status})
    out = await _conn_out(db, ctx, c, detail=True)
    await db.commit()
    return out


async def _start(background: BackgroundTasks, db: AsyncSession, ctx: EsgCtx, c: EsgConnector, trigger: str, **kw) -> dict:
    try:
        run = await S.start_run(db, c, trigger, now=datetime.now(timezone.utc), user=ctx.user, **kw)
    except S.ConnectorError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from e
    await audit(db, ctx.partition, ctx.user, "CONNECTOR_RUN_REQUESTED", "EsgConnectorRun", run.id,
                {"connector": c.name, "trigger": trigger, "source": kw.get("source_name")})
    out = S.run_out(run, {ctx.user.id: ctx.user.name})  # before the commit: nothing of this request may still be open when the run starts
    await db.commit()
    background.add_task(S.execute, S.payload_of(run))
    return out


@router.post("/{cid}/run")
async def run_now(cid: str, background: BackgroundTasks, ctx: EsgCtx = Depends(_dep(OPERATE)), db: AsyncSession = Depends(get_db)):
    c = await _conn(db, ctx, cid)
    if c.kind not in S.PULL_KINDS:
        raise HTTPException(status.HTTP_409_CONFLICT, "This connector does not fetch: upload a file to it instead.")
    if c.status == CONN_PAUSED:
        raise HTTPException(status.HTTP_409_CONFLICT, "The connector is paused.")
    return await _start(background, db, ctx, c, "MANUAL")


@router.post("/{cid}/upload")
async def upload(cid: str, background: BackgroundTasks, file: UploadFile = File(...), ctx: EsgCtx = Depends(_dep(OPERATE)),
                 db: AsyncSession = Depends(get_db)):
    """Run the connector on a file: an Excel template filled in, or a back-dated export from an ERP or HRMS."""
    c = await _conn(db, ctx, cid)
    if c.status == CONN_PAUSED:
        raise HTTPException(status.HTTP_409_CONFLICT, "The connector is paused.")
    name, content, _cols, _rows = await _read_upload(file)
    return await _start(background, db, ctx, c, "UPLOAD", content=content, source_name=name,
                        kind="json" if name.lower().endswith(".json") else "table")


@router.post("/{cid}/settle")
async def settle_now(cid: str, ctx: EsgCtx = Depends(_dep(OPERATE)), db: AsyncSession = Depends(get_db)):
    """File held rows whose period has ended now, without waiting for the night's run."""
    c = await _conn(db, ctx, cid)
    res = await S.settle_one(db, c, datetime.now(timezone.utc))
    run = await db.get(EsgConnectorRun, res["runId"]) if res else None
    out = {"run": S.run_out(run) if run else None, "message": None if run else "Nothing is waiting to be filed."}
    await db.commit()
    return out


def _visible(ctx: EsgCtx, r: EsgConnectorRow) -> bool:
    return ctx.all_sites or (r.plantId is not None and ctx.can_see_site(r.plantId))


async def _run(db: AsyncSession, c: EsgConnector, rid: str) -> EsgConnectorRun:
    r = await db.get(EsgConnectorRun, rid)
    if r is None or r.connectorId != c.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Run not found")
    return r


@router.get("/{cid}/runs/{rid}")
async def run_detail(cid: str, rid: str, status_: str | None = Query(None, alias="status"), limit: int = Query(200, ge=1, le=1000),
                     ctx: EsgCtx = Depends(_dep(OPERATE)), db: AsyncSession = Depends(get_db)):
    c = await _conn(db, ctx, cid)
    run = await _run(db, c, rid)
    q = select(EsgConnectorRow).where(EsgConnectorRow.runId == run.id)
    if status_:
        q = q.where(EsgConnectorRow.status == status_)
    rows = [r for r in (await db.execute(q.order_by(EsgConnectorRow.rowNo).limit(5000))).scalars() if _visible(ctx, r)]
    sites = await site_map(db, ctx.partition)
    out = S.run_out(run, await user_names(db, {run.triggeredById}))
    if not ctx.all_sites:
        out["filed"] = [f for f in out["filed"] if any(s["code"] == f["siteCode"] and ctx.can_see_site(s["id"]) for s in sites.values())]
    out["rows"] = [{"rowNo": r.rowNo, "status": r.status, "raw": r.rawJson, "errors": r.errorsJson or [],
                    "siteCode": sites.get(r.plantId, {}).get("code"), "metricCode": r.metricCode,
                    "metricName": METRIC_BY_CODE.get(r.metricCode, {}).get("name"),
                    "period": MP.period_label(r.metricCode, r.periodMonth) if r.metricCode in METRIC_BY_CODE and r.periodMonth else None,
                    "value": r.value, "unit": r.unit, "sourceValue": r.sourceValue, "sourceUnit": r.sourceUnit, "filed": r.filed,
                    "recordId": r.recordId} for r in rows[:limit]]
    out["rowsShown"], out["rowsVisible"] = min(len(rows), limit), len(rows)
    out["canDownloadSource"] = MANAGE in ctx.perms and bool(run.rawStorageKey)
    return out


@router.get("/{cid}/runs/{rid}/rejected.csv")
async def rejected(cid: str, rid: str, ctx: EsgCtx = Depends(_dep(OPERATE)), db: AsyncSession = Depends(get_db)):
    c = await _conn(db, ctx, cid)
    run = await _run(db, c, rid)
    if not ctx.all_sites:
        rows = [r for r in (await db.execute(select(EsgConnectorRow).where(EsgConnectorRow.runId == run.id, EsgConnectorRow.status == ROW_REJECTED)
                                             .order_by(EsgConnectorRow.rowNo))).scalars() if _visible(ctx, r)]
        body = S.rows_csv(rows)
    else:
        body = await S.rejected_csv(db, run)
    stamp = run.startedAt.astimezone(IST).strftime("%Y-%m-%d-%H%M")
    slug = re.sub(r"[^a-z0-9]+", "-", c.name.lower()).strip("-")
    return Response(body, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{slug}-rejected-{stamp}.csv"'})


@router.get("/{cid}/runs/{rid}/source")
async def source(cid: str, rid: str, ctx: EsgCtx = Depends(_dep(MANAGE)), db: AsyncSession = Depends(get_db)):
    """The file exactly as received (administrators only: it may hold every site's lines)."""
    c = await _conn(db, ctx, cid)
    run = await _run(db, c, rid)
    if not run.rawStorageKey:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This run kept no single source file")
    f = (run.filesJson or [{}])[0]
    name = re.sub(r'[^A-Za-z0-9._-]+', "_", f.get("name") or "source")
    return Response(read_bytes(run.rawStorageKey), media_type="application/octet-stream",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.get("/{cid}/blank.xlsx")
async def blank(cid: str, ctx: EsgCtx = Depends(_dep(OPERATE)), db: AsyncSession = Depends(get_db)):
    """An empty workbook with the template's columns, to fill in and upload."""
    from openpyxl import Workbook
    from openpyxl.styles import Font

    c = await _conn(db, ctx, cid)
    tpl = await db.get(EsgMappingTemplate, c.templateId)
    v = await S.published(db, c.templateId)
    if v is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "The template has no published version yet")
    cols = MP.normalise(v.specJson)["columns"]
    lib = LIBRARY.get(tpl.libraryKey or "") if tpl else None
    header = list(dict.fromkeys((lib["columns"] if lib else []) + [x for x in (cols["site"], cols["date"], *cols["metric"], cols["value"], cols["unit"]) if x]))
    wb = Workbook()
    ws = wb.active
    ws.title = "Data"
    ws.append(header)
    for cell in ws[1]:
        cell.font = Font(bold=True)
    ws.freeze_panes = "A2"
    for i, h in enumerate(header, start=1):
        ws.column_dimensions[ws.cell(1, i).column_letter].width = max(12, len(h) + 4)
    buf = io.BytesIO()
    wb.save(buf)
    slug = re.sub(r"[^a-z0-9]+", "-", c.name.lower()).strip("-")
    return Response(buf.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{slug}.xlsx"'})


# ── the webhook ─────────────────────────────────────────────────────────────
@router.post("/hooks/{hook_id}", status_code=status.HTTP_202_ACCEPTED)
async def hook(hook_id: str, request: Request, background: BackgroundTasks, db: AsyncSession = Depends(get_db)):
    """Rows pushed by a meter gateway or BMS. Signed: ``X-ESG-Signature: sha256=<hex HMAC-SHA256 of the body>`` with the
    secret ``ESG_CONN_<REF>_HMAC``; ``Idempotency-Key`` is required, and a repeated key returns the first run."""
    c = (await db.execute(select(EsgConnector).where(EsgConnector.hookId == hook_id))).scalar_one_or_none()
    if c is None or c.kind != "webhook_push" or not (await load_flags(db, c.partition)).get("ff_connectors"):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not found")
    bind_tenant(db, c.partition)
    key = secret(c.credentialsRef, "HMAC")
    if not key:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "The webhook's signing secret is not set up on the server.")
    raw = await request.body()
    if len(raw) > 5 * 1024 * 1024:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "At most 5 MB per push")
    sig = request.headers.get("X-ESG-Signature") or ""
    want = "sha256=" + hmac.new(key.encode(), raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig.strip().lower(), want):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Bad signature")
    idem = (request.headers.get("Idempotency-Key") or "").strip()
    if not idem or len(idem) > 200:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Send an Idempotency-Key header (at most 200 characters)")
    if c.status != CONN_ACTIVE:
        raise HTTPException(status.HTTP_409_CONFLICT, "The connector is not switched on")
    seen = (await db.execute(select(EsgConnectorRun).where(EsgConnectorRun.connectorId == c.id, EsgConnectorRun.idempotencyKey == idem))).scalar_one_or_none()
    if seen:
        return {"runId": seen.id, "status": seen.status, "repeat": True, **S.summary_of(seen)}
    try:
        S.json_rows(json.loads(raw))
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "The body is not valid JSON") from e
    except jobs.Permanent as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(e)) from e
    try:
        run = await S.start_run(db, c, "WEBHOOK", now=datetime.now(timezone.utc), content=raw, source_name=f"push {idem}"[:200], kind="json",
                                idempotency_key=idem)
    except S.ConnectorError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from e
    out = {"runId": run.id, "status": run.status, "repeat": False}
    await db.commit()
    background.add_task(S.execute, S.payload_of(run))
    return out

