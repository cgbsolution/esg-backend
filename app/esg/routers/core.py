"""ESG core API — F1 entry, F2 review, F3 data quality / close readiness,
F4 calculation + lineage + lock, F5 restatement, F6 factor library, settings."""

from __future__ import annotations

import hashlib
import mimetypes
from datetime import date, datetime, timezone

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import get_db
from app.models.user import User

from .. import close
from .. import models as M
from ..access import EsgCtx, assert_period_open, audit, client_ip, fy_bounds, fy_of, get_period, need_site, require_esg
from ..ai.client import AiError, drafting
from ..ai_provider import get_provider
from ..calc import FSet, RestatementRequired, diff_totals, pending_changes, run_calculation
from ..calc_manifest import replay
from ..catalog import METRIC_BY_CODE, METRICS, RESULTS
from ..common import (latest_run, metric_meta, month_label, parse_month, read_bytes, rec_out, result_label,
                      site_map, store_bytes, user_names)
from ..dq import RULES, missing_evidence, run_dq
from ..formatting import IST, day as fmt_day, display_rules
from ..intake.doctypes import field_label
from ..frameworks import seed_catalogue
from ..models_quality import AN_OPEN, AN_OVERRIDDEN, REASON_CODES, EsgEntryAnomaly
from ..quality import service as quality
from ..quality.anomaly import BLOCK, RULES as ANOMALY_RULES, WARN
from ..restate import carry_out, group_of
from ..restate import reject as reject_restatements
from ..tenancy import tenant_user_ids
from ..units import UnitError, allowed_units, to_canonical

router = APIRouter(prefix="/api/esg", tags=["esg"])
UTC = timezone.utc


def _now() -> datetime:
    return datetime.now(UTC)


def _shift(d: date, k: int) -> date:
    y, m = divmod(d.year * 12 + d.month - 1 + k, 12)
    return date(y, m + 1, 1)


# ── context ─────────────────────────────────────────────────────────────────
@router.get("/me")
async def me(ctx: EsgCtx = Depends(require_esg(None)), db: AsyncSession = Depends(get_db)):
    sites, s = await site_map(db, ctx.partition), ctx.setting
    periods = (await db.execute(select(M.EsgReportingPeriod).where(M.EsgReportingPeriod.partition == ctx.partition)
                                .order_by(M.EsgReportingPeriod.periodMonth))).scalars().all()
    # The month being worked on: the oldest one not locked yet.
    # The working month is the first open month after the last closed one; a
    # month reopened for a restatement further back does not move it.
    last_closed = max((i for i, p in enumerate(periods) if p.status in (M.PERIOD_LOCKED, M.PERIOD_RESTATED)), default=-1)
    current = next((p for p in periods[last_closed + 1:] if p.status in (M.PERIOD_OPEN, M.PERIOD_IN_REVIEW)),
                   periods[-1] if periods else None)
    return {
        "companyName": s.companyName, "shortName": s.shortName or s.companyName, "logoUrl": s.logoUrl, "cin": s.cin,
        "fyStartMonth": s.fyStartMonth, "display": display_rules(s.displayJson), "flags": ctx.flags,
        "periods": [{"month": p.periodMonth.isoformat(), "fy": p.fy, "status": p.status} for p in periods],
        "currentMonth": current.periodMonth.isoformat() if current else None, "currentFy": current.fy if current else None,
        "user": {"id": ctx.user.id, "name": ctx.user.name, "email": ctx.user.email, "role": ctx.user.role, "plantId": ctx.user.plantId},
        "permissions": sorted(ctx.perms), "allSites": ctx.all_sites,
        "sites": [s for pid, s in sites.items() if ctx.can_see_site(pid)],
        "aiEnabled": ctx.setting.aiEnabled, "aiProvider": ctx.setting.aiProvider, "defaultLocale": ctx.setting.defaultLocale,
        "isAssessor": ctx.perms == {"ESG.ASSURE"},
        "hiddenPages": await _hidden_pages(db, ctx),
    }


async def _hidden_pages(db: AsyncSession, ctx: EsgCtx) -> list[str]:
    """Pages whose data is not there yet. With the analytics flag on, peer benchmarks show cited figures only,
    so the page stays hidden until the first cited benchmark is added."""
    from .analytics import cited_count
    if ctx.flags.get("ff_analytics") and not await cited_count(db, ctx.partition):
        return ["/benchmarks"]
    return []


@router.get("/sites")
async def sites(ctx: EsgCtx = Depends(require_esg("ESG.READ")), db: AsyncSession = Depends(get_db)):
    sm = await site_map(db, ctx.partition)
    return [s for pid, s in sm.items() if ctx.can_see_site(pid)]


@router.get("/metrics")
async def metrics(ctx: EsgCtx = Depends(require_esg(None))):
    return [dict(m, allowedUnits=allowed_units(m["unit"])) for m in sorted(METRICS, key=lambda x: x["sortOrder"])]


@router.post("/admin/catalogue", include_in_schema=False)
async def reload_catalogue(ctx: EsgCtx = Depends(require_esg("ESG.ADMIN")), db: AsyncSession = Depends(get_db)):
    n = await seed_catalogue(db)
    await db.commit()
    return {"disclosures": n}


# ── periods ─────────────────────────────────────────────────────────────────
@router.get("/periods")
async def periods(ctx: EsgCtx = Depends(require_esg("ESG.READ")), db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(M.EsgReportingPeriod).where(M.EsgReportingPeriod.partition == ctx.partition)
                             .order_by(M.EsgReportingPeriod.periodMonth.desc()))).scalars().all()
    issues = dict((await db.execute(select(M.EsgDataQualityIssue.periodMonth, func.count()).where(
        M.EsgDataQualityIssue.partition == ctx.partition, M.EsgDataQualityIssue.status == M.DQ_OPEN,
        M.EsgDataQualityIssue.severity == M.SEV_BLOCKER).group_by(M.EsgDataQualityIssue.periodMonth))).all())
    flagged = await quality.open_blocks_by_month(db, ctx.partition)
    names = await user_names(db, {p.lockedById for p in rows})
    return [{"id": p.id, "month": p.periodMonth.isoformat(), "label": month_label(p.periodMonth), "fy": p.fy, "status": p.status,
             "version": p.version, "lockedAt": p.lockedAt.isoformat() if p.lockedAt else None, "lockedBy": names.get(p.lockedById),
             "openBlockers": issues.get(p.periodMonth, 0) + flagged.get(p.periodMonth, 0),
             "anomalyBlocks": flagged.get(p.periodMonth, 0)} for p in rows]


class PeriodStatusIn(BaseModel):
    status: str = Field(pattern="^(OPEN|IN_REVIEW)$")


@router.post("/periods/{month}/status")
async def set_period_status(month: str, body: PeriodStatusIn, ctx: EsgCtx = Depends(require_esg("ESG.CLOSE")), db: AsyncSession = Depends(get_db)):
    p = await get_period(db, ctx.partition, parse_month(month))
    assert_period_open(p)
    p.status = body.status
    await audit(db, ctx.partition, ctx.user, "PERIOD_STATUS", "EsgReportingPeriod", p.id, {"status": body.status})
    await db.flush()
    sm = await site_map(db, ctx.partition)
    await run_dq(db, ctx.partition, [p.periodMonth], {k: v["name"] for k, v in sm.items()})
    await db.commit()
    return {"ok": True, "status": p.status}


def _n(n: int, one: str, many: str) -> str:
    return one if n == 1 else many


@router.post("/periods/{month}/lock")
async def lock_period(month: str, ctx: EsgCtx = Depends(require_esg("ESG.LOCK")), db: AsyncSession = Depends(get_db)):
    m = parse_month(month)
    p = await get_period(db, ctx.partition, m)
    assert_period_open(p)
    sm = await site_map(db, ctx.partition)
    await run_dq(db, ctx.partition, [m], {k: v["name"] for k, v in sm.items()})
    await db.flush()
    # The same three counts as Close readiness, so the refusal and the card always agree.
    blockers = (await db.execute(select(M.EsgDataQualityIssue).where(
        M.EsgDataQualityIssue.partition == ctx.partition, M.EsgDataQualityIssue.periodMonth == m,
        M.EsgDataQualityIssue.status == M.DQ_OPEN, M.EsgDataQualityIssue.severity == M.SEV_BLOCKER))).scalars().all()
    dq = [b for b in blockers if b.ruleCode != "DQ.EVIDENCE_MISSING"]
    no_bill = await missing_evidence(db, ctx.partition, [m])
    flagged = sum((await quality.open_blocks(db, ctx.partition, m)).values())
    total = len(dq) + len(no_bill) + flagged
    if total:
        await db.commit()
        parts = []
        if dq:
            parts.append(f"{len(dq)} in data quality")
        if flagged:
            parts.append(f"{flagged} flagged {_n(flagged, 'value', 'values')}, waiting or returned")
        if no_bill:
            parts.append(f"{len(no_bill)} {_n(len(no_bill), 'value needs its bill', 'values need their bills')}")
        raise HTTPException(status.HTTP_409_CONFLICT, {
            "message": f"{month_label(m)} cannot be locked: {total} {_n(total, 'blocker is', 'blockers are')} open "
                       f"({'; '.join(parts)}). Resolve them before locking.",
            "blockers": total, "dataQuality": len(dq), "flagged": flagged, "evidenceMissing": len(no_bill),
            "issueIds": [b.id for b in dq], "recordIds": [r.id for r in no_bill]})
    pending = (await db.execute(select(func.count()).select_from(M.EsgDataTask).where(
        M.EsgDataTask.partition == ctx.partition, M.EsgDataTask.periodMonth == m, M.EsgDataTask.status != M.TASK_APPROVED))).scalar_one()
    if pending:
        raise HTTPException(status.HTTP_409_CONFLICT, {"message": f"{pending} data {_n(pending, 'task', 'tasks')} for {month_label(m)} {_n(pending, 'is', 'are')} not approved yet."})
    try:
        run, _res, ih, oh = await run_calculation(db, ctx.partition, await _all_fys(db, ctx.partition), ctx.user.id, title=f"{month_label(m)} lock")
    except RestatementRequired as e:
        raise HTTPException(status.HTTP_409_CONFLICT, {"message": f"{e} Then lock {month_label(m)}.", "restatementRequired": True, "fys": e.fys})
    p.status, p.lockedAt, p.lockedById, p.lockRunId = M.PERIOD_LOCKED, _now(), ctx.user.id, run.id
    await audit(db, ctx.partition, ctx.user, "PERIOD_LOCK", "EsgReportingPeriod", p.id, {"month": month, "runId": run.id, "outputsHash": oh})
    await db.commit()
    return {"ok": True, "status": p.status, "runId": run.id, "inputsHash": ih, "outputsHash": oh}


# ── F1: contributor tasks ───────────────────────────────────────────────────
async def _last_value(db: AsyncSession, plant: str, metric: str, month: date):
    r = (await db.execute(select(M.EsgActivityRecord).where(
        M.EsgActivityRecord.plantId == plant, M.EsgActivityRecord.metricCode == metric,
        M.EsgActivityRecord.periodMonth == _shift(month, -1), M.EsgActivityRecord.isCurrent.is_(True),
        M.EsgActivityRecord.status.in_([M.REC_SUBMITTED, M.REC_APPROVED])))).scalar_one_or_none()
    return r


def _today_ist() -> date:
    return datetime.now(IST).date()


def _overdue(t: M.EsgDataTask, today: date | None = None) -> bool:
    """Past its due date and still with the plant (not yet sent, or returned for correction)."""
    return t.status in (M.TASK_OPEN, M.TASK_RETURNED) and t.dueDate < (today or _today_ist())


def _task_out(t: M.EsgDataTask, sites: dict, names: dict, last: M.EsgActivityRecord | None = None) -> dict:
    meta = METRIC_BY_CODE.get(t.metricCode, {})
    return {"id": t.id, "plantId": t.plantId, "siteCode": sites.get(t.plantId, {}).get("code"), "siteName": sites.get(t.plantId, {}).get("name"),
            "periodMonth": t.periodMonth.isoformat(), "periodLabel": month_label(t.periodMonth), "metricCode": t.metricCode,
            "metricName": meta.get("name"), "metricNameHi": meta.get("nameHi"), "metricNameKn": meta.get("nameKn"),
            "metricNameTa": meta.get("nameTa"),
            "unit": meta.get("unit"), "category": meta.get("category"), "evidenceRequired": meta.get("evidenceRequired"),
            "sortOrder": meta.get("sortOrder"), "dueDate": t.dueDate.isoformat(), "overdue": _overdue(t), "status": t.status, "assigneeId": t.assigneeId,
            "assigneeName": names.get(t.assigneeId), "checkerId": t.checkerId, "checkerName": names.get(t.checkerId),
            "currentRecordId": t.currentRecordId, "draftValue": t.draftValue, "draftUnit": t.draftUnit,
            "draftEvidenceIds": t.draftEvidenceIds or [], "lastComment": t.lastComment,
            "lastMonthValue": last.normalisedValue if last else None}


@router.get("/tasks")
async def my_tasks(month: str | None = None, ctx: EsgCtx = Depends(require_esg("ESG.ENTER")), db: AsyncSession = Depends(get_db)):
    q = select(M.EsgDataTask).where(M.EsgDataTask.partition == ctx.partition, M.EsgDataTask.assigneeId == ctx.user.id)
    if month:
        q = q.where(M.EsgDataTask.periodMonth == parse_month(month))
    tasks = (await db.execute(q)).scalars().all()
    sites = await site_map(db, ctx.partition)
    names = await user_names(db, {t.assigneeId for t in tasks} | {t.checkerId for t in tasks})
    items = sorted([_task_out(t, sites, names) for t in tasks], key=lambda x: (x["periodMonth"], x["sortOrder"] or 0))
    months = sorted({t["periodMonth"] for t in items})
    summary = []
    for mth in months:
        its = [t for t in items if t["periodMonth"] == mth]
        done = sum(1 for t in its if t["status"] in (M.TASK_SUBMITTED, M.TASK_APPROVED))
        summary.append({"month": mth, "label": month_label(date.fromisoformat(mth)), "total": len(its), "done": done,
                        "returned": sum(1 for t in its if t["status"] == M.TASK_RETURNED),
                        "overdue": sum(1 for t in its if t["overdue"]),
                        "pct": round(done * 100 / len(its)) if its else 0,
                        "dueDate": min(t["dueDate"] for t in its)})
    return {"items": items, "summary": summary}


async def _get_task(db: AsyncSession, ctx: EsgCtx, task_id: str) -> M.EsgDataTask:
    t = await db.get(M.EsgDataTask, task_id)
    if t is None or t.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Task not found")
    need_site(ctx, t.plantId)
    return t


async def _evidence_out(db: AsyncSession, ids: list[str]) -> list[dict]:
    if not ids:
        return []
    rows = (await db.execute(select(M.EsgEvidence).where(M.EsgEvidence.id.in_(ids)))).scalars().all()
    return [{"id": e.id, "name": e.originalName, "sha256": e.sha256, "sizeBytes": e.sizeBytes, "mimeType": e.mimeType,
             "captureMethod": e.captureMethod, "capturedAt": e.capturedAt.isoformat(), "aiExtraction": e.aiExtractionJson,
             "duplicateOfId": e.duplicateOfId} for e in rows]


@router.get("/tasks/{task_id}")
async def task_detail(task_id: str, ctx: EsgCtx = Depends(require_esg("ESG.READ")), db: AsyncSession = Depends(get_db)):
    t = await _get_task(db, ctx, task_id)
    sites = await site_map(db, ctx.partition)
    last = await _last_value(db, t.plantId, t.metricCode, t.periodMonth)
    rec = await db.get(M.EsgActivityRecord, t.currentRecordId) if t.currentRecordId else None
    names = await user_names(db, {t.assigneeId, t.checkerId, rec.makerId if rec else None, rec.checkerId if rec else None})
    period = await get_period(db, ctx.partition, t.periodMonth)
    history = []
    cur = rec
    while cur is not None:
        history.append(rec_out(cur, names, sites))
        cur = await db.get(M.EsgActivityRecord, cur.supersedesId) if cur.supersedesId else None
    ev_ids = list(dict.fromkeys((t.draftEvidenceIds or []) + ((rec.evidenceIds or []) if rec else [])))
    return {"task": _task_out(t, sites, names, last), "record": rec_out(rec, names, sites) if rec else None, "history": history,
            "evidence": await _evidence_out(db, ev_ids), "periodStatus": period.status,
            "allowedUnits": allowed_units(METRIC_BY_CODE[t.metricCode]["unit"]), "draftAiFields": t.draftAiFields,
            "aiEnabled": ctx.setting.aiEnabled, "canEdit": t.assigneeId == ctx.user.id and t.status in (M.TASK_OPEN, M.TASK_RETURNED)
            and period.status not in (M.PERIOD_LOCKED, M.PERIOD_RESTATED)}


@router.post("/tasks/{task_id}/evidence")
async def upload_evidence(task_id: str, request: Request, file: UploadFile = File(...), captureMethod: str = Form("UPLOAD"),
                          attachExisting: bool = Form(False),
                          ctx: EsgCtx = Depends(require_esg("ESG.ENTER")), db: AsyncSession = Depends(get_db)):
    """Attach a file to an entry. A file already in the company's evidence is refused with a link to where it is,
    except that the same site may attach the stored copy again (one bill covering two months) with ``attachExisting``."""
    from ..intake.service import find_duplicate

    t = await _get_task(db, ctx, task_id)
    assert_period_open(await get_period(db, ctx.partition, t.periodMonth))
    content = await file.read()
    if not content:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "The file is empty")
    if len(content) > 15 * 1024 * 1024:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "Files up to 15 MB are accepted")
    mime = file.content_type or mimetypes.guess_type(file.filename or "")[0] or "application/octet-stream"
    if not (mime == "application/pdf" or mime.startswith("image/")):
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "Upload a PDF or a photo of the bill")
    sha = hashlib.sha256(content).hexdigest()
    dup = await find_duplicate(db, ctx.partition, sha)
    if dup:
        first = await db.get(M.EsgEvidence, dup["evidenceId"])
        same_site = first.plantId == t.plantId
        if not (attachExisting and same_site):
            raise HTTPException(status.HTTP_409_CONFLICT, {
                "code": "DUPLICATE_FILE", "existing": {**dup, "sameSite": same_site},
                "message": (f"This file was already uploaded on {fmt_day(first.capturedAt)} as {first.originalName}. "
                            + ("If the bill covers this month too, attach the stored copy instead of uploading it again." if same_site else
                               "It belongs to another site, so it cannot be used as evidence here."))})
        t.draftEvidenceIds = list(dict.fromkeys((t.draftEvidenceIds or []) + [first.id]))
        await audit(db, ctx.partition, ctx.user, "EVIDENCE_REATTACH", "EsgEvidence", first.id, {"sha256": sha, "taskId": t.id, "ip": client_ip(request)})
        await db.commit()
        return {"id": first.id, "name": first.originalName, "sha256": sha, "sizeBytes": first.sizeBytes, "mimeType": first.mimeType,
                "reattached": True, "duplicateOf": None}
    ext = ".pdf" if mime == "application/pdf" else ("." + mime.split("/")[1])
    sha, key = store_bytes(ctx.partition, content, ext)
    e = M.EsgEvidence(partition=ctx.partition, plantId=t.plantId, storageKey=key, sha256=sha, sizeBytes=len(content), mimeType=mime,
                      originalName=file.filename or "upload", captureMethod=captureMethod if captureMethod in ("CAMERA", "UPLOAD") else "UPLOAD",
                      capturedById=ctx.user.id, capturedAt=_now())
    db.add(e)
    await db.flush()
    t.draftEvidenceIds = list(dict.fromkeys((t.draftEvidenceIds or []) + [e.id]))
    await audit(db, ctx.partition, ctx.user, "EVIDENCE_UPLOAD", "EsgEvidence", e.id, {"sha256": sha, "taskId": t.id, "ip": client_ip(request)})
    await db.commit()
    return {"id": e.id, "name": e.originalName, "sha256": sha, "sizeBytes": e.sizeBytes, "mimeType": mime, "duplicateOf": None}


class ExtractIn(BaseModel):
    evidenceId: str


@router.post("/tasks/{task_id}/extract")
async def extract(task_id: str, body: ExtractIn, ctx: EsgCtx = Depends(require_esg("ESG.ENTER")), db: AsyncSession = Depends(get_db)):
    if not ctx.setting.aiEnabled:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "AI assistance is turned off for this company")
    t = await _get_task(db, ctx, task_id)
    e = await db.get(M.EsgEvidence, body.evidenceId)
    if e is None or e.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Evidence not found")
    prov = get_provider(ctx.setting.aiProvider)
    content = read_bytes(e.storageKey)
    try:
        out = await drafting(prov.name, "extract_bill", "1", lambda p: p.extract_bill(content, e.originalName, e.sha256),
                             partition=ctx.partition, text=e.sha256, user_id=ctx.user.id, ref=("EsgEvidence", e.id))
    except AiError as err:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"The bill could not be read. {err} You can type the value in.") from err
    e.aiExtractionJson, e.aiAssisted = out, True
    fields = out.get("fields", {})
    suggested = None
    if t.metricCode.startswith("ELEC_") and (fields.get("unitsKwh") or {}).get("value") is not None:
        suggested = {"value": fields["unitsKwh"]["value"], "unit": "kWh", "confidence": fields["unitsKwh"]["confidence"]}
    t.draftAiFields = {"provider": out.get("provider"), "evidenceId": e.id,
                       "fields": {k: dict(v, corrected=False, original=v.get("value"), label=field_label(k)) for k, v in fields.items()}}
    db.add(M.EsgAiDraft(partition=ctx.partition, kind="EXTRACTION", provider=prov.name, prompt=f"extract_bill:{e.sha256}",
                        output=str(fields)[:4000], requestedById=ctx.user.id))
    await audit(db, ctx.partition, ctx.user, "AI_EXTRACT", "EsgEvidence", e.id, {"provider": prov.name})
    await db.commit()
    return {"provider": prov.name, "method": out.get("method"), "fields": t.draftAiFields["fields"], "suggested": suggested,
            "lowConfidence": [k for k, v in fields.items() if (v.get("confidence") or 0) < 0.7]}


class SubmitIn(BaseModel):
    value: float
    unit: str
    comment: str | None = None
    aiFields: dict | None = None  # {field: {value, confidence, corrected, original}}


def _variance(value: float, last: float | None) -> dict:
    if last in (None, 0):
        return {"lastMonth": last, "variancePct": None, "warning": False}
    pct = (value - last) * 100 / last
    return {"lastMonth": last, "variancePct": round(pct, 1), "warning": abs(pct) > 25}


@router.post("/tasks/{task_id}/submit")
async def submit(task_id: str, body: SubmitIn, ctx: EsgCtx = Depends(require_esg("ESG.ENTER")), db: AsyncSession = Depends(get_db)):
    t = await _get_task(db, ctx, task_id)
    period = await get_period(db, ctx.partition, t.periodMonth)
    assert_period_open(period)
    if t.assigneeId != ctx.user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the assigned contributor can submit this task")
    if t.status not in (M.TASK_OPEN, M.TASK_RETURNED):
        raise HTTPException(status.HTTP_409_CONFLICT, f"This task is already {t.status.lower()}")
    draft = t.draftAiFields or {}
    if draft.get("origin") == "ocr":  # filled from a bill: keep what the bill said, so a typed-over value is caught
        from ..intake.service import record_ai

        ai_json, extra = record_ai(t, body.aiFields), {"origin": "ocr"}
    else:
        ai = body.aiFields if body.aiFields else draft.get("fields")
        ai_json, extra = ({"fields": ai, "provider": draft.get("provider")} if ai else None), {}
    rec, found, conv = await file_record(db, ctx, t, period, body.value, body.unit, body.comment, ai_json, **extra)
    last = await _last_value(db, t.plantId, t.metricCode, t.periodMonth)
    await db.commit()
    return {"recordId": rec.id, "status": rec.status, "normalisedValue": conv.value, "conversionNote": conv.note,
            **_variance(conv.value, last.normalisedValue if last else None), "flags": [x.as_dict() for x in found]}


async def file_record(db: AsyncSession, ctx: EsgCtx, t: M.EsgDataTask, period: M.EsgReportingPeriod, value: float, unit: str,
                      comment: str | None, ai_json: dict | None, *, origin: str = "manual", extraction_confidence: float | None = None,
                      raw_hash: str | None = None) -> tuple[M.EsgActivityRecord, list, object]:
    """File the contributor's value for a task as a submitted ledger entry, score it and audit it.
    The caller has checked the period is open, the task is the user's and is open. Does not commit."""
    meta = metric_meta(t.metricCode)
    if value < 0 and not meta.get("allowNegative"):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "The value cannot be negative")
    try:
        conv = to_canonical(value, unit, meta["unit"])
    except UnitError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(e)) from e
    ev_ids = t.draftEvidenceIds or []
    if meta.get("evidenceRequired") and not ev_ids:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Attach the bill or invoice before submitting")
    prev = await db.get(M.EsgActivityRecord, t.currentRecordId) if t.currentRecordId else None
    now = _now()
    rec = M.EsgActivityRecord(
        partition=ctx.partition, plantId=t.plantId, periodId=period.id, periodMonth=t.periodMonth, metricCode=t.metricCode,
        value=value, unit=unit, normalisedValue=conv.value, normalisedUnit=conv.unit, conversionNote=conv.note,
        sourceType="BILL" if ev_ids else "MANUAL", sourceRef=None, makerId=ctx.user.id, status=M.REC_SUBMITTED,
        aiAssisted=bool(ai_json), aiFieldsJson=ai_json, evidenceIds=ev_ids, comment=comment, taskId=t.id,
        version=(prev.version + 1) if prev else 1, supersedesId=prev.id if prev else None, isCurrent=True, createdAt=now, submittedAt=now,
        origin=origin, extractionConfidence=extraction_confidence, rawPayloadHash=raw_hash,
        ingestedById=ctx.user.id if origin != "manual" else None, ingestedAt=now if origin != "manual" else None)
    if prev is not None:
        prev.isCurrent = False
        if prev.status == M.REC_RETURNED:
            prev.status = M.REC_SUPERSEDED
    db.add(rec)
    await db.flush()
    for eid in ev_ids:
        db.add(M.EsgEvidenceLink(evidenceId=eid, recordId=rec.id))
    t.status, t.currentRecordId, t.draftValue, t.draftUnit = M.TASK_SUBMITTED, rec.id, value, unit
    await db.flush()
    found = await quality.score_record(db, ctx.partition, rec) if ctx.flags.get("ff_anomaly") else []
    await audit(db, ctx.partition, ctx.user, "RECORD_SUBMIT", "EsgActivityRecord", rec.id,
                {"taskId": t.id, "value": value, "unit": unit, "aiAssisted": rec.aiAssisted, "origin": origin,
                 "flags": [x.rule for x in found]})
    return rec, found, conv


# ── F2: checker review ──────────────────────────────────────────────────────
_SEV_RANK = {BLOCK: 0, WARN: 1, None: 2}


def _finding_out(a: EsgEntryAnomaly, names: dict | None = None) -> dict:
    return {"id": a.id, "rule": a.ruleCode, "title": ANOMALY_RULES[a.ruleCode].title if a.ruleCode in ANOMALY_RULES else a.ruleCode,
            "severity": a.severity, "observed": a.observed, "expectedLow": a.expectedLow, "expectedHigh": a.expectedHigh,
            "explanation": a.explanation, "suggestion": a.suggestionJson, "status": a.status, "computedAt": a.computedAt.isoformat(),
            "rulesVersion": a.rulesVersion, "reasonCode": a.reasonCode, "reasonLabel": REASON_CODES.get(a.reasonCode or ""),
            "justification": a.justification, "resolvedBy": (names or {}).get(a.resolvedById),
            "resolvedAt": a.resolvedAt.isoformat() if a.resolvedAt else None}


def _worst(flags: list[dict]) -> str | None:
    sev = {x["severity"] for x in flags}
    return BLOCK if BLOCK in sev else WARN if sev else None


async def _findings_for(db: AsyncSession, partition: str, record_ids: list[str], open_only: bool) -> dict[str, list[EsgEntryAnomaly]]:
    q = select(EsgEntryAnomaly).where(EsgEntryAnomaly.partition == partition, EsgEntryAnomaly.recordId.in_(record_ids or ["-"]))
    if open_only:
        q = q.where(EsgEntryAnomaly.status == AN_OPEN)
    out: dict[str, list[EsgEntryAnomaly]] = {}
    for a in (await db.execute(q)).scalars():
        out.setdefault(a.recordId, []).append(a)
    for v in out.values():
        v.sort(key=lambda a: (a.severity != BLOCK, a.ruleCode))
    return out


def _pct(a: float | None, b: float | None) -> float | None:
    return round((a - b) * 100 / b, 1) if a is not None and b not in (None, 0) else None


@router.get("/review")
async def review_inbox(state: str = Query("SUBMITTED", pattern="^(SUBMITTED|RETURNED|APPROVED)$"),
                       month: str | None = None, fy: str | None = None,
                       ctx: EsgCtx = Depends(require_esg("ESG.CHECK")), db: AsyncSession = Depends(get_db)):
    q = select(M.EsgDataTask).where(M.EsgDataTask.partition == ctx.partition, M.EsgDataTask.status == state)
    if not ctx.all_sites:
        q = q.where(M.EsgDataTask.plantId.in_(ctx.site_ids or ["-"]))
    if month:
        q = q.where(M.EsgDataTask.periodMonth == parse_month(month))
    elif fy:
        lo, hi = fy_bounds(fy)
        q = q.where(M.EsgDataTask.periodMonth >= lo, M.EsgDataTask.periodMonth <= hi)
    tasks = (await db.execute(q.order_by(M.EsgDataTask.periodMonth, M.EsgDataTask.metricCode))).scalars().all()
    sites = await site_map(db, ctx.partition)
    recs = {r.id: r for r in (await db.execute(select(M.EsgActivityRecord).where(
        M.EsgActivityRecord.id.in_([t.currentRecordId for t in tasks if t.currentRecordId] or ["-"])))).scalars()}
    names = await user_names(db, {t.assigneeId for t in tasks} | {t.checkerId for t in tasks} | {r.makerId for r in recs.values()})
    # last month and the same month last year, for the change columns
    want = {(r.plantId, r.metricCode, _shift(r.periodMonth, k)) for r in recs.values() for k in (-1, -12)}
    prior: dict[tuple, float] = {}
    if want:
        rows = (await db.execute(select(M.EsgActivityRecord.plantId, M.EsgActivityRecord.metricCode, M.EsgActivityRecord.periodMonth,
                                        M.EsgActivityRecord.normalisedValue).where(
            M.EsgActivityRecord.partition == ctx.partition, M.EsgActivityRecord.isCurrent.is_(True),
            M.EsgActivityRecord.status.in_([M.REC_SUBMITTED, M.REC_APPROVED]),
            M.EsgActivityRecord.metricCode.in_({w[1] for w in want}), M.EsgActivityRecord.periodMonth.in_({w[2] for w in want})))).all()
        prior = {(p, m, d): v for p, m, d, v in rows if (p, m, d) in want}
    flags_on = bool(ctx.flags.get("ff_anomaly"))
    found = await _findings_for(db, ctx.partition, list(recs), open_only=state == "SUBMITTED") if flags_on else {}
    ev_first = {r.id: (r.evidenceIds or [None])[0] for r in recs.values()}
    evid = {e.id: e for e in (await db.execute(select(M.EsgEvidence).where(
        M.EsgEvidence.id.in_([x for x in ev_first.values() if x] or ["-"])))).scalars()}
    out = []
    for t in tasks:
        r = recs.get(t.currentRecordId)
        if r is None:
            continue
        item = _task_out(t, sites, names)
        lm = prior.get((r.plantId, r.metricCode, _shift(r.periodMonth, -1)))
        ly = prior.get((r.plantId, r.metricCode, _shift(r.periodMonth, -12)))
        flags = [_finding_out(a) for a in found.get(r.id, [])]
        e = evid.get(ev_first.get(r.id) or "")
        own = r.makerId == ctx.user.id
        item.update({"value": r.value, "valueUnit": r.unit, "normalisedValue": r.normalisedValue, "makerId": r.makerId,
                     "makerName": names.get(r.makerId), "submittedAt": r.submittedAt.isoformat() if r.submittedAt else None,
                     "ownSubmission": own, "aiAssisted": r.aiAssisted, "evidenceCount": len(r.evidenceIds or []),
                     "lastMonth": lm, "lastYear": ly, "momPct": _pct(r.normalisedValue, lm), "yoyPct": _pct(r.normalisedValue, ly),
                     "flags": flags, "worst": _worst(flags), "origin": r.origin, "ocr": bool(r.aiAssisted or r.origin == "ocr"),
                     "supplier": r.origin == "supplier_portal", "connector": r.origin in ("connector", "hrms"),
                     "evidence": {"id": e.id, "name": e.originalName, "mimeType": e.mimeType} if e else None,
                     "approvalReasonCode": r.approvalReasonCode, "approvalJustification": r.approvalJustification,
                     "eligibleForBulk": state == "SUBMITTED" and not own and not flags and bool(r.evidenceIds)})
        out.append(item)
    out.sort(key=lambda x: (_SEV_RANK.get(x["worst"], 2), x["periodMonth"], x["sortOrder"] or 0, x["siteCode"] or ""))
    return {"items": out, "count": len(out), "flagsOn": flags_on,
            "counts": {"blocked": sum(1 for x in out if x["worst"] == BLOCK), "warnings": sum(1 for x in out if x["worst"] == WARN),
                       "clean": sum(1 for x in out if x["worst"] is None), "ocr": sum(1 for x in out if x["ocr"]),
                       "supplier": sum(1 for x in out if x["supplier"]), "connector": sum(1 for x in out if x["connector"])},
            "reasonCodes": [{"code": k, "label": v} for k, v in REASON_CODES.items()]}


@router.get("/review/{task_id}")
async def review_detail(task_id: str, ctx: EsgCtx = Depends(require_esg("ESG.CHECK")), db: AsyncSession = Depends(get_db)):
    d = await task_detail(task_id, ctx, db)
    rec = d["record"]
    d["anomalies"], d["series"], d["peers"], d["returns"], d["dqIssues"] = [], [], [], [], []
    d["reasonCodes"] = [{"code": k, "label": v} for k, v in REASON_CODES.items()]
    d["flagsOn"] = bool(ctx.flags.get("ff_anomaly"))
    d["peerBasis"], d["siteType"] = "absolute", None
    d["documents"], d["connector"] = [], None
    if not rec:
        return d
    r_row = await db.get(M.EsgActivityRecord, rec["id"])
    if r_row is not None and r_row.origin == "ocr":
        from ..intake.service import documents_for
        d["documents"] = await documents_for(db, ctx.partition, r_row.aiFieldsJson)
    if r_row is not None and r_row.origin in ("connector", "hrms"):
        from ..connectors.service import provenance
        d["connector"] = await provenance(db, r_row)
    d["variance"] = _variance(rec["normalisedValue"], d["task"]["lastMonthValue"])
    d["ownSubmission"] = rec["makerId"] == ctx.user.id
    plant, metric, m = rec["plantId"], rec["metricCode"], date.fromisoformat(rec["periodMonth"])
    if d["flagsOn"]:
        found = await _findings_for(db, ctx.partition, [rec["id"]], open_only=False)
        names = await user_names(db, {a.resolvedById for a in found.get(rec["id"], [])})
        d["anomalies"] = [_finding_out(a, names) for a in found.get(rec["id"], [])]
    # the last 13 months at this site, this one included
    rows = (await db.execute(select(M.EsgActivityRecord.periodMonth, M.EsgActivityRecord.normalisedValue, M.EsgActivityRecord.status).where(
        M.EsgActivityRecord.partition == ctx.partition, M.EsgActivityRecord.plantId == plant, M.EsgActivityRecord.metricCode == metric,
        M.EsgActivityRecord.isCurrent.is_(True), M.EsgActivityRecord.status.in_([M.REC_SUBMITTED, M.REC_APPROVED]),
        M.EsgActivityRecord.periodMonth >= _shift(m, -12), M.EsgActivityRecord.periodMonth <= m))).all()
    by_m = {pm: (v, s) for pm, v, s in rows}
    d["series"] = [{"month": _shift(m, -k).isoformat(), "label": month_label(_shift(m, -k)),
                    "value": by_m.get(_shift(m, -k), (None, None))[0], "status": by_m.get(_shift(m, -k), (None, None))[1],
                    "current": k == 0} for k in range(12, -1, -1)]
    # similar sites in the same month, per piece where production is reported
    sites = await site_map(db, ctx.partition)
    stype = sites.get(plant, {}).get("siteType")
    same = [p for p, s in sites.items() if s["siteType"] == stype]
    vals = (await db.execute(select(M.EsgActivityRecord.plantId, M.EsgActivityRecord.metricCode, M.EsgActivityRecord.normalisedValue).where(
        M.EsgActivityRecord.partition == ctx.partition, M.EsgActivityRecord.periodMonth == m, M.EsgActivityRecord.plantId.in_(same or ["-"]),
        M.EsgActivityRecord.metricCode.in_([metric, "PRODUCTION_PIECES"]), M.EsgActivityRecord.isCurrent.is_(True),
        M.EsgActivityRecord.status.in_([M.REC_SUBMITTED, M.REC_APPROVED])))).all()
    own_v = {p: v for p, c, v in vals if c == metric}
    prod = {p: v for p, c, v in vals if c == "PRODUCTION_PIECES" and v}
    per_piece = metric != "PRODUCTION_PIECES" and plant in prod
    def key(x: dict) -> float:
        return -(x["perThousand"] if per_piece and x["perThousand"] is not None else x["value"])
    d["peers"] = sorted([{"plantId": p, "siteCode": sites[p]["code"], "siteName": sites[p]["name"], "value": v,
                          "perThousand": (v * 1000 / prod[p]) if per_piece and p in prod else None, "self": p == plant}
                         for p, v in own_v.items()], key=key)
    d["peerBasis"] = "perThousand" if per_piece else "absolute"
    d["siteType"] = stype
    d["returns"] = [{"version": h["version"], "value": h["value"], "unit": h["unit"], "comment": h["reviewComment"],
                     "by": h["checkerName"], "at": h["reviewedAt"]}
                    for h in d["history"] if h["status"] in (M.REC_RETURNED, M.REC_SUPERSEDED) and h["reviewComment"]]
    dq = (await db.execute(select(M.EsgDataQualityIssue).where(
        M.EsgDataQualityIssue.partition == ctx.partition, M.EsgDataQualityIssue.plantId == plant, M.EsgDataQualityIssue.periodMonth == m,
        M.EsgDataQualityIssue.status == M.DQ_OPEN))).scalars().all()
    d["dqIssues"] = [{"id": i.id, "ruleCode": i.ruleCode, "severity": i.severity, "message": i.message}
                     for i in dq if i.metricCode in (None, metric) or rec["id"] in (i.recordIds or [])]
    return d


class ReviewIn(BaseModel):
    comment: str | None = None
    reasonCode: str | None = None
    justification: str | None = None


async def _reviewable(db, ctx, task_id) -> tuple[M.EsgDataTask, M.EsgActivityRecord]:
    t = await _get_task(db, ctx, task_id)
    assert_period_open(await get_period(db, ctx.partition, t.periodMonth))
    if t.status != M.TASK_SUBMITTED or not t.currentRecordId:
        raise HTTPException(status.HTTP_409_CONFLICT, "Nothing is waiting for review on this task")
    r = await db.get(M.EsgActivityRecord, t.currentRecordId)
    # Only someone who covers the value's site may approve or return it. _get_task already refused a task of
    # another site; the record is checked too, so a record that names another site is never decided here.
    need_site(ctx, r.plantId)
    if r.makerId == ctx.user.id:
        # maker ≠ checker — enforced here, server-side, whatever the UI shows
        raise HTTPException(status.HTTP_403_FORBIDDEN, "You entered this value, so you cannot also approve it (maker ≠ checker).")
    return t, r


async def _open_findings(db: AsyncSession, ctx: EsgCtx, r: M.EsgActivityRecord) -> list[EsgEntryAnomaly]:
    """Re-score the entry, then return its unresolved findings. Nothing when anomaly checks are off."""
    if not ctx.flags.get("ff_anomaly"):
        return []
    await quality.score_records(db, ctx.partition, [r])
    return (await _findings_for(db, ctx.partition, [r.id], open_only=True)).get(r.id, [])


MIN_JUSTIFICATION = 20


def _override_problem(body: ReviewIn) -> str | None:
    if body.reasonCode not in REASON_CODES:
        return "Choose a reason: " + ", ".join(REASON_CODES.values()) + "."
    if len((body.justification or "").strip()) < MIN_JUSTIFICATION:
        return f"Explain why the value is right in at least {MIN_JUSTIFICATION} characters."
    return None


def _approve(ctx: EsgCtx, t: M.EsgDataTask, r: M.EsgActivityRecord, comment: str | None, found: list[EsgEntryAnomaly],
             reason: str | None = None, justification: str | None = None) -> None:
    now = _now()
    r.status, r.checkerId, r.reviewedAt, r.reviewComment = M.REC_APPROVED, ctx.user.id, now, comment
    t.status, t.lastComment = M.TASK_APPROVED, comment
    blocking = any(a.severity == BLOCK for a in found)
    if blocking:
        r.approvalReasonCode, r.approvalJustification = reason, justification
    for a in found:
        a.status, a.resolvedById, a.resolvedAt = AN_OVERRIDDEN, ctx.user.id, now
        if blocking:
            a.reasonCode, a.justification = reason, justification


def _return(ctx: EsgCtx, t: M.EsgDataTask, r: M.EsgActivityRecord, comment: str) -> None:
    r.status, r.checkerId, r.reviewedAt, r.reviewComment = M.REC_RETURNED, ctx.user.id, _now(), comment
    t.status, t.lastComment = M.TASK_RETURNED, comment


class BulkIn(BaseModel):
    taskIds: list[str] = Field(min_length=1, max_length=500)
    comment: str | None = None


def _why(e: HTTPException) -> str:
    return e.detail if isinstance(e.detail, str) else (e.detail or {}).get("message", "Not allowed")


# The bulk routes come before /review/{task_id}/... so their names are never read as a task id.
@router.post("/review/bulk-approve")
async def bulk_approve(body: BulkIn, ctx: EsgCtx = Depends(require_esg("ESG.CHECK")), db: AsyncSession = Depends(get_db)):
    """All or nothing: every row must have no flags and evidence attached."""
    ids = list(dict.fromkeys(body.taskIds))
    ok, refused = [], []
    for tid in ids:
        try:
            t, r = await _reviewable(db, ctx, tid)
        except HTTPException as e:
            refused.append({"taskId": tid, "reason": _why(e)})
            continue
        found = await _open_findings(db, ctx, r)
        if found:
            refused.append({"taskId": tid, "reason": f"{len(found)} flag{'s' if len(found) > 1 else ''} to look at: approve it on its own."})
        elif not r.evidenceIds:
            refused.append({"taskId": tid, "reason": "No evidence is attached."})
        else:
            ok.append((t, r))
    if refused:
        await db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, {
            "message": f"{len(refused)} of {len(ids)} cannot be approved together. Nothing was approved.", "refused": refused})
    for t, r in ok:
        _approve(ctx, t, r, body.comment, [])
        await audit(db, ctx.partition, ctx.user, "RECORD_APPROVE", "EsgActivityRecord", r.id,
                    {"taskId": t.id, "comment": body.comment, "bulk": True})
    await db.commit()
    return {"ok": True, "approved": len(ok)}


@router.post("/review/bulk-return")
async def bulk_return(body: BulkIn, ctx: EsgCtx = Depends(require_esg("ESG.CHECK")), db: AsyncSession = Depends(get_db)):
    comment = (body.comment or "").strip()
    if not comment:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Say what needs to change when returning values")
    ids = list(dict.fromkeys(body.taskIds))
    ok, refused = [], []
    for tid in ids:
        try:
            ok.append(await _reviewable(db, ctx, tid))
        except HTTPException as e:
            refused.append({"taskId": tid, "reason": _why(e)})
    if refused:
        await db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, {
            "message": f"{len(refused)} of {len(ids)} cannot be returned. Nothing was returned.", "refused": refused})
    for t, r in ok:
        _return(ctx, t, r, comment)
        await audit(db, ctx.partition, ctx.user, "RECORD_RETURN", "EsgActivityRecord", r.id, {"taskId": t.id, "comment": comment, "bulk": True})
    await db.commit()
    return {"ok": True, "returned": len(ok)}


@router.post("/review/{task_id}/approve")
async def approve(task_id: str, body: ReviewIn, ctx: EsgCtx = Depends(require_esg("ESG.CHECK")), db: AsyncSession = Depends(get_db)):
    t, r = await _reviewable(db, ctx, task_id)
    found = await _open_findings(db, ctx, r)
    blocks = [a for a in found if a.severity == BLOCK]
    if blocks and (problem := _override_problem(body)):
        await db.commit()  # keep the fresh scores
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, {
            "message": f"This value has {len(blocks)} blocking flag{'s' if len(blocks) > 1 else ''}. {problem}",
            "code": "JUSTIFICATION_REQUIRED", "flags": [_finding_out(a) for a in blocks]})
    just = (body.justification or "").strip() or None
    _approve(ctx, t, r, body.comment, found, body.reasonCode if blocks else None, just if blocks else None)
    await audit(db, ctx.partition, ctx.user, "RECORD_APPROVE", "EsgActivityRecord", r.id,
                {"taskId": t.id, "comment": body.comment, "overridden": [a.ruleCode for a in found],
                 "reasonCode": body.reasonCode if blocks else None, "justification": just if blocks else None})
    await db.commit()
    return {"ok": True, "status": t.status, "overridden": [a.ruleCode for a in found]}


@router.post("/review/{task_id}/return")
async def return_task(task_id: str, body: ReviewIn, ctx: EsgCtx = Depends(require_esg("ESG.CHECK")), db: AsyncSession = Depends(get_db)):
    if not (body.comment or "").strip():
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Say what needs to change when returning a value")
    t, r = await _reviewable(db, ctx, task_id)
    _return(ctx, t, r, body.comment)
    await audit(db, ctx.partition, ctx.user, "RECORD_RETURN", "EsgActivityRecord", r.id, {"taskId": t.id, "comment": body.comment})
    await db.commit()
    return {"ok": True, "status": t.status}


# ── direct ledger writes (function owners / API) ────────────────────────────
class RecordIn(BaseModel):
    plantId: str
    month: str
    metricCode: str
    value: float
    unit: str
    sourceType: str = Field("MANUAL", pattern="^(METER|BILL|MANUAL|IMPORT|API)$")
    sourceRef: str | None = None
    comment: str | None = None


@router.post("/records")
async def create_record(body: RecordIn, ctx: EsgCtx = Depends(require_esg("ESG.ENTER")), db: AsyncSession = Depends(get_db)):
    need_site(ctx, body.plantId)
    m = parse_month(body.month)
    period = await get_period(db, ctx.partition, m)
    assert_period_open(period)  # locked periods reject direct writes (423)
    meta = metric_meta(body.metricCode)
    try:
        conv = to_canonical(body.value, body.unit, meta["unit"])
    except UnitError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(e)) from e
    prev = (await db.execute(select(M.EsgActivityRecord).where(
        M.EsgActivityRecord.plantId == body.plantId, M.EsgActivityRecord.periodMonth == m,
        M.EsgActivityRecord.metricCode == body.metricCode, M.EsgActivityRecord.isCurrent.is_(True)))).scalar_one_or_none()
    rec = M.EsgActivityRecord(partition=ctx.partition, plantId=body.plantId, periodId=period.id, periodMonth=m, metricCode=body.metricCode,
                              value=body.value, unit=body.unit, normalisedValue=conv.value, normalisedUnit=conv.unit, conversionNote=conv.note,
                              sourceType=body.sourceType, sourceRef=body.sourceRef, makerId=ctx.user.id, status=M.REC_SUBMITTED,
                              comment=body.comment, version=(prev.version + 1) if prev else 1, supersedesId=prev.id if prev else None,
                              isCurrent=True, createdAt=_now(), submittedAt=_now())
    if prev:
        prev.isCurrent = False
        prev.status = M.REC_SUPERSEDED
    db.add(rec)
    await db.flush()
    # keep the plant task (if any) pointing at the current ledger row, so the
    # direct write still goes through checker review and close readiness
    task = (await db.execute(select(M.EsgDataTask).where(
        M.EsgDataTask.partition == ctx.partition, M.EsgDataTask.plantId == body.plantId, M.EsgDataTask.periodMonth == m,
        M.EsgDataTask.metricCode == body.metricCode))).scalar_one_or_none()
    if task is not None:
        task.currentRecordId, task.status = rec.id, M.TASK_SUBMITTED
        rec.taskId = task.id
    await db.flush()
    found = await quality.score_record(db, ctx.partition, rec) if ctx.flags.get("ff_anomaly") else []
    await audit(db, ctx.partition, ctx.user, "RECORD_CREATE", "EsgActivityRecord", rec.id, dict(body.model_dump(), flags=[x.rule for x in found]))
    await db.commit()
    return dict(rec_out(rec), flags=[x.as_dict() for x in found])


@router.patch("/records/{record_id}")
async def patch_record(record_id: str, ctx: EsgCtx = Depends(require_esg("ESG.ENTER")), db: AsyncSession = Depends(get_db)):
    r = await db.get(M.EsgActivityRecord, record_id)
    if r is None or r.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Record not found")
    assert_period_open(await get_period(db, ctx.partition, r.periodMonth))
    raise HTTPException(status.HTTP_405_METHOD_NOT_ALLOWED, "Ledger records are immutable — submit a correction instead.")


@router.get("/records")
async def list_records(month: str | None = None, plantId: str | None = None, metricCode: str | None = None, limit: int = 500,
                       ctx: EsgCtx = Depends(require_esg("ESG.READ")), db: AsyncSession = Depends(get_db)):
    q = select(M.EsgActivityRecord).where(M.EsgActivityRecord.partition == ctx.partition, M.EsgActivityRecord.isCurrent.is_(True))
    if month:
        q = q.where(M.EsgActivityRecord.periodMonth == parse_month(month))
    if plantId:
        need_site(ctx, plantId)
        q = q.where(M.EsgActivityRecord.plantId == plantId)
    elif not ctx.all_sites:
        q = q.where(M.EsgActivityRecord.plantId.in_(ctx.site_ids or ["-"]))
    if metricCode:
        q = q.where(M.EsgActivityRecord.metricCode == metricCode)
    rows = (await db.execute(q.order_by(M.EsgActivityRecord.periodMonth.desc()).limit(min(limit, 5000)))).scalars().all()
    sites = await site_map(db, ctx.partition)
    names = await user_names(db, {r.makerId for r in rows} | {r.checkerId for r in rows})
    return [rec_out(r, names, sites) for r in rows]


@router.get("/records/{record_id}")
async def record_detail(record_id: str, ctx: EsgCtx = Depends(require_esg(None)), db: AsyncSession = Depends(get_db)):
    r = await db.get(M.EsgActivityRecord, record_id)
    if r is None or r.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Record not found")
    period = await get_period(db, ctx.partition, r.periodMonth)
    if not ctx.has("ESG.READ"):
        if not (ctx.has("ESG.ASSURE") and period.status in (M.PERIOD_LOCKED, M.PERIOD_RESTATED)):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "This period is not locked yet")
    else:
        need_site(ctx, r.plantId)
    sites = await site_map(db, ctx.partition)
    chain, cur = [], r
    while cur is not None:
        chain.append(cur)
        cur = await db.get(M.EsgActivityRecord, cur.supersedesId) if cur.supersedesId else None
    later = (await db.execute(select(M.EsgActivityRecord).where(M.EsgActivityRecord.supersedesId == r.id))).scalars().all()
    names = await user_names(db, {x.makerId for x in chain + later} | {x.checkerId for x in chain + later})
    trail = (await db.execute(select(M.EsgAuditLog).where(M.EsgAuditLog.entityId.in_([x.id for x in chain]))
                              .order_by(M.EsgAuditLog.createdAt))).scalars().all()
    return {"record": rec_out(r, names, sites), "periodStatus": period.status,
            "versions": [rec_out(x, names, sites) for x in chain], "supersededBy": [rec_out(x, names, sites) for x in later],
            "evidence": await _evidence_out(db, r.evidenceIds or []),
            "audit": [{"action": a.action, "actor": a.actorLabel, "at": a.createdAt.isoformat(), "detail": a.detailJson, "hash": a.hash[:12]} for a in trail]}


# Files a browser shows by itself without running anything in the page (no HTML, no SVG).
VIEWABLE_TYPES = frozenset({"application/pdf", "image/png", "image/jpeg", "image/gif", "image/webp", "text/plain", "text/csv"})


async def _readable_evidence(db: AsyncSession, ctx: EsgCtx, evidence_id: str) -> M.EsgEvidence:
    """The file, if this caller may open it: an assessor only for locked periods, anyone else only for their sites."""
    e = await db.get(M.EsgEvidence, evidence_id)
    if e is None or e.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Evidence not found")
    linked = (await db.execute(select(M.EsgActivityRecord.periodMonth, M.EsgActivityRecord.plantId)
                               .join(M.EsgEvidenceLink, M.EsgEvidenceLink.recordId == M.EsgActivityRecord.id)
                               .where(M.EsgEvidenceLink.evidenceId == e.id))).all()
    if not ctx.has("ESG.READ"):
        locked = {p.periodMonth for p in (await db.execute(select(M.EsgReportingPeriod).where(
            M.EsgReportingPeriod.partition == ctx.partition, M.EsgReportingPeriod.status.in_([M.PERIOD_LOCKED, M.PERIOD_RESTATED])))).scalars()}
        if not ctx.has("ESG.ASSURE") or not linked or any(m not in locked for m, _ in linked):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Evidence for unlocked periods is not available")
    else:
        # the file's own site, else the sites of the entries it is attached to
        for plant in {e.plantId} if e.plantId else {p for _, p in linked}:
            need_site(ctx, plant)
    return e


async def _send_evidence(db: AsyncSession, ctx: EsgCtx, request: Request, e: M.EsgEvidence, action: str) -> Response:
    ip = client_ip(request)
    db.add(M.EsgEvidenceAccess(evidenceId=e.id, userId=ctx.user.id, actorLabel=ctx.user.email, action=action, ip=ip))
    await audit(db, ctx.partition, ctx.user, f"EVIDENCE_{action}", "EsgEvidence", e.id, {"ip": ip, "file": e.originalName})
    await db.commit()
    return Response(read_bytes(e.storageKey), media_type=e.mimeType,
                    headers={"Content-Disposition": f'inline; filename="{e.originalName}"', "X-Evidence-Sha256": e.sha256,
                             "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


@router.get("/evidence/{evidence_id}/download")
async def download_evidence(evidence_id: str, request: Request, ctx: EsgCtx = Depends(require_esg(None)), db: AsyncSession = Depends(get_db)):
    e = await _readable_evidence(db, ctx, evidence_id)
    if not ctx.has("ESG.READ") and not ctx.setting.assessorDownloads:
        raise HTTPException(status.HTTP_403_FORBIDDEN,
                            "Assessors can open evidence files here but not download them. The company can allow downloads in its settings.")
    return await _send_evidence(db, ctx, request, e, "DOWNLOAD")


@router.get("/evidence/{evidence_id}/view")
async def view_evidence(evidence_id: str, request: Request, ctx: EsgCtx = Depends(require_esg(None)), db: AsyncSession = Depends(get_db)):
    """Open a file in the browser (PDF, picture or text), logged like a download."""
    e = await _readable_evidence(db, ctx, evidence_id)
    if e.mimeType not in VIEWABLE_TYPES:
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "This type of file cannot be shown in the browser.")
    return await _send_evidence(db, ctx, request, e, "VIEW")


# ── F3: data quality + close readiness ──────────────────────────────────────
class DqRunIn(BaseModel):
    months: list[str] | None = None


@router.post("/dq/run")
async def dq_run(body: DqRunIn, ctx: EsgCtx = Depends(require_esg("ESG.CLOSE")), db: AsyncSession = Depends(get_db)):
    if body.months:
        months = [parse_month(m) for m in body.months]
    else:
        months = [p for (p,) in (await db.execute(select(M.EsgReportingPeriod.periodMonth).where(
            M.EsgReportingPeriod.partition == ctx.partition).order_by(M.EsgReportingPeriod.periodMonth.desc()).limit(13))).all()]
    sm = await site_map(db, ctx.partition)
    out = await run_dq(db, ctx.partition, months, {k: v["name"] for k, v in sm.items()})
    await audit(db, ctx.partition, ctx.user, "DQ_RUN", "EsgDataQualityIssue", None, out)
    await db.commit()
    return out


@router.get("/dq/rules")
async def dq_rules(ctx: EsgCtx = Depends(require_esg("ESG.READ"))):
    return [{"code": k, "severity": v[0], "title": v[1], "template": v[2]} for k, v in RULES.items()]


def _issue_out(i: M.EsgDataQualityIssue, sites: dict, names: dict) -> dict:
    return {"id": i.id, "ruleCode": i.ruleCode, "ruleTitle": RULES.get(i.ruleCode, (None, i.ruleCode))[1], "severity": i.severity,
            "plantId": i.plantId, "siteName": sites.get(i.plantId, {}).get("name") if i.plantId else None,
            "siteCode": sites.get(i.plantId, {}).get("code") if i.plantId else None,
            "periodMonth": i.periodMonth.isoformat() if i.periodMonth else None, "periodLabel": month_label(i.periodMonth),
            "metricCode": i.metricCode, "metricName": METRIC_BY_CODE.get(i.metricCode or "", {}).get("name"),
            "recordIds": i.recordIds or [], "message": i.message, "status": i.status, "resolutionType": i.resolutionType,
            "resolution": i.resolution, "resolvedBy": names.get(i.resolvedById), "resolvedAt": i.resolvedAt.isoformat() if i.resolvedAt else None,
            "detail": i.detailJson}


@router.get("/dq/issues")
async def dq_issues(month: str | None = None, fy: str | None = None, plantId: str | None = None, severity: str | None = None,
                    state: str | None = None, ctx: EsgCtx = Depends(require_esg("ESG.READ")), db: AsyncSession = Depends(get_db)):
    q = select(M.EsgDataQualityIssue).where(M.EsgDataQualityIssue.partition == ctx.partition)
    if month:
        q = q.where(M.EsgDataQualityIssue.periodMonth == parse_month(month))
    elif fy:
        start, end = fy_bounds(fy)
        q = q.where(M.EsgDataQualityIssue.periodMonth >= start, M.EsgDataQualityIssue.periodMonth <= end)
    if plantId:
        q = q.where(M.EsgDataQualityIssue.plantId == plantId)
    if severity:
        q = q.where(M.EsgDataQualityIssue.severity == severity)
    if state:
        q = q.where(M.EsgDataQualityIssue.status == state)
    rows = [i for i in (await db.execute(q)).scalars().all() if ctx.can_see_site(i.plantId)]
    order = {M.SEV_BLOCKER: 0, M.SEV_WARN: 1, M.SEV_INFO: 2}
    rows.sort(key=lambda i: (i.status != M.DQ_OPEN, order.get(i.severity, 3), i.periodMonth or date.min))
    sites = await site_map(db, ctx.partition)
    names = await user_names(db, {i.resolvedById for i in rows})
    return [_issue_out(i, sites, names) for i in rows]


@router.get("/dq/issues/{issue_id}")
async def dq_issue(issue_id: str, ctx: EsgCtx = Depends(require_esg("ESG.READ")), db: AsyncSession = Depends(get_db)):
    i = await db.get(M.EsgDataQualityIssue, issue_id)
    if i is None or i.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Issue not found")
    need_site(ctx, i.plantId)
    sites = await site_map(db, ctx.partition)
    recs = (await db.execute(select(M.EsgActivityRecord).where(M.EsgActivityRecord.id.in_([x for x in (i.recordIds or []) if x] or ["-"])))).scalars().all()
    names = await user_names(db, {r.makerId for r in recs} | {r.checkerId for r in recs} | {i.resolvedById})
    trail = []
    if i.plantId and i.metricCode:
        hist = (await db.execute(select(M.EsgActivityRecord).where(
            M.EsgActivityRecord.plantId == i.plantId, M.EsgActivityRecord.metricCode == i.metricCode,
            M.EsgActivityRecord.isCurrent.is_(True)).order_by(M.EsgActivityRecord.periodMonth.desc()).limit(13))).scalars().all()
        trail = [{"month": r.periodMonth.isoformat(), "label": month_label(r.periodMonth), "value": r.normalisedValue, "status": r.status} for r in reversed(hist)]
    period = await get_period(db, ctx.partition, i.periodMonth) if i.periodMonth else None
    ev_ids = [x for x in ((i.detailJson or {}).get("evidenceIds") or []) if isinstance(x, str)]
    return {"issue": _issue_out(i, sites, names), "records": [rec_out(r, names, sites) for r in recs], "trend": trail,
            "evidence": await _evidence_out(db, ev_ids),
            "periodStatus": period.status if period else None,
            "canCorrect": bool(period and period.status not in (M.PERIOD_LOCKED, M.PERIOD_RESTATED) and recs),
            "allowedUnits": allowed_units(METRIC_BY_CODE[i.metricCode]["unit"]) if i.metricCode in METRIC_BY_CODE else [],
            "canonicalUnit": METRIC_BY_CODE[i.metricCode]["unit"] if i.metricCode in METRIC_BY_CODE else None}


class ResolveIn(BaseModel):
    resolutionType: str = Field(pattern="^(CORRECTED|JUSTIFIED|ACCEPTED)$")
    note: str = Field(min_length=3)
    recordId: str | None = None
    value: float | None = None
    unit: str | None = None
    plantId: str | None = None  # for a missing value (completeness)
    unlinkEvidenceId: str | None = None


@router.post("/dq/issues/{issue_id}/resolve")
async def dq_resolve(issue_id: str, body: ResolveIn, ctx: EsgCtx = Depends(require_esg("ESG.CLOSE")), db: AsyncSession = Depends(get_db)):
    i = await db.get(M.EsgDataQualityIssue, issue_id)
    if i is None or i.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Issue not found")
    if i.status != M.DQ_OPEN:
        raise HTTPException(status.HTTP_409_CONFLICT, "This issue is already closed")
    if body.resolutionType == "CORRECTED":
        if not i.periodMonth:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "This issue has no single value to correct — justify or accept it.")
        period = await get_period(db, ctx.partition, i.periodMonth)
        assert_period_open(period)
        if body.unlinkEvidenceId:
            # duplicate evidence: detach the second copy from the record it was wrongly attached to
            e = await db.get(M.EsgEvidence, body.unlinkEvidenceId)
            if e is None or e.partition != ctx.partition:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "Evidence not found")
            e.deletedAt = _now()
            for link in (await db.execute(select(M.EsgEvidenceLink).where(M.EsgEvidenceLink.evidenceId == e.id))).scalars():
                r = await db.get(M.EsgActivityRecord, link.recordId)
                if r and r.evidenceIds:
                    r.evidenceIds = [x for x in r.evidenceIds if x != e.id]
                await db.delete(link)
        elif body.value is not None:
            old = await db.get(M.EsgActivityRecord, body.recordId) if body.recordId else None
            if old is not None and (old.partition != ctx.partition or not old.isCurrent or old.periodMonth != i.periodMonth):
                raise HTTPException(status.HTTP_409_CONFLICT, "That record is no longer current")
            if old is None and not i.metricCode:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Choose the record to correct")
            # a cross-metric issue (e.g. diesel vs DG hours) may correct either linked record — keep its own metric
            metric = old.metricCode if old else i.metricCode
            meta = metric_meta(metric)
            try:
                conv = to_canonical(body.value, body.unit or meta["unit"], meta["unit"])
            except UnitError as e:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(e)) from e
            plant = old.plantId if old else (body.plantId or i.plantId)
            need_site(ctx, plant)
            rec = M.EsgActivityRecord(
                partition=ctx.partition, plantId=plant, periodId=period.id, periodMonth=i.periodMonth, metricCode=metric,
                value=body.value, unit=body.unit or meta["unit"], normalisedValue=conv.value, normalisedUnit=conv.unit,
                conversionNote=conv.note, sourceType=old.sourceType if old else "MANUAL", sourceRef=old.sourceRef if old else None,
                makerId=ctx.user.id, checkerId=None, status=M.REC_SUBMITTED, evidenceIds=old.evidenceIds if old else None,
                comment=f"DQ correction ({i.ruleCode}): {body.note}", taskId=old.taskId if old else None,
                version=(old.version + 1) if old else 1, supersedesId=old.id if old else None, isCurrent=True,
                createdAt=_now(), submittedAt=_now())
            if old:
                old.isCurrent, old.status = False, M.REC_SUPERSEDED
            db.add(rec)
            await db.flush()
            task = (await db.execute(select(M.EsgDataTask).where(M.EsgDataTask.plantId == plant, M.EsgDataTask.periodMonth == i.periodMonth,
                                                                M.EsgDataTask.metricCode == metric))).scalar_one_or_none()
            if task:
                task.currentRecordId, task.status = rec.id, M.TASK_SUBMITTED
            await audit(db, ctx.partition, ctx.user, "DQ_CORRECTION", "EsgActivityRecord", rec.id,
                        {"issueId": i.id, "old": old.id if old else None, "value": body.value, "unit": body.unit})
        else:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Give the corrected value (or the duplicate file to detach)")
    i.status = M.DQ_RESOLVED if body.resolutionType == "CORRECTED" else M.DQ_ACCEPTED
    i.resolutionType, i.resolution, i.resolvedById, i.resolvedAt = body.resolutionType, body.note, ctx.user.id, _now()
    await audit(db, ctx.partition, ctx.user, "DQ_RESOLVE", "EsgDataQualityIssue", i.id, body.model_dump())
    await db.commit()
    return {"ok": True, "status": i.status}


# Monthly figures expected from a feed (not a contributor task), by site type.
@router.get("/close-readiness")
async def close_readiness(month: str | None = None, ctx: EsgCtx = Depends(require_esg("ESG.READ")), db: AsyncSession = Depends(get_db)):
    if month:
        period = await get_period(db, ctx.partition, parse_month(month))
    else:
        period = await close.default_month(db, ctx.partition)
        if period is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "No open period")
    return await close.readiness(db, ctx.partition, period, ctx.can_see_site)


# ── F4: calculation + lineage ───────────────────────────────────────────────
class CalcIn(BaseModel):
    fys: list[str] | None = None
    title: str | None = Field(None, min_length=3, max_length=160)
    kind: str = Field("FINAL", pattern="^(FINAL|RESTATEMENT)$")
    reason: str | None = Field(None, max_length=1000)


async def _all_fys(db, partition) -> list[str]:
    return sorted({p for (p,) in (await db.execute(select(M.EsgReportingPeriod.fy).where(M.EsgReportingPeriod.partition == partition))).all()})


@router.post("/calc/run")
async def calc_run(body: CalcIn, ctx: EsgCtx = Depends(require_esg("ESG.CALC")), db: AsyncSession = Depends(get_db)):
    fys = body.fys or await _all_fys(db, ctx.partition)
    reason = (body.reason or "").strip() or None
    if body.kind == "RESTATEMENT" and (reason is None or len(reason) < 10):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Say why this restatement is made, in at least 10 characters.")
    pending = await pending_changes(db, ctx.partition, fys)
    try:
        run, results, ih, oh = await run_calculation(db, ctx.partition, fys, ctx.user.id, kind=body.kind, title=body.title, reason=reason)
    except RestatementRequired as e:
        raise HTTPException(status.HTTP_409_CONFLICT, {"message": str(e), "restatementRequired": True, "fys": e.fys})
    detail = {"fys": fys, "outputsHash": oh, "kind": body.kind}
    if body.kind == "RESTATEMENT":
        detail |= {"reason": reason, "resolvedFlags": len(pending)}
    await audit(db, ctx.partition, ctx.user, "CALC_RESTATE" if body.kind == "RESTATEMENT" else "CALC_RUN", "EsgCalculationRun", run.id, detail,
                reason=reason)
    await db.commit()
    return {"runId": run.id, "kind": run.kind, "inputsHash": ih, "outputsHash": oh, "records": run.recordCount, "results": run.resultCount,
            "resolved": len(pending) if body.kind == "RESTATEMENT" else 0}


@router.get("/calc/pending")
async def calc_pending(ctx: EsgCtx = Depends(require_esg("ESG.READ")), db: AsyncSession = Depends(get_db)):
    """Published factor or GWP changes waiting for a restatement run."""
    rows = await pending_changes(db, ctx.partition)
    by: dict[tuple, dict] = {}
    for f in rows:
        g = by.setdefault((f.reason, f.refId), {"reason": f.reason, "refId": f.refId, "fys": set(), "results": 0, "since": f.createdAt})
        g["fys"].add(f.fy)
        g["results"] += 1
    changes = [{**g, "fys": sorted(g["fys"]), "since": g["since"].isoformat()} for g in sorted(by.values(), key=lambda g: g["since"])]
    return {"restatementRequired": bool(rows), "fys": sorted({f.fy for f in rows}), "results": len(rows), "changes": changes}


def _run_out(r: M.EsgCalculationRun, names: dict) -> dict:
    return {"id": r.id, "kind": r.kind, "createdAt": r.createdAt.isoformat(), "createdBy": names.get(r.createdById),
            "inputsHash": r.inputsHash, "outputsHash": r.outputsHash, "recordCount": r.recordCount, "resultCount": r.resultCount,
            "factorSetIds": r.factorSetIds, "title": r.title, "reason": r.reason, "engineVersion": r.engineVersion, "fys": (r.totalsJson or {}).get("fys")}


@router.get("/calc/runs")
async def calc_runs(ctx: EsgCtx = Depends(require_esg("ESG.READ")), db: AsyncSession = Depends(get_db)):
    runs = (await db.execute(select(M.EsgCalculationRun).where(M.EsgCalculationRun.partition == ctx.partition)
                             .order_by(M.EsgCalculationRun.createdAt.desc()).limit(50))).scalars().all()
    names = await user_names(db, {r.createdById for r in runs})
    return [_run_out(r, names) for r in runs]


@router.post("/calc/runs/{run_id}/verify")
async def calc_verify(run_id: str, ctx: EsgCtx = Depends(require_esg("ESG.READ")), db: AsyncSession = Depends(get_db)):
    """Run the engine again on the inputs this run used and compare the hashes."""
    r = await db.get(M.EsgCalculationRun, run_id)
    if r is None or r.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Run not found")
    out = await replay(db, r)
    await db.commit()
    return out


@router.get("/calc/results")
async def calc_results(fy: str | None = None, plantId: str | None = None, code: str | None = None, runId: str | None = None,
                       monthly: bool = False, ctx: EsgCtx = Depends(require_esg("ESG.READ")), db: AsyncSession = Depends(get_db)):
    run = await db.get(M.EsgCalculationRun, runId) if runId else await latest_run(db, ctx.partition)
    if run is None:
        return {"run": None, "items": []}
    q = select(M.EsgCalcResult).where(M.EsgCalcResult.runId == run.id)
    if fy:
        q = q.where(M.EsgCalcResult.fy == fy)
    if code:
        q = q.where(M.EsgCalcResult.resultCode == code)
    if plantId:
        need_site(ctx, plantId)
        q = q.where(M.EsgCalcResult.plantId == plantId)
    elif not monthly:
        q = q.where(M.EsgCalcResult.plantId.is_(None))
    if not monthly:
        q = q.where(M.EsgCalcResult.periodMonth.is_(None))
    rows = (await db.execute(q)).scalars().all()
    names = await user_names(db, {run.createdById})
    sites = await site_map(db, ctx.partition)
    return {"run": _run_out(run, names), "items": [{
        "id": x.id, "code": x.resultCode, "label": result_label(x.resultCode), "group": RESULTS.get(x.resultCode, ("", "", ""))[2],
        "fy": x.fy, "plantId": x.plantId, "siteName": sites.get(x.plantId, {}).get("name") if x.plantId else None,
        "month": x.periodMonth.isoformat() if x.periodMonth else None, "value": x.value, "unit": x.unit,
        "computable": x.computable, "note": x.note, "inputCount": len(x.inputRecordIds or [])} for x in rows]}


@router.get("/calc/results/{result_id}/lineage")
async def lineage(result_id: str, ctx: EsgCtx = Depends(require_esg(None)), db: AsyncSession = Depends(get_db)):
    x = await db.get(M.EsgCalcResult, result_id)
    if x is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Result not found")
    run = await db.get(M.EsgCalculationRun, x.runId)
    if run.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Result not found")
    if not ctx.has("ESG.READ") and not ctx.has("ESG.ASSURE"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Missing permission 'ESG.READ'")
    recs = (await db.execute(select(M.EsgActivityRecord).where(M.EsgActivityRecord.id.in_(x.inputRecordIds or ["-"])))).scalars().all()
    if ctx.has("ESG.ASSURE") and not ctx.has("ESG.READ"):
        per = (await db.execute(select(M.EsgReportingPeriod.periodMonth, M.EsgReportingPeriod.status, M.EsgReportingPeriod.fy).where(
            M.EsgReportingPeriod.partition == ctx.partition))).all()
        locked = {m for (m, st, _fy) in per if st in (M.PERIOD_LOCKED, M.PERIOD_RESTATED)}
        # the figure's own period must be locked too — even when no record feeds it
        if x.periodMonth is not None:
            scope_ok = x.periodMonth in locked
        else:
            fy_months = [m for (m, _st, fy) in per if fy == x.fy]
            scope_ok = len(fy_months) == 12 and all(m in locked for m in fy_months)
        if not scope_ok or any(r.periodMonth not in locked for r in recs):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "This figure includes unlocked periods and is not available to assessors")
    facs = (await db.execute(select(M.EmissionFactor, M.EmissionFactorSet).join(M.EmissionFactorSet, M.EmissionFactorSet.id == M.EmissionFactor.setId)
                             .where(M.EmissionFactor.id.in_(x.factorIds or ["-"])))).all()
    from ..scope3.service import lineage_extra

    extra = await lineage_extra(db, run, x)
    sites = await site_map(db, ctx.partition)
    names = await user_names(db, {r.makerId for r in recs} | {r.checkerId for r in recs})
    by_src: dict[str, int] = {}
    for r in recs:
        by_src[r.sourceType] = by_src.get(r.sourceType, 0) + 1
    return {"result": {"id": x.id, "code": x.resultCode, "label": result_label(x.resultCode), "fy": x.fy, "value": x.value, "unit": x.unit,
                       "computable": x.computable, "note": x.note, "formula": x.formula, "plantId": x.plantId,
                       "siteName": sites.get(x.plantId, {}).get("name") if x.plantId else "Entity total",
                       "month": x.periodMonth.isoformat() if x.periodMonth else None},
            "run": {"id": run.id, "createdAt": run.createdAt.isoformat(), "inputsHash": run.inputsHash, "outputsHash": run.outputsHash, "kind": run.kind,
                    "title": run.title, "reason": run.reason, "engineVersion": run.engineVersion},
            "sources": by_src,
            "records": sorted([rec_out(r, names, sites) for r in recs], key=lambda r: (r["periodMonth"], r["siteCode"] or "", r["metricCode"]))[:2000],
            "recordCount": len(recs),
            # SafeOps360 (WS6): the incidents behind the safety figures, each a link back to it
            "incidents": _incidents_of(recs, sites),
            "factors": [{"id": f.id, "factorCode": f.factorCode, "value": f.value, "unit": f.unit, "scope": f.scope, "citation": f.citation,
                         "set": {"id": s.id, "code": s.code, "version": s.version, "name": s.name, "effectiveFrom": s.effectiveFrom.isoformat(),
                                 "effectiveTo": s.effectiveTo.isoformat() if s.effectiveTo else None}} for f, s in facs],
            **extra}


def _incidents_of(recs: list[M.EsgActivityRecord], sites: dict) -> list[dict]:
    seen: dict[str, dict] = {}
    for r in recs:
        for i in (r.sourceDetailJson or {}).get("incidents") or []:
            d = seen.setdefault(i["ref"], {**i, "site": sites.get(r.plantId, {}).get("code"), "month": r.periodMonth.isoformat(),
                                           "recordIds": [], "metrics": []})
            d["recordIds"].append(r.id)
            if r.metricCode not in d["metrics"]:
                d["metrics"].append(r.metricCode)
    return sorted(seen.values(), key=lambda d: (d["month"], d["ref"]))[:500]


# ── F5: restatement ─────────────────────────────────────────────────────────
class RestateIn(BaseModel):
    recordId: str
    newValue: float
    newUnit: str
    reason: str = Field(min_length=10)
    approverId: str


def _restatement_out(x: M.EsgRestatement, names: dict, sites: dict) -> dict:
    return {"id": x.id, "periodMonth": x.periodMonth.isoformat(), "periodLabel": month_label(x.periodMonth), "plantId": x.plantId,
            "siteName": sites.get(x.plantId, {}).get("name"), "metricCode": x.metricCode, "metricName": METRIC_BY_CODE.get(x.metricCode, {}).get("name"),
            "oldRecordId": x.oldRecordId, "newRecordId": x.newRecordId, "newValue": x.newValue, "newUnit": x.newUnit, "reason": x.reason,
            "requestedBy": names.get(x.requestedById), "requestedById": x.requestedById, "approver": names.get(x.approverId), "approverId": x.approverId,
            "status": x.status, "decidedAt": x.decidedAt.isoformat() if x.decidedAt else None, "decisionNote": x.decisionNote,
            "diff": x.diffJson, "createdAt": x.createdAt.isoformat() if x.createdAt else None,
            # None: anyone who may approve restatements, other than the requester (a request from a feed)
            "anyApprover": x.approverId is None, "origin": x.origin, "groupKey": x.groupKey, "sourceDetail": x.sourceDetailJson}


def _may_decide(x: M.EsgRestatement, ctx: EsgCtx) -> str | None:
    if x.approverId is not None and x.approverId != ctx.user.id:
        return "Only the named approver can decide this restatement"
    if x.requestedById == ctx.user.id:
        return "The requester cannot decide their own restatement"
    return None


@router.get("/restatements")
async def restatements(ctx: EsgCtx = Depends(require_esg("ESG.READ")), db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(M.EsgRestatement).where(M.EsgRestatement.partition == ctx.partition)
                             .order_by(M.EsgRestatement.createdAt.desc()))).scalars().all()
    names = await user_names(db, {r.requestedById for r in rows} | {r.approverId for r in rows})
    sites = await site_map(db, ctx.partition)
    return [_restatement_out(r, names, sites) for r in rows]


@router.get("/restatements/approvers")
async def restatement_approvers(ctx: EsgCtx = Depends(require_esg("ESG.RESTATE_REQUEST")), db: AsyncSession = Depends(get_db)):
    from app.services.permissions import has_permission

    users = (await db.execute(select(User).where(User.isActive.is_(True), User.id.in_(await tenant_user_ids(db, ctx.partition)))
                              .order_by(User.name))).scalars().all()
    out = []
    for u in users:
        if u.id != ctx.user.id and await has_permission(db, u.id, "ESG.RESTATE_APPROVE"):
            out.append({"id": u.id, "name": u.name, "email": u.email})
    return out


@router.get("/restatements/{rid}")
async def restatement(rid: str, ctx: EsgCtx = Depends(require_esg("ESG.READ")), db: AsyncSession = Depends(get_db)):
    x = await db.get(M.EsgRestatement, rid)
    if x is None or x.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Restatement not found")
    names = await user_names(db, {x.requestedById, x.approverId})
    sites = await site_map(db, ctx.partition)
    old = await db.get(M.EsgActivityRecord, x.oldRecordId)
    new = await db.get(M.EsgActivityRecord, x.newRecordId) if x.newRecordId else None
    trail = (await db.execute(select(M.EsgAuditLog).where(M.EsgAuditLog.entityId == x.id).order_by(M.EsgAuditLog.createdAt))).scalars().all()
    return {**_restatement_out(x, names, sites), "oldRecord": rec_out(old, names, sites), "newRecord": rec_out(new, names, sites) if new else None,
            "audit": [{"action": a.action, "actor": a.actorLabel, "at": a.createdAt.isoformat(), "hash": a.hash[:12]} for a in trail]}


@router.post("/restatements")
async def request_restatement(body: RestateIn, ctx: EsgCtx = Depends(require_esg("ESG.RESTATE_REQUEST")), db: AsyncSession = Depends(get_db)):
    r = await db.get(M.EsgActivityRecord, body.recordId)
    if r is None or r.partition != ctx.partition or not r.isCurrent:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Current record not found")
    period = await get_period(db, ctx.partition, r.periodMonth)
    if period.status not in (M.PERIOD_LOCKED, M.PERIOD_RESTATED):
        raise HTTPException(status.HTTP_409_CONFLICT, "Only locked periods are restated; correct an open period directly.")
    if body.approverId == ctx.user.id:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Choose an approver other than yourself")
    from app.services.permissions import has_permission

    if body.approverId not in await tenant_user_ids(db, ctx.partition) or not await has_permission(db, body.approverId, "ESG.RESTATE_APPROVE"):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "The chosen approver cannot approve restatements")
    meta = metric_meta(r.metricCode)
    try:
        to_canonical(body.newValue, body.newUnit, meta["unit"])
    except UnitError as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(e)) from e
    x = M.EsgRestatement(partition=ctx.partition, periodId=period.id, periodMonth=r.periodMonth, plantId=r.plantId, metricCode=r.metricCode,
                         oldRecordId=r.id, newValue=body.newValue, newUnit=body.newUnit, reason=body.reason, requestedById=ctx.user.id,
                         approverId=body.approverId, status="REQUESTED")
    db.add(x)
    await db.flush()
    await audit(db, ctx.partition, ctx.user, "RESTATEMENT_REQUEST", "EsgRestatement", x.id, body.model_dump())
    await db.commit()
    return {"id": x.id, "status": x.status}


class DecisionIn(BaseModel):
    note: str | None = None


@router.post("/restatements/{rid}/approve")
async def approve_restatement(rid: str, body: DecisionIn, ctx: EsgCtx = Depends(require_esg("ESG.RESTATE_APPROVE")), db: AsyncSession = Depends(get_db)):
    x = await db.get(M.EsgRestatement, rid)
    if x is None or x.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Restatement not found")
    if x.status != "REQUESTED":
        raise HTTPException(status.HTTP_409_CONFLICT, f"Restatement is already {x.status.lower()}")
    if why := _may_decide(x, ctx):
        raise HTTPException(status.HTTP_403_FORBIDDEN, why)
    for r in await group_of(db, ctx.partition, x):
        if why := _may_decide(r, ctx):
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"{why} (a figure requested with this one)")
        old = await db.get(M.EsgActivityRecord, r.oldRecordId)
        if not old.isCurrent:
            raise HTTPException(status.HTTP_409_CONFLICT, "The record has changed since this request")
    out = await carry_out(db, ctx.partition, x, ctx.user, body.note)
    await db.commit()
    return {"ok": True, **out}


@router.post("/restatements/{rid}/reject")
async def reject_restatement(rid: str, body: DecisionIn, ctx: EsgCtx = Depends(require_esg("ESG.RESTATE_APPROVE")), db: AsyncSession = Depends(get_db)):
    x = await db.get(M.EsgRestatement, rid)
    if x is None or x.partition != ctx.partition or x.status != "REQUESTED":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Open restatement not found")
    if why := _may_decide(x, ctx):
        raise HTTPException(status.HTTP_403_FORBIDDEN, why)
    rejected = await reject_restatements(db, ctx.partition, x, ctx.user, body.note)
    await db.commit()
    return {"ok": True, "rejected": rejected}


# ── F6: factor library ──────────────────────────────────────────────────────
def _set_out(s: M.EmissionFactorSet, names: dict, n: int | None = None) -> dict:
    return {"id": s.id, "code": s.code, "version": s.version, "name": s.name, "source": s.source, "status": s.status,
            "effectiveFrom": s.effectiveFrom.isoformat(), "effectiveTo": s.effectiveTo.isoformat() if s.effectiveTo else None,
            "publishedBy": names.get(s.publishedById), "publishedById": s.publishedById, "publishedAt": s.publishedAt.isoformat() if s.publishedAt else None,
            "supersedesId": s.supersedesId, "notes": s.notes, "approvalReason": s.approvalReason, "factorCount": n,
            "createdAt": s.createdAt.isoformat() if s.createdAt else None}


@router.get("/factors/sets")
async def factor_sets(ctx: EsgCtx = Depends(require_esg("ESG.READ")), db: AsyncSession = Depends(get_db)):
    sets = (await db.execute(select(M.EmissionFactorSet).where(M.EmissionFactorSet.partition == ctx.partition)
                             .order_by(M.EmissionFactorSet.version.desc()))).scalars().all()
    counts = dict((await db.execute(select(M.EmissionFactor.setId, func.count()).group_by(M.EmissionFactor.setId))).all())
    names = await user_names(db, {s.publishedById for s in sets})
    return [_set_out(s, names, counts.get(s.id, 0)) for s in sets]


@router.get("/factors/sets/{set_id}")
async def factor_set(set_id: str, ctx: EsgCtx = Depends(require_esg("ESG.READ")), db: AsyncSession = Depends(get_db)):
    s = await db.get(M.EmissionFactorSet, set_id)
    if s is None or s.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Factor set not found")
    rows = (await db.execute(select(M.EmissionFactor).where(M.EmissionFactor.setId == s.id).order_by(M.EmissionFactor.scope, M.EmissionFactor.factorCode))).scalars().all()
    base = {}
    if s.supersedesId:
        base = {f.factorCode: f.value for f in (await db.execute(select(M.EmissionFactor).where(M.EmissionFactor.setId == s.supersedesId))).scalars()}
    names = await user_names(db, {s.publishedById})
    return {**_set_out(s, names, len(rows)), "factors": [{
        "id": f.id, "factorCode": f.factorCode, "activityMetricCode": f.activityMetricCode, "scope": f.scope, "value": f.value, "unit": f.unit,
        "citation": f.citation, "scope3Category": f.scope3Category, "previousValue": base.get(f.factorCode),
        "changed": f.factorCode in base and base[f.factorCode] != f.value} for f in rows]}


class FactorChange(BaseModel):
    factorCode: str
    value: float
    citation: str | None = None


class DraftSetIn(BaseModel):
    baseSetId: str
    name: str = Field(min_length=3)
    effectiveFrom: date
    notes: str | None = None
    changes: list[FactorChange] = Field(min_length=1)


@router.post("/factors/sets")
async def draft_set(body: DraftSetIn, ctx: EsgCtx = Depends(require_esg("ESG.FACTOR_MANAGE")), db: AsyncSession = Depends(get_db)):
    base = await db.get(M.EmissionFactorSet, body.baseSetId)
    if base is None or base.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Base set not found")
    ver = (await db.execute(select(func.max(M.EmissionFactorSet.version)).where(
        M.EmissionFactorSet.partition == ctx.partition, M.EmissionFactorSet.code == base.code))).scalar_one() + 1
    s = M.EmissionFactorSet(partition=ctx.partition, code=base.code, version=ver, name=body.name, source=base.source,
                            effectiveFrom=body.effectiveFrom, status=M.FACTOR_DRAFT, supersedesId=base.id,
                            notes=body.notes, publishedById=ctx.user.id)
    db.add(s)
    await db.flush()
    changes = {c.factorCode: c for c in body.changes}
    rows = (await db.execute(select(M.EmissionFactor).where(M.EmissionFactor.setId == base.id))).scalars().all()
    unknown = set(changes) - {f.factorCode for f in rows}
    if unknown:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"Unknown factor codes: {', '.join(sorted(unknown))}")
    for f in rows:
        c = changes.get(f.factorCode)
        db.add(M.EmissionFactor(setId=s.id, factorCode=f.factorCode, activityMetricCode=f.activityMetricCode, scope=f.scope,
                                value=c.value if c else f.value, unit=f.unit, gas=f.gas,
                                citation=(c.citation if c and c.citation else f.citation), scope3Category=f.scope3Category))
    await audit(db, ctx.partition, ctx.user, "FACTOR_SET_DRAFT", "EmissionFactorSet", s.id, body.model_dump(mode="json"))
    await db.commit()
    return {"id": s.id, "version": s.version, "status": s.status}


@router.delete("/factors/sets/{set_id}")
async def discard_draft(set_id: str, ctx: EsgCtx = Depends(require_esg("ESG.FACTOR_MANAGE")), db: AsyncSession = Depends(get_db)):
    """Discard an unpublished draft. Published / superseded sets are never deleted."""
    s = await db.get(M.EmissionFactorSet, set_id)
    if s is None or s.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Factor set not found")
    if s.status != M.FACTOR_DRAFT:
        raise HTTPException(status.HTTP_409_CONFLICT, "Only a draft set can be discarded")
    for f in (await db.execute(select(M.EmissionFactor).where(M.EmissionFactor.setId == s.id))).scalars():
        await db.delete(f)
    await db.flush()
    await audit(db, ctx.partition, ctx.user, "FACTOR_SET_DISCARD", "EmissionFactorSet", s.id, {"code": s.code, "version": s.version, "name": s.name})
    await db.delete(s)
    await db.commit()
    return {"ok": True}


async def _draft_fset(db, s: M.EmissionFactorSet) -> FSet:
    rows = (await db.execute(select(M.EmissionFactor).where(M.EmissionFactor.setId == s.id))).scalars().all()
    return FSet(s.id, s.code, s.version, s.effectiveFrom, None, {r.factorCode: (r.id, r.value) for r in rows})


@router.get("/factors/sets/{set_id}/preview")
async def preview_set(set_id: str, ctx: EsgCtx = Depends(require_esg("ESG.READ")), db: AsyncSession = Depends(get_db)):
    s = await db.get(M.EmissionFactorSet, set_id)
    if s is None or s.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Factor set not found")
    if s.status != M.FACTOR_DRAFT:
        raise HTTPException(status.HTTP_409_CONFLICT, "Only a draft set can be previewed")
    fys = sorted({f for f in await _all_fys(db, ctx.partition) if f >= fy_of(s.effectiveFrom)})
    _, before, _, _ = await run_calculation(db, ctx.partition, fys, ctx.user.id, persist=False)
    _, after, _, _ = await run_calculation(db, ctx.partition, fys, ctx.user.id, draft_set=await _draft_fset(db, s), persist=False)
    diff = diff_totals(before, after)
    from ..frameworks import _D

    affected = sorted({f"{fw} {code}" for d in diff for (fw, code, _t, *_r) in _D if any(rc == d["resultCode"] for rc, _c in _r[5])})
    return {"setId": s.id, "effectiveFrom": s.effectiveFrom.isoformat(), "fys": fys, "diff": diff, "affectedDisclosures": affected}


class ApproveSetIn(BaseModel):
    reason: str | None = None


@router.post("/factors/sets/{set_id}/approve")
async def approve_set(set_id: str, body: ApproveSetIn | None = None, ctx: EsgCtx = Depends(require_esg("ESG.FACTOR_APPROVE")),
                      db: AsyncSession = Depends(get_db)):
    """Publish a draft set. A reason is required: the figures it moves are flagged for a restatement, and the
    reason goes with them (set, audit trail, flags) so a reader of the restated year can see why."""
    s = await db.get(M.EmissionFactorSet, set_id)
    if s is None or s.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Factor set not found")
    if s.status != M.FACTOR_DRAFT:
        raise HTTPException(status.HTTP_409_CONFLICT, "Only a draft set can be approved")
    if s.publishedById == ctx.user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "The person who drafted this set cannot also approve it")
    reason = ((body.reason if body else None) or "").strip()
    if len(reason) < 10:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            "Give the reason for this factor version (at least 10 characters), for example the publication it comes from. "
                            "It is shown with every figure the change moves.")
    fys = sorted({f for f in await _all_fys(db, ctx.partition) if f >= fy_of(s.effectiveFrom)})
    _, before, _, _ = await run_calculation(db, ctx.partition, fys, ctx.user.id, persist=False)
    published = (await db.execute(select(M.EmissionFactorSet).where(M.EmissionFactorSet.partition == ctx.partition,
                                                                    M.EmissionFactorSet.code == s.code,
                                                                    M.EmissionFactorSet.status == M.FACTOR_PUBLISHED))).scalars().all()
    for p in published:  # supersede, never mutate factor rows
        if p.effectiveFrom >= s.effectiveFrom:
            p.status = M.FACTOR_SUPERSEDED
        elif p.effectiveTo is None or p.effectiveTo > s.effectiveFrom:
            p.effectiveTo = s.effectiveFrom
    s.status, s.publishedAt, s.publishedById, s.approvalReason = M.FACTOR_PUBLISHED, _now(), ctx.user.id, reason
    await db.flush()
    # No run here: a published factor never changes a final run silently. The figures it moves
    # are flagged and wait for a restatement run, which the calculations page asks for.
    _, after, _, _ = await run_calculation(db, ctx.partition, fys, ctx.user.id, persist=False)
    diff = diff_totals(before, [a for a in after if a.fy in fys])
    for d in diff:
        db.add(M.EsgDisclosureFlag(partition=ctx.partition, fy=d["fy"], resultCode=d["resultCode"], reason="FACTOR_CHANGE", refId=s.id,
                                   beforeValue=d["before"], afterValue=d["after"]))
    locked = (await db.execute(select(M.EsgReportingPeriod.periodMonth).where(
        M.EsgReportingPeriod.partition == ctx.partition, M.EsgReportingPeriod.periodMonth >= s.effectiveFrom,
        M.EsgReportingPeriod.status.in_([M.PERIOD_LOCKED, M.PERIOD_RESTATED])))).scalars().all()
    await audit(db, ctx.partition, ctx.user, "FACTOR_SET_PUBLISH", "EmissionFactorSet", s.id,
                {"changed": len(diff), "fys": sorted({d["fy"] for d in diff}), "restatementRequired": bool(diff), "reason": reason,
                 "lockedMonthsAffected": len(locked)})
    sm = await site_map(db, ctx.partition)
    await run_dq(db, ctx.partition, [s.effectiveFrom], {k: v["name"] for k, v in sm.items()})
    await db.commit()
    return {"ok": True, "recalculated": 0, "changed": len(diff), "restatementRequired": bool(diff), "diff": diff, "reason": reason,
            "lockedMonthsAffected": len(locked)}


@router.get("/flags")
async def disclosure_flags(fy: str | None = None, ctx: EsgCtx = Depends(require_esg("ESG.READ")), db: AsyncSession = Depends(get_db)):
    q = select(M.EsgDisclosureFlag).where(M.EsgDisclosureFlag.partition == ctx.partition)
    if fy:
        q = q.where(M.EsgDisclosureFlag.fy == fy)
    rows = (await db.execute(q.order_by(M.EsgDisclosureFlag.createdAt.desc()))).scalars().all()
    return [{"id": f.id, "fy": f.fy, "resultCode": f.resultCode, "label": result_label(f.resultCode), "reason": f.reason, "refId": f.refId,
             "before": f.beforeValue, "after": f.afterValue, "createdAt": f.createdAt.isoformat(),
             "resolvedAt": f.resolvedAt.isoformat() if f.resolvedAt else None, "resolvedRunId": f.resolvedRunId} for f in rows]


@router.get("/audit")
async def audit_log(entityId: str | None = None, limit: int = 200, ctx: EsgCtx = Depends(require_esg("ESG.READ")), db: AsyncSession = Depends(get_db)):
    # An audit row names no site, and many rows are company-wide (settings, locks, engagements), so a site
    # filter could never be complete: the whole trail is for people who cover every site. Someone at a site
    # reads a value's own history on the value (GET /records/{id}), which checks the site.
    if not ctx.all_sites and not set(await site_map(db, ctx.partition)) <= set(ctx.site_ids):
        raise HTTPException(status.HTTP_403_FORBIDDEN,
                            "The company audit trail is open to people who cover every site. A value's history is on the value's page.")
    q = select(M.EsgAuditLog).where(M.EsgAuditLog.partition == ctx.partition)
    if entityId:
        q = q.where(M.EsgAuditLog.entityId == entityId)
    rows = (await db.execute(q.order_by(M.EsgAuditLog.createdAt.desc()).limit(min(limit, 1000)))).scalars().all()
    return [{"id": a.id, "action": a.action, "entity": a.entity, "entityId": a.entityId, "actor": a.actorLabel,
             "at": a.createdAt.isoformat(), "detail": a.detailJson, "hash": a.hash, "prevHash": a.prevHash} for a in rows]


@router.get("/fys")
async def fys(ctx: EsgCtx = Depends(require_esg(None)), db: AsyncSession = Depends(get_db)):
    all_ = await _all_fys(db, ctx.partition)
    locked = dict((await db.execute(select(M.EsgReportingPeriod.fy, func.count()).where(
        M.EsgReportingPeriod.partition == ctx.partition, M.EsgReportingPeriod.status.in_([M.PERIOD_LOCKED, M.PERIOD_RESTATED]))
        .group_by(M.EsgReportingPeriod.fy))).all())
    total = dict((await db.execute(select(M.EsgReportingPeriod.fy, func.count()).where(M.EsgReportingPeriod.partition == ctx.partition)
                                   .group_by(M.EsgReportingPeriod.fy))).all())
    return [{"fy": f, "months": total.get(f, 0), "lockedMonths": locked.get(f, 0), "complete": total.get(f, 0) == 12 and locked.get(f, 0) == 12} for f in all_]
