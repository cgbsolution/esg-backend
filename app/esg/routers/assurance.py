"""ESG assurance API — F15 assessor workspace, F16 copilot, F17 peer
benchmarking, F18 legacy migration.

Assessor rule (F15): a caller holding only ``ESG.ASSURE`` never sees a figure,
record or file from a period that is not LOCKED / RESTATED. Every assessor
endpoint here checks (a) the caller is named on an ACTIVE engagement and
(b) all 12 months of the engagement FY are locked.

Copilot rule (F16): AI never computes a number. The server picks the facts
(calculated results of a fully locked FY), numbers them R1..Rn and the provider
may only cite them; citations to anything else are stripped. With no matching
facts the answer is a refusal. Every endpoint is 403 while aiEnabled is false.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import uuid
from collections import Counter, defaultdict
from datetime import date, datetime, timezone

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import get_db
from app.models.user import Permission, RolePermission, User, UserRole

from .. import models as M
from ..access import EsgCtx, audit, fy_bounds, fy_of, require_esg
from ..ai.client import AiError, drafting
from ..ai_provider import Fact, get_provider, validate_citations
from ..assurance_counts import query_counts
from ..calc import RestatementRequired, run_calculation
from ..catalog import METRIC_BY_CODE, METRICS, RESULTS
from ..common import result_label, site_map, user_names
from ..frameworks import NARRATIVE_SLOTS
from ..formatting import noun
from ..common import APPROVAL_REASONS
from ..tenancy import tenant_user_ids
from ..units import UnitError, allowed_units, to_canonical
from ..xbrl import _element_map, element_name
from .reporting import _fy_locked, brsr_core

router = APIRouter(prefix="/api/esg", tags=["esg-assurance"])
UTC = timezone.utc


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(d: datetime | date | None) -> str | None:
    return d.isoformat() if d else None


async def _all_fys(db: AsyncSession, partition: str) -> list[str]:
    return sorted({f for (f,) in (await db.execute(select(M.EsgReportingPeriod.fy).where(M.EsgReportingPeriod.partition == partition))).all()})


async def _locked_fys(db: AsyncSession, partition: str) -> list[str]:
    rows = (await db.execute(select(M.EsgReportingPeriod.fy, func.count()).where(
        M.EsgReportingPeriod.partition == partition, M.EsgReportingPeriod.status.in_([M.PERIOD_LOCKED, M.PERIOD_RESTATED]))
        .group_by(M.EsgReportingPeriod.fy))).all()
    return sorted(f for f, c in rows if c == 12)


async def _run_for_fy(db: AsyncSession, partition: str, fy: str) -> M.EsgCalculationRun | None:
    """Latest FINAL/RESTATEMENT run that actually covers ``fy`` (a manual run may
    cover a single FY, so the newest run is not always the one to read)."""
    runs = (await db.execute(select(M.EsgCalculationRun).where(
        M.EsgCalculationRun.partition == partition, M.EsgCalculationRun.kind.in_(["FINAL", "RESTATEMENT"]))
        .order_by(M.EsgCalculationRun.createdAt.desc()).limit(50))).scalars().all()
    for r in runs:
        fys = (r.totalsJson or {}).get("fys")
        if (fy in fys) if fys else (r.fyFrom <= fy_bounds(fy)[0] <= r.fyTo):
            return r
    return None


async def _fy_totals(db: AsyncSession, partition: str, fys: list[str], codes: list[str] | None = None) -> dict[tuple[str, str], M.EsgCalcResult]:
    """Entity-level FY totals, each FY read from the latest run covering it."""
    out: dict[tuple[str, str], M.EsgCalcResult] = {}
    for fy in fys:
        run = await _run_for_fy(db, partition, fy)
        if run is None:
            continue
        q = select(M.EsgCalcResult).where(M.EsgCalcResult.runId == run.id, M.EsgCalcResult.plantId.is_(None),
                                          M.EsgCalcResult.periodMonth.is_(None), M.EsgCalcResult.fy == fy)
        if codes is not None:
            q = q.where(M.EsgCalcResult.resultCode.in_(codes or ["-"]))
        out.update({(r.fy, r.resultCode): r for r in (await db.execute(q)).scalars()})
    return out


FY_RE = re.compile(r"^FY \d{4}-\d{2}$")


# ═══════════════════════════════════════════════════════════════════════════
# F15 — assessor engagements and queries
# ═══════════════════════════════════════════════════════════════════════════
async def _assessor_candidates(db: AsyncSession, partition: str) -> list[User]:
    ids = {u for (u,) in (await db.execute(
        select(UserRole.userId).join(RolePermission, RolePermission.roleId == UserRole.roleId)
        .join(Permission, Permission.id == RolePermission.permissionId).where(Permission.code == "ESG.ASSURE")
    )).all()} & await tenant_user_ids(db, partition)
    if not ids:
        return []
    return list((await db.execute(select(User).where(User.id.in_(ids)).order_by(User.name))).scalars())


def _user_brief(u: User) -> dict:
    return {"id": u.id, "name": u.name, "email": u.email}


# BRSR Core may be assured (reasonable or limited) or assessed; the engagement says which.
LEVELS = {"REASONABLE": "Reasonable assurance", "LIMITED": "Limited assurance", "ASSESSMENT": "Assessment"}
LEVEL_PATTERN = "^(" + "|".join(LEVELS) + ")$"


async def _engagement_out(db: AsyncSession, e: M.AssessorEngagement, locked: list[str], counts: dict | None = None) -> dict:
    """``counts`` comes from assurance_counts.query_counts, the one place queries are counted."""
    ids = list(e.assessorUserIds or [])
    users = {u.id: u for u in (await db.execute(select(User).where(User.id.in_(ids or ["-"])))).scalars()} if ids else {}
    creator = await user_names(db, {e.createdById})
    return {"id": e.id, "name": e.name, "firmName": e.firmName, "assuranceLevel": e.assuranceLevel,
            "assuranceLevelLabel": LEVELS.get(e.assuranceLevel, e.assuranceLevel), "fy": e.fy,
            "fyLocked": e.fy in locked, "status": e.status,
            "assessors": [_user_brief(users[i]) for i in ids if i in users],
            "createdBy": creator.get(e.createdById), "createdAt": _iso(e.createdAt),
            "queryCounts": counts or {"OPEN": 0, "ANSWERED": 0, "CLOSED": 0}}


async def _current_result_ids(db: AsyncSession, partition: str, pairs: set[tuple[str, str]]) -> dict[tuple[str, str], str]:
    if not pairs:
        return {}
    res = await _fy_totals(db, partition, sorted({p[0] for p in pairs}), sorted({p[1] for p in pairs}))
    return {k: r.id for k, r in res.items()}


async def _query_out_many(db: AsyncSession, partition: str, rows: list[M.AssessorQuery]) -> list[dict]:
    names = await user_names(db, {q.raisedById for q in rows})
    engs = {e.id: e for e in (await db.execute(select(M.AssessorEngagement).where(
        M.AssessorEngagement.id.in_([q.engagementId for q in rows] or ["-"])))).scalars()}
    rid = await _current_result_ids(db, partition, {(q.fy, q.resultCode) for q in rows})
    out = []
    for q in rows:
        thread = list(q.threadJson or [])
        out.append({"id": q.id, "engagementId": q.engagementId, "engagementName": engs[q.engagementId].name if q.engagementId in engs else None,
                    "resultCode": q.resultCode, "label": result_label(q.resultCode), "unit": RESULTS.get(q.resultCode, ("", ""))[1],
                    "fy": q.fy, "resultId": rid.get((q.fy, q.resultCode)), "question": q.question, "status": q.status,
                    "raisedById": q.raisedById, "raisedBy": names.get(q.raisedById), "createdAt": _iso(q.createdAt),
                    "updatedAt": _iso(q.updatedAt), "thread": thread,
                    "lastAnswer": next((t for t in reversed(thread) if t.get("side") == "INTERNAL" and t.get("kind") != "CLOSE"), None)})
    return out


def _entry(user: User, side: str, text: str, kind: str = "MESSAGE") -> dict:
    return {"id": uuid.uuid4().hex, "authorId": user.id, "authorName": user.name, "side": side, "kind": kind,
            "text": text, "at": _now().isoformat()}


# ── internal (ESG.ASSURANCE_MANAGE) ─────────────────────────────────────────
class EngagementIn(BaseModel):
    name: str = Field(min_length=3, max_length=200)
    firmName: str = Field(min_length=2, max_length=200)
    assuranceLevel: str = Field("REASONABLE", pattern=LEVEL_PATTERN)
    fy: str = Field(pattern=r"^FY \d{4}-\d{2}$")
    assessorUserIds: list[str] = Field(min_length=1)


class EngagementPatch(BaseModel):
    status: str | None = Field(None, pattern="^(ACTIVE|CLOSED)$")
    assuranceLevel: str | None = Field(None, pattern=LEVEL_PATTERN)


class TextIn(BaseModel):
    text: str = Field(min_length=1, max_length=4000)


class CloseIn(BaseModel):
    note: str | None = Field(None, max_length=2000)


MANAGE = require_esg("ESG.ASSURANCE_MANAGE", "ESG_ASSURANCE")
ASSURE = require_esg("ESG.ASSURE", "ESG_ASSURANCE")


@router.get("/assurance/assessors")
async def assessor_candidates(ctx: EsgCtx = Depends(MANAGE), db: AsyncSession = Depends(get_db)):
    """Users who hold ESG.ASSURE — the people an engagement can name."""
    return [_user_brief(u) | {"firm": (u.email or "").split("@")[-1]} for u in await _assessor_candidates(db, ctx.partition)]


@router.get("/assurance/engagements")
async def list_engagements(ctx: EsgCtx = Depends(MANAGE), db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(M.AssessorEngagement).where(M.AssessorEngagement.partition == ctx.partition)
                             .order_by(M.AssessorEngagement.createdAt.desc()))).scalars().all()
    rows = sorted(rows, key=lambda e: e.status != "ACTIVE")  # active first, newest first within
    locked = await _locked_fys(db, ctx.partition)
    counts = await query_counts(db, ctx.partition)
    return [await _engagement_out(db, e, locked, counts.engagement(e.id)) for e in rows]


@router.post("/assurance/engagements")
async def create_engagement(body: EngagementIn, ctx: EsgCtx = Depends(MANAGE), db: AsyncSession = Depends(get_db)):
    if body.fy not in await _all_fys(db, ctx.partition):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"There is no reporting data for {body.fy}")
    allowed = {u.id for u in await _assessor_candidates(db, ctx.partition)}
    bad = [i for i in body.assessorUserIds if i not in allowed]
    if bad:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Every named assessor must hold the Assessor (ESG.ASSURE) role")
    e = M.AssessorEngagement(partition=ctx.partition, name=body.name.strip(), firmName=body.firmName.strip(),
                             assuranceLevel=body.assuranceLevel, fy=body.fy, assessorUserIds=list(dict.fromkeys(body.assessorUserIds)),
                             status="ACTIVE", createdById=ctx.user.id)
    db.add(e)
    await db.flush()
    await audit(db, ctx.partition, ctx.user, "ENGAGEMENT_CREATE", "AssessorEngagement", e.id, body.model_dump())
    await db.commit()
    await db.refresh(e)
    return await _engagement_out(db, e, await _locked_fys(db, ctx.partition))


@router.patch("/assurance/engagements/{eid}")
async def patch_engagement(eid: str, body: EngagementPatch, ctx: EsgCtx = Depends(MANAGE), db: AsyncSession = Depends(get_db)):
    e = await db.get(M.AssessorEngagement, eid)
    if e is None or e.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Engagement not found")
    if body.status is None and body.assuranceLevel is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Say what to change: the status or the engagement type")
    if body.status is not None and body.status != e.status:
        await audit(db, ctx.partition, ctx.user, "ENGAGEMENT_STATUS", "AssessorEngagement", e.id, {"status": body.status},
                    before={"status": e.status}, after={"status": body.status})
        e.status = body.status
        await db.flush()  # the next audit row chains onto this one
    if body.assuranceLevel is not None and body.assuranceLevel != e.assuranceLevel:
        await audit(db, ctx.partition, ctx.user, "ENGAGEMENT_LEVEL", "AssessorEngagement", e.id, {"name": e.name, "fy": e.fy},
                    before={"assuranceLevel": e.assuranceLevel}, after={"assuranceLevel": body.assuranceLevel})
        e.assuranceLevel = body.assuranceLevel
    await db.commit()
    await db.refresh(e)
    counts = await query_counts(db, ctx.partition)
    return await _engagement_out(db, e, await _locked_fys(db, ctx.partition), counts.engagement(e.id))


@router.get("/assurance/queries")
async def list_queries(engagementId: str | None = None, status_: str | None = Query(None, alias="status"),
                       ctx: EsgCtx = Depends(MANAGE), db: AsyncSession = Depends(get_db)):
    q = select(M.AssessorQuery).where(M.AssessorQuery.partition == ctx.partition)
    if engagementId:
        q = q.where(M.AssessorQuery.engagementId == engagementId)
    if status_:
        q = q.where(M.AssessorQuery.status == status_)
    rows = (await db.execute(q.order_by(M.AssessorQuery.createdAt.desc()))).scalars().all()
    return await _query_out_many(db, ctx.partition, list(rows))


@router.get("/assurance/query-counts")
async def assurance_query_counts(ctx: EsgCtx = Depends(MANAGE), db: AsyncSession = Depends(get_db)):
    """Open (waiting for the company) and answered (waiting for the assessor) queries of the active
    engagements: the same numbers the board dashboard, the board paper and the assessor see."""
    return (await query_counts(db, ctx.partition)).summary()


async def _own_query(db: AsyncSession, ctx: EsgCtx, qid: str) -> M.AssessorQuery:
    q = await db.get(M.AssessorQuery, qid)
    if q is None or q.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Query not found")
    return q


@router.post("/assurance/queries/{qid}/answer")
async def answer_query(qid: str, body: TextIn, ctx: EsgCtx = Depends(MANAGE), db: AsyncSession = Depends(get_db)):
    q = await _own_query(db, ctx, qid)
    if q.status == "CLOSED":
        raise HTTPException(status.HTTP_409_CONFLICT, "This query is closed")
    if q.raisedById == ctx.user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "A query must be answered by someone other than the person who raised it")
    q.threadJson = list(q.threadJson or []) + [_entry(ctx.user, "INTERNAL", body.text.strip())]
    q.status = "ANSWERED"
    await audit(db, ctx.partition, ctx.user, "ASSURANCE_QUERY_ANSWER", "AssessorQuery", q.id, {"chars": len(body.text)})
    await db.commit()
    await db.refresh(q)
    return (await _query_out_many(db, ctx.partition, [q]))[0]


@router.post("/assurance/queries/{qid}/close")
async def close_query(qid: str, body: CloseIn | None = None, ctx: EsgCtx = Depends(MANAGE), db: AsyncSession = Depends(get_db)):
    q = await _own_query(db, ctx, qid)
    if q.status == "CLOSED":
        raise HTTPException(status.HTTP_409_CONFLICT, "This query is already closed")
    note = (body.note if body and body.note else "").strip() or "Query closed."
    q.threadJson = list(q.threadJson or []) + [_entry(ctx.user, "INTERNAL", note, kind="CLOSE")]
    q.status = "CLOSED"
    await audit(db, ctx.partition, ctx.user, "ASSURANCE_QUERY_CLOSE", "AssessorQuery", q.id, {"note": note})
    await db.commit()
    await db.refresh(q)
    return (await _query_out_many(db, ctx.partition, [q]))[0]


@router.get("/assurance/queries/export.csv")
async def export_queries(engagementId: str | None = None, ctx: EsgCtx = Depends(MANAGE), db: AsyncSession = Depends(get_db)):
    q = select(M.AssessorQuery).where(M.AssessorQuery.partition == ctx.partition)
    if engagementId:
        q = q.where(M.AssessorQuery.engagementId == engagementId)
    rows = await _query_out_many(db, ctx.partition, list((await db.execute(q.order_by(M.AssessorQuery.createdAt))).scalars()))
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Query id", "Engagement", "FY", "Figure code", "Figure", "Status", "Raised by", "Raised at (UTC)",
                "Question", "Latest answer", "Answered by", "Messages", "Thread"])
    for r in rows:
        la = r["lastAnswer"] or {}
        thread = " | ".join(f"[{(t.get('at') or '')[:16].replace('T', ' ')}] {t.get('authorName')} ({t.get('side', '').lower()}): {t.get('text')}"
                            for t in r["thread"])
        w.writerow([r["id"], r["engagementName"], r["fy"], r["resultCode"], r["label"], r["status"], r["raisedBy"],
                    (r["createdAt"] or "")[:19].replace("T", " "), r["question"], la.get("text", ""), la.get("authorName", ""),
                    len(r["thread"]), thread])
    await audit(db, ctx.partition, ctx.user, "ASSURANCE_QUERY_EXPORT", "AssessorQuery", None, {"rows": len(rows), "engagementId": engagementId})
    await db.commit()
    stamp = _now().strftime("%Y%m%d")
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="assurance-query-log-{stamp}.csv"'})


# ── assessor (ESG.ASSURE) ───────────────────────────────────────────────────
async def _my_engagement(db: AsyncSession, ctx: EsgCtx, eid: str, *, need_locked: bool = True) -> M.AssessorEngagement:
    e = await db.get(M.AssessorEngagement, eid)
    if e is None or e.partition != ctx.partition or ctx.user.id not in (e.assessorUserIds or []):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Engagement not found")
    if e.status != "ACTIVE":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This engagement is closed")
    if need_locked and not await _fy_locked(db, ctx.partition, e.fy):
        raise HTTPException(status.HTTP_403_FORBIDDEN,
                            f"{e.fy} is not fully locked yet. Assessors see figures only once all 12 months are locked.")
    return e


@router.get("/assessor/engagements")
async def my_engagements(ctx: EsgCtx = Depends(ASSURE), db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(M.AssessorEngagement).where(
        M.AssessorEngagement.partition == ctx.partition, M.AssessorEngagement.status == "ACTIVE")
        .order_by(M.AssessorEngagement.createdAt.desc()))).scalars().all()
    mine = [e for e in rows if ctx.user.id in (e.assessorUserIds or [])]
    locked = await _locked_fys(db, ctx.partition)
    counts = await query_counts(db, ctx.partition)
    return [await _engagement_out(db, e, locked, counts.engagement(e.id)) | {"companyName": ctx.setting.companyName} for e in mine]


@router.get("/assessor/core")
async def assessor_core(engagementId: str, ctx: EsgCtx = Depends(ASSURE), db: AsyncSession = Depends(get_db)):
    e = await _my_engagement(db, ctx, engagementId)
    core = await brsr_core(fy=e.fy, ctx=ctx, db=db)  # reporting logic; refuses unlocked FYs for assessors itself too
    counts = await query_counts(db, ctx.partition)
    for a in core["attributes"]:
        for f in a["figures"]:
            n = counts.figure(e.id, f["resultCode"])
            f["openQueries"], f["answeredQueries"] = n["OPEN"], n["ANSWERED"]
    await audit(db, ctx.partition, ctx.user, "ASSESSOR_VIEW_CORE", "AssessorEngagement", e.id, {"fy": e.fy})
    await db.commit()
    return {"engagement": {"id": e.id, "name": e.name, "firmName": e.firmName, "fy": e.fy, "assuranceLevel": e.assuranceLevel,
                           "assuranceLevelLabel": LEVELS.get(e.assuranceLevel, e.assuranceLevel)},
            "queryCounts": counts.engagement(e.id), "companyName": ctx.setting.companyName, **core}


@router.get("/assessor/evidence")
async def assessor_evidence(engagementId: str, resultId: str, ctx: EsgCtx = Depends(ASSURE), db: AsyncSession = Depends(get_db)):
    """Evidence files behind one figure. Open one with /evidence/{id}/view; /evidence/{id}/download works for
    an assessor only when the company allows it (settings). Both log the access."""
    from .core import VIEWABLE_TYPES
    e = await _my_engagement(db, ctx, engagementId)
    x = await db.get(M.EsgCalcResult, resultId)
    run = await db.get(M.EsgCalculationRun, x.runId) if x else None
    if x is None or run is None or run.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Result not found")
    if x.fy != e.fy:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This figure is outside the engagement's financial year")
    ids = list(x.inputRecordIds or [])
    recs = {r.id: r for r in (await db.execute(select(M.EsgActivityRecord).where(M.EsgActivityRecord.id.in_(ids or ["-"])))).scalars()}
    locked = {p for (p,) in (await db.execute(select(M.EsgReportingPeriod.periodMonth).where(
        M.EsgReportingPeriod.partition == ctx.partition, M.EsgReportingPeriod.status.in_([M.PERIOD_LOCKED, M.PERIOD_RESTATED])))).all()}
    if any(r.periodMonth not in locked for r in recs.values()):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This figure includes unlocked periods and is not available to assessors")
    rows = (await db.execute(select(M.EsgEvidence, M.EsgEvidenceLink.recordId).join(M.EsgEvidenceLink, M.EsgEvidenceLink.evidenceId == M.EsgEvidence.id)
                             .where(M.EsgEvidenceLink.recordId.in_(ids or ["-"]), M.EsgEvidence.deletedAt.is_(None))
                             .order_by(M.EsgEvidence.capturedAt))).all()
    sites = await site_map(db, ctx.partition)
    seen, out = set(), []
    for ev, rid in rows:
        if ev.id in seen:
            continue
        seen.add(ev.id)
        r = recs.get(rid)
        out.append({"id": ev.id, "originalName": ev.originalName, "mimeType": ev.mimeType, "sizeBytes": ev.sizeBytes, "sha256": ev.sha256,
                    "viewable": ev.mimeType in VIEWABLE_TYPES,
                    "capturedAt": _iso(ev.capturedAt), "recordId": rid, "periodMonth": _iso(r.periodMonth) if r else None,
                    "siteName": sites.get(r.plantId, {}).get("name") if r else None,
                    "metricName": METRIC_BY_CODE.get(r.metricCode, {}).get("name") if r else None})
        if len(out) >= 200:
            break
    # values approved despite a blocking anomaly flag, with the reviewer's reason
    overrides = sorted([{"recordId": r.id, "periodMonth": _iso(r.periodMonth), "siteName": sites.get(r.plantId, {}).get("name"),
                         "metricName": METRIC_BY_CODE.get(r.metricCode, {}).get("name"), "value": r.value, "unit": r.unit,
                         "reasonCode": r.approvalReasonCode, "reason": APPROVAL_REASONS.get(r.approvalReasonCode or ""),
                         "justification": r.approvalJustification} for r in recs.values() if r.approvalReasonCode],
                       key=lambda o: (o["periodMonth"] or "", o["siteName"] or ""))
    return {"resultId": x.id, "resultCode": x.resultCode, "label": result_label(x.resultCode), "fy": x.fy,
            "recordCount": len(ids), "evidence": out, "overrides": overrides, "canDownload": bool(ctx.setting.assessorDownloads)}


@router.get("/assessor/overrides")
async def assessor_overrides(engagementId: str, ctx: EsgCtx = Depends(ASSURE), db: AsyncSession = Depends(get_db)):
    """What an assessor samples first, for the engagement's (locked) year: every value approved over an
    anomaly flag, with the reviewer's reason and justification, and every restatement with its reason."""
    from ..models_quality import AN_OVERRIDDEN, REASON_CODES, EsgEntryAnomaly
    e = await _my_engagement(db, ctx, engagementId)
    a, b = fy_bounds(e.fy)
    sites = await site_map(db, ctx.partition)
    flags = (await db.execute(select(EsgEntryAnomaly).where(
        EsgEntryAnomaly.partition == ctx.partition, EsgEntryAnomaly.status == AN_OVERRIDDEN,
        EsgEntryAnomaly.periodMonth >= a, EsgEntryAnomaly.periodMonth <= b)
        .order_by(EsgEntryAnomaly.periodMonth, EsgEntryAnomaly.plantId))).scalars().all()
    by_rec: dict[str, list] = defaultdict(list)
    for f in flags:
        by_rec[f.recordId].append(f)
    recs = {r.id: r for r in (await db.execute(select(M.EsgActivityRecord).where(
        M.EsgActivityRecord.partition == ctx.partition, M.EsgActivityRecord.id.in_(list(by_rec) or ["-"])))).scalars()}
    rsts = (await db.execute(select(M.EsgRestatement).where(
        M.EsgRestatement.partition == ctx.partition, M.EsgRestatement.periodMonth >= a, M.EsgRestatement.periodMonth <= b,
        M.EsgRestatement.status.in_(["APPROVED", "REJECTED"])).order_by(M.EsgRestatement.decidedAt))).scalars().all()
    names = await user_names(db, {x for f in flags for x in (f.resolvedById,) if x}
                             | {x for r in rsts for x in (r.requestedById, r.approverId) if x})
    overrides = []
    for rid, fs in by_rec.items():
        r = recs.get(rid)
        if r is None:
            continue
        blocking = [f for f in fs if f.severity == "BLOCK"]
        code = r.approvalReasonCode or next((f.reasonCode for f in fs if f.reasonCode), None)
        overrides.append({
            "recordId": rid, "current": r.isCurrent, "periodMonth": _iso(r.periodMonth), "siteName": sites.get(r.plantId, {}).get("name"),
            "metricName": METRIC_BY_CODE.get(r.metricCode, {}).get("name") or r.metricCode, "value": r.value, "unit": r.unit,
            "severity": "BLOCK" if blocking else "WARN", "reviewer": names.get(fs[0].resolvedById or ""), "reviewedAt": _iso(fs[0].resolvedAt),
            "reasonCode": code, "reason": APPROVAL_REASONS.get(code or "") or REASON_CODES.get(code or ""),
            "justification": r.approvalJustification or next((f.justification for f in fs if f.justification), None),
            "flags": [{"ruleCode": f.ruleCode, "severity": f.severity, "explanation": f.explanation} for f in fs],
        })
    overrides.sort(key=lambda o: (o["severity"] != "BLOCK", o["periodMonth"] or "", o["siteName"] or ""))
    restatements = [{
        "id": r.id, "periodMonth": _iso(r.periodMonth), "siteName": sites.get(r.plantId, {}).get("name"),
        "metricName": METRIC_BY_CODE.get(r.metricCode, {}).get("name") or r.metricCode, "newValue": r.newValue, "newUnit": r.newUnit,
        "reason": r.reason, "status": r.status, "decisionNote": r.decisionNote, "decidedAt": _iso(r.decidedAt),
        "requestedBy": names.get(r.requestedById), "approvedBy": names.get(r.approverId or ""), "origin": r.origin,
    } for r in rsts]
    await audit(db, ctx.partition, ctx.user, "ASSESSOR_VIEW_OVERRIDES", "AssessorEngagement", e.id,
                {"fy": e.fy, "overrides": len(overrides), "restatements": len(restatements)})
    await db.commit()
    return {"fy": e.fy, "overrides": overrides[:500], "restatements": restatements[:500]}


class AssessorQueryIn(BaseModel):
    engagementId: str
    resultCode: str
    question: str = Field(min_length=5, max_length=4000)


@router.get("/assessor/queries")
async def assessor_queries(engagementId: str | None = None, ctx: EsgCtx = Depends(ASSURE), db: AsyncSession = Depends(get_db)):
    engs = [e for e in (await db.execute(select(M.AssessorEngagement).where(M.AssessorEngagement.partition == ctx.partition))).scalars()
            if ctx.user.id in (e.assessorUserIds or []) and (engagementId is None or e.id == engagementId)]
    if not engs:
        return []
    rows = (await db.execute(select(M.AssessorQuery).where(M.AssessorQuery.engagementId.in_([e.id for e in engs]))
                             .order_by(M.AssessorQuery.createdAt.desc()))).scalars().all()
    return await _query_out_many(db, ctx.partition, list(rows))


@router.post("/assessor/queries")
async def raise_query(body: AssessorQueryIn, ctx: EsgCtx = Depends(ASSURE), db: AsyncSession = Depends(get_db)):
    e = await _my_engagement(db, ctx, body.engagementId)
    if body.resultCode not in RESULTS:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Unknown figure")
    q = M.AssessorQuery(partition=ctx.partition, engagementId=e.id, resultCode=body.resultCode, fy=e.fy,
                        question=body.question.strip(), raisedById=ctx.user.id, status="OPEN",
                        threadJson=[_entry(ctx.user, "ASSESSOR", body.question.strip(), kind="QUESTION")])
    db.add(q)
    await db.flush()
    await audit(db, ctx.partition, ctx.user, "ASSURANCE_QUERY_RAISE", "AssessorQuery", q.id,
                {"engagementId": e.id, "resultCode": body.resultCode, "fy": e.fy})
    await db.commit()
    return (await _query_out_many(db, ctx.partition, [q]))[0]


@router.post("/assessor/queries/{qid}/reply")
async def assessor_reply(qid: str, body: TextIn, ctx: EsgCtx = Depends(ASSURE), db: AsyncSession = Depends(get_db)):
    q = await _own_query(db, ctx, qid)
    await _my_engagement(db, ctx, q.engagementId)
    if q.status == "CLOSED":
        raise HTTPException(status.HTTP_409_CONFLICT, "This query is closed")
    q.threadJson = list(q.threadJson or []) + [_entry(ctx.user, "ASSESSOR", body.text.strip())]
    q.status = "OPEN"
    await audit(db, ctx.partition, ctx.user, "ASSURANCE_QUERY_REPLY", "AssessorQuery", q.id, {"chars": len(body.text)})
    await db.commit()
    await db.refresh(q)
    return (await _query_out_many(db, ctx.partition, [q]))[0]


# ═══════════════════════════════════════════════════════════════════════════
# F16 — copilot
# ═══════════════════════════════════════════════════════════════════════════
COPILOT = require_esg("ESG.COPILOT", "ESG_COPILOT")


def _ai_on(ctx: EsgCtx) -> None:
    if not ctx.setting.aiEnabled:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "AI assistance is turned off for this organisation (ESG settings).")


async def _slot_context(db: AsyncSession, slot: str) -> tuple[str, list[str], M.FrameworkDisclosure | None]:
    """(title, ordered result codes) for a narrative slot: the metric disclosures
    of the same framework principle (BRSR P1..P9) or section, else the framework."""
    discs = (await db.execute(select(M.FrameworkDisclosure).join(M.DisclosureMapping, M.DisclosureMapping.disclosureId == M.FrameworkDisclosure.id)
                              .where(M.DisclosureMapping.resultCode == slot))).scalars().all()
    if not discs:
        return slot, [], None
    d = sorted(discs, key=lambda x: (x.framework != "BRSR", x.sortOrder))[0]
    q = select(M.FrameworkDisclosure).where(M.FrameworkDisclosure.framework == d.framework, M.FrameworkDisclosure.valueKind == "METRIC")
    if d.principle:
        q = q.where(M.FrameworkDisclosure.principle == d.principle)
    elif d.section:
        q = q.where(M.FrameworkDisclosure.section == d.section)
    related = (await db.execute(q.order_by(M.FrameworkDisclosure.sortOrder))).scalars().all()
    maps = defaultdict(list)
    for m in (await db.execute(select(M.DisclosureMapping).where(M.DisclosureMapping.disclosureId.in_([r.id for r in related] or ["-"])))).scalars():
        maps[m.disclosureId].append(m.resultCode)
    codes: list[str] = []
    for r in related:
        for c in maps[r.id]:
            if not c.startswith("NARR.") and c in RESULTS and c not in codes:
                codes.append(c)
    return d.title, codes, d


def _facts(results: list[M.EsgCalcResult]) -> list[Fact]:
    return [Fact(ref=f"R{i}", resultId=r.id, code=r.resultCode, label=result_label(r.resultCode), fy=r.fy, value=r.value, unit=r.unit)
            for i, r in enumerate(results, start=1)]


def _cite_out(used: list[str], facts: list[Fact]) -> list[dict]:
    by = {f.ref: f for f in facts}
    return [{"ref": u, "resultId": by[u].resultId, "code": by[u].code, "label": by[u].label, "fy": by[u].fy,
             "value": by[u].value, "unit": by[u].unit} for u in used if u in by]


@router.get("/copilot/slots")
async def copilot_slots(ctx: EsgCtx = Depends(COPILOT), db: AsyncSession = Depends(get_db)):
    _ai_on(ctx)
    out = []
    for s in NARRATIVE_SLOTS:
        title, codes, d = await _slot_context(db, s)
        out.append({"slotKey": s, "title": title, "framework": d.framework if d else None, "disclosureCode": d.code if d else None,
                    "factCodes": codes})
    out.sort(key=lambda x: (x["framework"] != "BRSR", x["slotKey"]))
    return {"slots": out, "lockedFys": await _locked_fys(db, ctx.partition), "provider": ctx.setting.aiProvider}


class DraftIn(BaseModel):
    slotKey: str
    fy: str = Field(pattern=r"^FY \d{4}-\d{2}$")


@router.post("/copilot/draft")
async def copilot_draft(body: DraftIn, ctx: EsgCtx = Depends(COPILOT), db: AsyncSession = Depends(get_db)):
    _ai_on(ctx)
    if body.slotKey not in NARRATIVE_SLOTS:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown narrative slot")
    if not await _fy_locked(db, ctx.partition, body.fy):
        raise HTTPException(status.HTTP_409_CONFLICT,
                            f"{body.fy} is not fully locked. Copilot drafts only from figures of a locked financial year.")
    title, codes, _d = await _slot_context(db, body.slotKey)
    res = await _fy_totals(db, ctx.partition, [body.fy], codes)
    picked = [res[(body.fy, c)] for c in codes if (body.fy, c) in res and res[(body.fy, c)].computable and res[(body.fy, c)].value is not None]
    facts = _facts(picked)
    provider = get_provider(ctx.setting.aiProvider)
    try:
        out = await drafting(provider.name, "narrative", "1", lambda p: p.draft_narrative(body.slotKey, title, facts),
                             partition=ctx.partition, text=json.dumps([title, [vars(f) for f in facts]]), user_id=ctx.user.id)
    except AiError as e:  # a provider outage must not 500 the screen
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"No draft was produced. {e}") from e
    text, used = validate_citations(out.get("text") or "", facts)  # re-validate: never trust the provider
    refused = bool(out.get("refused")) or not facts
    cites = _cite_out(used, facts)
    draft = M.EsgAiDraft(partition=ctx.partition, kind="NARRATIVE", provider=provider.name,
                         prompt=json.dumps({"slotKey": body.slotKey, "fy": body.fy, "title": title,
                                            "facts": [{"ref": f.ref, "resultId": f.resultId, "code": f.code} for f in facts]}),
                         output=text, citations=cites, refused=refused, requestedById=ctx.user.id, createdAt=_now())
    db.add(draft)
    await db.flush()
    await audit(db, ctx.partition, ctx.user, "AI_DRAFT_NARRATIVE", "EsgAiDraft", draft.id,
                {"slotKey": body.slotKey, "fy": body.fy, "provider": provider.name, "facts": len(facts), "cited": len(cites), "refused": refused})
    await db.commit()
    return {"draftId": draft.id, "slotKey": body.slotKey, "fy": body.fy, "title": title, "provider": provider.name,
            "text": text, "citations": cites, "factsOffered": len(facts), "refused": refused,
            "message": out.get("reason") if refused else None}


_STOP = {"what", "was", "were", "is", "are", "the", "our", "for", "and", "how", "much", "many", "number", "total", "of", "in",
         "fy", "did", "does", "do", "we", "company", "year", "per", "with", "from", "this",
         "that", "has", "have", "had", "which", "show", "tell", "me", "about", "value", "figure", "a", "an", "to", "by", "on",
         "at", "be", "it", "its", "rate", "level", "amount"}
_SYN = {"emission": "ghg", "emissions": "ghg", "carbon": "ghg", "co2": "ghg", "greenhouse": "ghg", "electricity": "energy",
        "power": "energy", "injury": "ltifr", "injuries": "ltifr", "lost": "ltifr", "female": "women", "gender": "women",
        "woman": "women", "renewables": "renewable", "solar": "renewable", "recycling": "recovered", "recycled": "recovered"}


def _toks(s: str) -> set[str]:
    out = set()
    for w in re.findall(r"[a-z0-9]+", s.lower()):
        w = _SYN.get(w, w)
        if len(w) > 2 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        out.add(w)
    return out


_STOP_TOKS = {t for s in _STOP for t in _toks(s)}


def _content_words(q: str) -> set[str]:
    return {w for w in _toks(q) if w not in _STOP_TOKS and not re.fullmatch(r"\d+", w)}


class AskIn(BaseModel):
    question: str = Field(min_length=3, max_length=500)
    fy: str | None = Field(None, pattern=r"^FY \d{4}-\d{2}$")


@router.post("/copilot/ask")
async def copilot_ask(body: AskIn, ctx: EsgCtx = Depends(COPILOT), db: AsyncSession = Depends(get_db)):
    _ai_on(ctx)
    locked = await _locked_fys(db, ctx.partition)
    if body.fy and body.fy not in locked:
        raise HTTPException(status.HTTP_409_CONFLICT, f"{body.fy} is not fully locked. Copilot answers only from locked figures.")
    fys = [body.fy] if body.fy else locked
    m = re.search(r"(?:FY\s*)?(20\d{2})\s*[-/–]\s*(\d{2})", body.question, re.I)
    if not body.fy and m:
        asked = f"FY {m.group(1)}-{m.group(2)}"
        fys = [asked] if asked in locked else []
    res = await _fy_totals(db, ctx.partition, fys)
    words = _content_words(body.question) - _toks(ctx.setting.companyName or "")  # the company's own name is not a topic
    pool = sorted((r for r in res.values() if r.computable and r.value is not None and r.resultCode in RESULTS),
                  key=lambda r: (r.resultCode, r.fy))
    relevant = [r for r in pool if words & _toks(f"{result_label(r.resultCode)} {r.resultCode} {RESULTS[r.resultCode][2]}")]
    facts = _facts(relevant)
    provider = get_provider(ctx.setting.aiProvider)
    try:
        out = await drafting(provider.name, "fact_answer", "1", lambda p: p.answer(body.question, facts),
                             partition=ctx.partition, text=json.dumps([body.question, [vars(f) for f in facts]]), user_id=ctx.user.id)
    except AiError as e:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"There is no answer. {e}") from e
    text, used = validate_citations(out.get("text") or "", facts)
    refused = bool(out.get("refused")) or not used
    message = None
    if refused:
        scope = ", ".join(fys) if fys else "no locked financial year matching the question"
        message = (f"{ctx.setting.companyName}'s ESG data has no locked figure that answers this question ({scope}). "
                   "Copilot answers only from calculated figures of locked periods and never estimates.")
        text = text if (out.get("refused") and text) else "I can't answer that from this company's ESG data — no matching figures exist."
    cites = [] if refused else _cite_out(used, facts)
    draft = M.EsgAiDraft(partition=ctx.partition, kind="QA", provider=provider.name,
                         prompt=json.dumps({"question": body.question, "fys": fys, "facts": [{"ref": f.ref, "resultId": f.resultId, "code": f.code} for f in facts]}),
                         output=text, citations=cites, refused=refused, requestedById=ctx.user.id, createdAt=_now())
    db.add(draft)
    await db.flush()
    await audit(db, ctx.partition, ctx.user, "AI_QA", "EsgAiDraft", draft.id,
                {"provider": provider.name, "facts": len(facts), "cited": len(cites), "refused": refused})
    await db.commit()
    return {"answerId": draft.id, "question": body.question, "fys": fys, "provider": provider.name, "text": text,
            "citations": cites, "refused": refused, "message": message}


@router.get("/copilot/history")
async def copilot_history(kind: str | None = Query(None, pattern="^(NARRATIVE|QA)$"), limit: int = 30,
                          ctx: EsgCtx = Depends(COPILOT), db: AsyncSession = Depends(get_db)):
    _ai_on(ctx)
    q = select(M.EsgAiDraft).where(M.EsgAiDraft.partition == ctx.partition, M.EsgAiDraft.kind.in_([kind] if kind else ["NARRATIVE", "QA"]))
    rows = (await db.execute(q.order_by(M.EsgAiDraft.createdAt.desc()).limit(min(max(limit, 1), 200)))).scalars().all()
    names = await user_names(db, {r.requestedById for r in rows})
    used_by = {n.aiDraftId: n for n in (await db.execute(select(M.EsgNarrative).where(
        M.EsgNarrative.partition == ctx.partition, M.EsgNarrative.aiDraftId.in_([r.id for r in rows] or ["-"])))).scalars()}
    out = []
    for r in rows:
        try:
            p = json.loads(r.prompt)
        except Exception:  # noqa: BLE001
            p = {}
        n = used_by.get(r.id)
        out.append({"id": r.id, "kind": r.kind, "provider": r.provider, "slotKey": p.get("slotKey"), "fy": p.get("fy") or ", ".join(p.get("fys") or []),
                    "question": p.get("question"), "output": r.output, "citations": r.citations or [], "refused": r.refused,
                    "requestedBy": names.get(r.requestedById), "createdAt": _iso(r.createdAt),
                    "narrative": {"id": n.id, "status": n.status} if n else None})
    return out


# ═══════════════════════════════════════════════════════════════════════════
# F17 — peer benchmarking
# ═══════════════════════════════════════════════════════════════════════════
BENCH = require_esg("ESG.BENCHMARK", "ESG_BENCHMARK")
BENCH_CODES = ["GHG_INTENSITY_REV", "WATER_INTENSITY_REV", "WOMEN_PCT", "LTIFR", "ENERGY_RENEWABLE_PCT"]
_LOWER_BETTER = {"GHG_INTENSITY_REV", "WATER_INTENSITY_REV", "LTIFR"}

# XBRL element (local name) -> metric code. The synthetic fixture uses the
# catalogue-generated names (xbrl.element_name); a deployment with the official
# SEBI taxonomy supplies ESG_BRSR_TAXONOMY_ELEMENT_MAP (result code -> element)
# and those names are recognised as well.
ELEMENT_TO_METRIC: dict[str, str] = {element_name(c): c for c in BENCH_CODES}
_NAME_ELEMENTS = ("NameOfTheCompany", "NameOfCompany", "CompanyName", "EntityName", "EntityRegisteredName")
XBRLI = "http://www.xbrl.org/2003/instance"


def _element_lookup() -> dict[str, str]:
    m = dict(ELEMENT_TO_METRIC)
    for code, el in _element_map().items():
        if code in BENCH_CODES and el:
            m[el.split(":")[-1]] = code
    return m


def _median(v: list[float]) -> float | None:
    if not v:
        return None
    s = sorted(v)
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


@router.get("/benchmarks")
async def benchmarks(fy: str | None = None, ctx: EsgCtx = Depends(BENCH), db: AsyncSession = Depends(get_db)):
    peers = (await db.execute(select(M.PeerCompany).where(M.PeerCompany.partition == ctx.partition).order_by(M.PeerCompany.name))).scalars().all()
    pm = (await db.execute(select(M.PeerMetric).where(M.PeerMetric.peerId.in_([p.id for p in peers] or ["-"])))).scalars().all()
    peer_fys = sorted({m.fy for m in pm})
    locked = await _locked_fys(db, ctx.partition)
    if fy is None:
        fy = next((f for f in reversed(peer_fys) if f in locked), peer_fys[-1] if peer_fys else (locked[-1] if locked else None))
    own = await _fy_totals(db, ctx.partition, [fy], BENCH_CODES) if fy else {}
    by_peer = {(m.peerId, m.metricCode): m for m in pm if m.fy == fy}
    metrics = []
    for code in BENCH_CODES:
        r = own.get((fy, code))
        vals = [{"peerId": p.id, "name": p.name, "segment": p.segment, "isDemoData": p.isDemoData, "source": p.source,
                 "value": by_peer[(p.id, code)].value} for p in peers if (p.id, code) in by_peer]
        nums = [v["value"] for v in vals]
        kv = r.value if (r and r.computable) else None
        better = None
        if kv is not None and nums:
            better = sum(1 for n in nums if (kv < n if code in _LOWER_BETTER else kv > n))
        metrics.append({"code": code, "label": result_label(code), "unit": RESULTS[code][1],
                        "direction": "LOWER_IS_BETTER" if code in _LOWER_BETTER else "HIGHER_IS_BETTER",
                        "own": {"value": kv, "resultId": r.id if r else None, "computable": bool(r and r.computable),
                                   "note": r.note if r else "Not calculated for this FY."},
                        "peers": vals,
                        "stats": {"count": len(nums), "median": _median(nums), "min": min(nums) if nums else None, "max": max(nums) if nums else None},
                        "betterThan": better})
    return {"fy": fy, "availableFys": peer_fys, "yearLocked": fy in locked if fy else False, "companyName": ctx.setting.companyName,
            "peers": [{"id": p.id, "name": p.name, "segment": p.segment, "isDemoData": p.isDemoData, "source": p.source,
                       "fys": sorted({m.fy for m in pm if m.peerId == p.id})} for p in peers],
            "metrics": metrics}


def _parse_xbrl(raw: bytes) -> dict:
    """Parse an XBRL 2.1 instance: contexts (FY), units and numeric facts."""
    from defusedxml import ElementTree as DET  # rejects DTDs / entity expansion

    try:
        root = DET.fromstring(raw)
    except Exception as e:  # noqa: BLE001 — ParseError, DTDForbidden, EntitiesForbidden …
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"The file is not well-formed XML: {e}") from e
    if root.tag != f"{{{XBRLI}}}xbrl":
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "The file is XML but not an XBRL instance (root element must be xbrli:xbrl)")
    contexts: dict[str, dict] = {}
    for c in root.findall(f"{{{XBRLI}}}context"):
        ident = c.find(f"{{{XBRLI}}}entity/{{{XBRLI}}}identifier")
        start = c.findtext(f"{{{XBRLI}}}period/{{{XBRLI}}}startDate")
        end = c.findtext(f"{{{XBRLI}}}period/{{{XBRLI}}}endDate")
        inst = c.findtext(f"{{{XBRLI}}}period/{{{XBRLI}}}instant")
        fy = None
        try:
            if start:
                fy = fy_of(date.fromisoformat(start.strip()))
            elif inst or end:
                fy = fy_of(date.fromisoformat((inst or end).strip()))
        except ValueError:
            fy = None
        has_dims = c.find(f"{{{XBRLI}}}entity/{{{XBRLI}}}segment") is not None or c.find(f"{{{XBRLI}}}scenario") is not None
        contexts[c.get("id")] = {"fy": fy, "identifier": (ident.text or "").strip() if ident is not None else None, "dims": has_dims}
    schema = None
    facts, names = [], []
    for el in root:
        tag = el.tag
        if not isinstance(tag, str) or not tag.startswith("{"):
            continue
        ns, local = tag[1:].split("}", 1)
        if ns in (XBRLI, "http://www.xbrl.org/2003/linkbase"):
            if local == "schemaRef":
                schema = el.get("{http://www.w3.org/1999/xlink}href")
            continue
        txt = (el.text or "").strip()
        if local in _NAME_ELEMENTS and txt:
            names.append(txt)
            continue
        ctx_ref = el.get("contextRef")
        if not ctx_ref:
            continue
        facts.append({"element": local, "context": ctx_ref, "unitRef": el.get("unitRef"), "text": txt,
                      "nil": el.get("{http://www.w3.org/2001/XMLSchema-instance}nil") == "true"})
    return {"contexts": contexts, "facts": facts, "names": names, "schemaRef": schema}


@router.post("/benchmarks/ingest")
async def ingest_peer_xbrl(file: UploadFile = File(...), segment: str | None = Form(None), companyName: str | None = Form(None),
                           ctx: EsgCtx = Depends(BENCH), db: AsyncSession = Depends(get_db)):
    """Ingest a public BRSR XBRL filing of a peer (tested with a synthetic fixture). Idempotent."""
    raw = await file.read()
    if not raw:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "The file is empty")
    if len(raw) > 20 * 1024 * 1024:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "XBRL instance is larger than 20 MB")
    parsed = _parse_xbrl(raw)
    lookup = _element_lookup()
    mapped, unmapped = [], set()
    for f in parsed["facts"]:
        code = lookup.get(f["element"])
        c = parsed["contexts"].get(f["context"])
        if not code:
            unmapped.add(f["element"])
            continue
        if not c or not c["fy"] or c["dims"] or f["nil"]:
            continue
        try:
            v = float(f["text"].replace(",", ""))
        except ValueError:
            continue
        mapped.append({"code": code, "fy": c["fy"], "value": v, "element": f["element"]})
    if not mapped:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            "No benchmark metric was recognised in this filing (GHG / water intensity, women %, LTIFR, renewable energy %).")
    text = raw.decode("utf-8", "ignore")
    m = re.search(r"<!--\s*BRSR XBRL instance\s*[—–-]+\s*(.+?)\s*[—–-]+", text)
    ident = next((c["identifier"] for c in parsed["contexts"].values() if c.get("identifier")), None)
    name = (companyName or "").strip() or (parsed["names"][0] if parsed["names"] else None) or (m.group(1).strip() if m else None) \
        or f"XBRL filer {ident or 'unknown'}"
    demo = "(demo)" in name.lower() or "synthetic" in name.lower() or (ident or "").startswith("L00000ZZ")
    peer = (await db.execute(select(M.PeerCompany).where(M.PeerCompany.partition == ctx.partition, M.PeerCompany.name == name))).scalar_one_or_none()
    created = peer is None
    if created:
        peer = M.PeerCompany(partition=ctx.partition, name=name, segment=(segment or "Apparel & textiles (XBRL filing)").strip(),
                             isDemoData=demo, source="XBRL")
        db.add(peer)
        await db.flush()
    elif segment:
        peer.segment = segment.strip()
    existing = {(x.fy, x.metricCode): x for x in (await db.execute(select(M.PeerMetric).where(M.PeerMetric.peerId == peer.id))).scalars()}
    out = []
    for f in mapped:
        unit = RESULTS[f["code"]][1]
        cur = existing.get((f["fy"], f["code"]))
        if cur is None:
            cur = M.PeerMetric(peerId=peer.id, fy=f["fy"], metricCode=f["code"], value=f["value"], unit=unit)
            db.add(cur)
            existing[(f["fy"], f["code"])] = cur
            action = "CREATED"
        elif abs(cur.value - f["value"]) > 1e-9 or cur.unit != unit:
            cur.value, cur.unit = f["value"], unit
            action = "UPDATED"
        else:
            action = "UNCHANGED"
        out.append({"code": f["code"], "label": result_label(f["code"]), "fy": f["fy"], "value": f["value"], "unit": unit,
                    "element": f["element"], "action": action})
    await audit(db, ctx.partition, ctx.user, "PEER_XBRL_INGEST", "PeerCompany", peer.id,
                {"file": file.filename, "sha256": hashlib.sha256(raw).hexdigest(), "created": created,
                 "facts": len(out), "actions": dict(Counter(o["action"] for o in out))})
    await db.commit()
    await db.refresh(peer)
    return {"peer": {"id": peer.id, "name": peer.name, "segment": peer.segment, "isDemoData": peer.isDemoData, "source": peer.source},
            "created": created, "fys": sorted({o["fy"] for o in out}), "metrics": out, "unmappedElements": sorted(unmapped),
            "schemaRef": parsed["schemaRef"], "identifier": ident}


# ═══════════════════════════════════════════════════════════════════════════
# F18 — legacy migration
# ═══════════════════════════════════════════════════════════════════════════
IMPORT = require_esg("ESG.IMPORT", "ESG_MIGRATION")
TARGET_FIELDS = ("site", "period", "metric", "value", "unit", "evidence")
REQUIRED_FIELDS = ("site", "period", "metric", "value", "unit")
_FIELD_HINTS = {
    "site": ("location", "site", "plant", "facility", "unit name", "branch"),
    "period": ("period", "month", "date", "reporting"),
    "metric": ("parameter", "metric", "indicator", "kpi", "activity", "item"),
    "value": ("value", "quantity", "qty", "amount", "reading", "consumption"),
    "unit": ("uom", "unit", "measure"),
    "evidence": ("evidence", "file", "document", "attachment", "proof"),
}
_UNIT_ALIASES = {"litre": "L", "litres": "L", "liter": "L", "liters": "L", "ltr": "L", "ltrs": "L", "lit": "L",
                 "kilolitre": "kL", "kilolitres": "kL", "kld": None, "cum": "m3", "cu m": "m3", "m³": "m3",
                 "tonne": "t", "tonnes": "t", "ton": "t", "tons": "t", "mt": "MT", "kgs": "kg", "kilogram": "kg",
                 "unit": "kWh", "units": "kWh", "kwhr": "kWh", "hrs": "h", "hours": "h", "hour": "h", "nos": "nos",
                 "number": "count", "rs": "INR", "inr": "INR", "₹": "INR"}
_METRIC_SYN = {"groundwater": "borewell", "ground": "borewell", "bore": "borewell", "dg": "dg", "genset": "dg",
               "electricity": "electricity", "eb": "grid", "fabric": "fabric", "cutting": "fabric", "lpg": "lpg",
               "png": "png", "municipal": "municipal", "tanker": "tanker", "solar": "solar"}
_PERIOD_FORMATS = ("%b-%Y", "%b %Y", "%B-%Y", "%B %Y", "%b-%y", "%b %y", "%Y-%m", "%Y-%m-%d", "%m/%Y", "%m-%Y",
                   "%d/%m/%Y", "%d-%m-%Y", "%Y/%m", "%d-%b-%Y", "%d %b %Y")


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().lower())


def parse_period(s) -> date | None:
    if isinstance(s, datetime):
        return date(s.year, s.month, 1)
    if isinstance(s, date):
        return date(s.year, s.month, 1)
    t = str(s or "").strip()
    if not t:
        return None
    for f in _PERIOD_FORMATS:
        try:
            d = datetime.strptime(t, f)
            return date(d.year, d.month, 1)
        except ValueError:
            continue
    return None


def resolve_unit(raw: str, canonical: str, unit_map: dict[str, str]) -> str | None:
    u = (raw or "").strip()
    if u in unit_map and unit_map[u]:
        u = unit_map[u].strip()
    allowed = allowed_units(canonical)
    if u in allowed:
        return u
    ci = [a for a in allowed if a.lower() == u.lower()]
    if len(ci) == 1:
        return ci[0]
    al = _UNIT_ALIASES.get(u.lower())
    if al and al in allowed:
        return al
    return None


def _metric_toks(s: str) -> set[str]:
    out = set()
    for w in re.findall(r"[a-z0-9]+", s.lower()):
        w = _METRIC_SYN.get(w, w)
        if len(w) > 2 and w.endswith("s") and not w.endswith("ss"):
            w = w[:-1]
        if w not in {"for", "and", "the", "from", "set", "total"}:
            out.add(w)
    return out


def suggest_metric(label: str, unit: str | None = None) -> str | None:
    lt = _metric_toks(label)
    best, score = None, 0.0
    for m in METRICS:
        mt = _metric_toks(f"{m['name']} {m['code'].replace('_', ' ')}")
        s = len(lt & mt)
        if unit and resolve_unit(unit, m["unit"], {}) is not None:
            s += 0.5
        if s > score:
            best, score = m["code"], s
    return best if score >= 1.5 else None


def suggest_mapping(columns: list[str]) -> dict[str, str | None]:
    out: dict[str, str | None] = {}
    used: set[str] = set()
    for f in TARGET_FIELDS:
        hit = None
        for hint in _FIELD_HINTS[f]:
            hit = next((c for c in columns if c not in used and hint in _norm(c)), None)
            if hit:
                break
        out[f] = hit
        if hit:
            used.add(hit)
    return out


def _read_table(raw: bytes, filename: str) -> tuple[list[str], list[dict]]:
    name = (filename or "").lower()
    if name.endswith((".xlsx", ".xlsm")) or raw[:2] == b"PK":
        try:
            from openpyxl import load_workbook

            wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
            ws = wb.worksheets[0]
            grid = [list(r) for r in ws.iter_rows(values_only=True)]
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"The workbook could not be read: {e}") from e

        def cell(v):
            if v is None:
                return ""
            if isinstance(v, datetime):
                return v.strftime("%b-%Y") if v.day == 1 else v.date().isoformat()
            if isinstance(v, date):
                return v.strftime("%b-%Y") if v.day == 1 else v.isoformat()
            if isinstance(v, float) and v.is_integer():
                return str(int(v))
            return str(v).strip()

        grid = [[cell(v) for v in r] for r in grid]
    else:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("cp1252", "replace")
        try:
            dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t|")
        except csv.Error:
            dialect = csv.excel
        grid = [[c.strip() for c in r] for r in csv.reader(io.StringIO(text), dialect)]
    grid = [r for r in grid if any(c for c in r)]
    if len(grid) < 2:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "The file needs a header row and at least one data row")
    header = [h or f"Column {i + 1}" for i, h in enumerate(grid[0])]
    if len(set(header)) != len(header):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Column headers must be unique")
    rows = [{h: (r[i] if i < len(r) else "") for i, h in enumerate(header)} for r in grid[1:]]
    if len(rows) > 50_000:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "At most 50,000 rows per batch")
    return header, rows


async def _batch(db: AsyncSession, ctx: EsgCtx, bid: str) -> M.LegacyImportBatch:
    b = await db.get(M.LegacyImportBatch, bid)
    if b is None or b.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Import batch not found")
    return b


async def _batch_out(db: AsyncSession, b: M.LegacyImportBatch, detail: bool = False) -> dict:
    names = await user_names(db, {b.createdById})
    out = {"id": b.id, "fileName": b.fileName, "sha256": b.sha256, "status": b.status, "rowCount": b.rowCount,
           "validCount": b.validCount, "errorCount": b.errorCount, "importedCount": b.importedCount, "columns": b.columns,
           "templateId": b.templateId, "mapping": b.mappingJson, "createdBy": names.get(b.createdById),
           "createdAt": _iso(b.createdAt), "updatedAt": _iso(b.updatedAt)}
    if detail:
        out["preview"] = (b.rawRowsJson or [])[:15]
        out["suggestedMapping"] = suggest_mapping(b.columns)
        if b.mappingJson:
            out["summary"] = (b.mappingJson or {}).get("summary")
    return out


@router.post("/migration/batches")
async def upload_batch(file: UploadFile = File(...), ctx: EsgCtx = Depends(IMPORT), db: AsyncSession = Depends(get_db)):
    raw = await file.read()
    if not raw:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "The file is empty")
    if len(raw) > 15 * 1024 * 1024:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "Files up to 15 MB can be imported")
    sha = hashlib.sha256(raw).hexdigest()
    dup = (await db.execute(select(M.LegacyImportBatch).where(M.LegacyImportBatch.partition == ctx.partition,
                                                               M.LegacyImportBatch.sha256 == sha)
                            .order_by(M.LegacyImportBatch.createdAt).limit(1))).scalar_one_or_none()
    if dup:
        raise HTTPException(status.HTTP_409_CONFLICT, {
            "message": f"This exact file was already uploaded as batch '{dup.fileName}' on {dup.createdAt:%d-%b-%Y} ({dup.status.lower()}).",
            "batch": await _batch_out(db, dup)})
    cols, rows = _read_table(raw, file.filename or "upload.csv")
    b = M.LegacyImportBatch(partition=ctx.partition, fileName=file.filename or "upload.csv", sha256=sha, columns=cols, rawRowsJson=rows,
                            status="UPLOADED", rowCount=len(rows), createdById=ctx.user.id)
    db.add(b)
    await db.flush()
    await audit(db, ctx.partition, ctx.user, "MIGRATION_UPLOAD", "LegacyImportBatch", b.id,
                {"file": b.fileName, "sha256": sha, "rows": len(rows), "columns": cols})
    await db.commit()
    await db.refresh(b)
    return await _batch_out(db, b, detail=True)


@router.get("/migration/batches")
async def list_batches(ctx: EsgCtx = Depends(IMPORT), db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(M.LegacyImportBatch).where(M.LegacyImportBatch.partition == ctx.partition)
                             .order_by(M.LegacyImportBatch.createdAt.desc()).limit(100))).scalars().all()
    return [await _batch_out(db, b) for b in rows]


@router.get("/migration/batches/{bid}")
async def get_batch(bid: str, ctx: EsgCtx = Depends(IMPORT), db: AsyncSession = Depends(get_db)):
    return await _batch_out(db, await _batch(db, ctx, bid), detail=True)


@router.get("/migration/batches/{bid}/values")
async def batch_values(bid: str, column: str, ctx: EsgCtx = Depends(IMPORT), db: AsyncSession = Depends(get_db)):
    """Distinct values of one column (e.g. the parameter column) with a suggested metric each."""
    b = await _batch(db, ctx, bid)
    if column not in b.columns:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"Unknown column '{column}'")
    ucol = ((b.mappingJson or {}).get("fields") or {}).get("unit") or suggest_mapping(b.columns).get("unit")
    counts: Counter = Counter()
    units: dict[str, Counter] = defaultdict(Counter)
    for r in b.rawRowsJson or []:
        v = str(r.get(column, "")).strip()
        counts[v] += 1
        if ucol:
            units[v][str(r.get(ucol, "")).strip()] += 1
    out = []
    for v, n in counts.most_common():
        u = units[v].most_common(1)[0][0] if units[v] else None
        out.append({"value": v, "rows": n, "units": sorted(units[v]), "suggestedMetric": suggest_metric(v, u)})
    return out


@router.get("/migration/batches/{bid}/rows")
async def batch_rows(bid: str, status_: str | None = Query(None, alias="status"), limit: int = 200, offset: int = 0,
                     ctx: EsgCtx = Depends(IMPORT), db: AsyncSession = Depends(get_db)):
    b = await _batch(db, ctx, bid)
    q = select(M.LegacyImportRow).where(M.LegacyImportRow.batchId == b.id)
    if status_:
        q = q.where(M.LegacyImportRow.status == status_)
    total = (await db.execute(select(func.count()).select_from(q.subquery()))).scalar_one()
    rows = (await db.execute(q.order_by(M.LegacyImportRow.rowNo).offset(max(offset, 0)).limit(min(max(limit, 1), 1000)))).scalars().all()
    return {"total": total, "rows": [_row_out(r) for r in rows]}


def _row_out(r: M.LegacyImportRow) -> dict:
    d = r.dataJson or {}
    return {"id": r.id, "rowNo": r.rowNo, "status": r.status, "errors": r.errors or [], "recordId": r.recordId,
            "raw": d.get("raw"), "parsed": d.get("parsed"), "note": d.get("note")}


class TemplateIn(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    mapping: dict[str, str | None]
    metricMap: dict[str, str] = Field(default_factory=dict)
    unitMap: dict[str, str] = Field(default_factory=dict)


def _tpl_out(t: M.LegacyImportTemplate, names: dict) -> dict:
    j = t.mappingJson or {}
    return {"id": t.id, "name": t.name, "mapping": j.get("fields") or {}, "metricMap": j.get("metricMap") or {},
            "unitMap": j.get("unitMap") or {}, "createdBy": names.get(t.createdById), "updatedAt": _iso(t.updatedAt)}


async def _save_template(db: AsyncSession, ctx: EsgCtx, name: str, fields: dict, metric_map: dict, unit_map: dict) -> M.LegacyImportTemplate:
    t = (await db.execute(select(M.LegacyImportTemplate).where(M.LegacyImportTemplate.partition == ctx.partition,
                                                                M.LegacyImportTemplate.name == name.strip()))).scalar_one_or_none()
    payload = {"fields": fields, "metricMap": metric_map, "unitMap": unit_map}
    if t is None:
        t = M.LegacyImportTemplate(partition=ctx.partition, name=name.strip(), mappingJson=payload, createdById=ctx.user.id)
        db.add(t)
    else:
        t.mappingJson = payload
    await db.flush()
    await audit(db, ctx.partition, ctx.user, "MIGRATION_TEMPLATE_SAVE", "LegacyImportTemplate", t.id, {"name": t.name})
    return t


def _check_map(fields: dict[str, str | None], metric_map: dict[str, str], columns: list[str] | None) -> None:
    unknown = [k for k in fields if k not in TARGET_FIELDS]
    if unknown:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"Unknown target {noun(len(unknown), 'field')}: {', '.join(unknown)}")
    if columns is not None:
        missing = [f for f in REQUIRED_FIELDS if not fields.get(f)]
        if missing:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"Map a source column to: {', '.join(missing)}")
        bad = [c for c in fields.values() if c and c not in columns]
        if bad:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"{noun(len(bad), 'Column', 'Columns')} not in this file: {', '.join(bad)}")
    bad_m = [m for m in metric_map.values() if m and m not in METRIC_BY_CODE]
    if bad_m:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"Unknown metric {noun(len(bad_m), 'code')}: {', '.join(bad_m)}")


@router.get("/migration/templates")
async def list_templates(ctx: EsgCtx = Depends(IMPORT), db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(M.LegacyImportTemplate).where(M.LegacyImportTemplate.partition == ctx.partition)
                             .order_by(M.LegacyImportTemplate.name))).scalars().all()
    names = await user_names(db, {t.createdById for t in rows})
    return [_tpl_out(t, names) for t in rows]


@router.post("/migration/templates")
async def create_template(body: TemplateIn, ctx: EsgCtx = Depends(IMPORT), db: AsyncSession = Depends(get_db)):
    _check_map(body.mapping, body.metricMap, None)
    t = await _save_template(db, ctx, body.name, body.mapping, body.metricMap, body.unitMap)
    await db.commit()
    await db.refresh(t)
    return _tpl_out(t, await user_names(db, {t.createdById}))


class MappingIn(BaseModel):
    mapping: dict[str, str | None]
    metricMap: dict[str, str] = Field(default_factory=dict)
    unitMap: dict[str, str] = Field(default_factory=dict)
    templateName: str | None = Field(None, max_length=120)


@router.post("/migration/batches/{bid}/mapping")
async def set_mapping(bid: str, body: MappingIn, ctx: EsgCtx = Depends(IMPORT), db: AsyncSession = Depends(get_db)):
    b = await _batch(db, ctx, bid)
    if b.status == "IMPORTED":
        raise HTTPException(status.HTTP_409_CONFLICT, "This batch has already been imported")
    _check_map(body.mapping, body.metricMap, b.columns)
    metric_map = {k: v for k, v in body.metricMap.items() if v}
    b.mappingJson = {"fields": {k: v for k, v in body.mapping.items() if v}, "metricMap": metric_map, "unitMap": body.unitMap}
    b.status = "UPLOADED"
    b.validCount = b.errorCount = 0
    await db.execute(delete(M.LegacyImportRow).where(M.LegacyImportRow.batchId == b.id))
    tpl = None
    if body.templateName and body.templateName.strip():
        tpl = await _save_template(db, ctx, body.templateName, b.mappingJson["fields"], metric_map, body.unitMap)
        b.templateId = tpl.id
    await audit(db, ctx.partition, ctx.user, "MIGRATION_MAPPING", "LegacyImportBatch", b.id,
                {"fields": b.mappingJson["fields"], "metrics": len(metric_map), "template": tpl.name if tpl else None})
    await db.commit()
    await db.refresh(b)
    if tpl is not None:
        await db.refresh(tpl)
    out = await _batch_out(db, b, detail=True)
    out["template"] = {"id": tpl.id, "name": tpl.name} if tpl else None
    return out


@router.post("/migration/batches/{bid}/validate")
async def validate_batch(bid: str, ctx: EsgCtx = Depends(IMPORT), db: AsyncSession = Depends(get_db)):
    b = await _batch(db, ctx, bid)
    if b.status == "IMPORTED":
        raise HTTPException(status.HTTP_409_CONFLICT, "This batch has already been imported")
    mj = b.mappingJson or {}
    fields, metric_map, unit_map = mj.get("fields") or {}, mj.get("metricMap") or {}, mj.get("unitMap") or {}
    if any(not fields.get(f) for f in REQUIRED_FIELDS):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Save the column mapping first")
    sites = await site_map(db, ctx.partition)
    by_code = {s["code"].lower(): s for s in sites.values()}
    by_name = {s["name"].lower(): s for s in sites.values()}
    periods = {p.periodMonth: p for p in (await db.execute(select(M.EsgReportingPeriod).where(M.EsgReportingPeriod.partition == ctx.partition))).scalars()}
    await db.execute(delete(M.LegacyImportRow).where(M.LegacyImportRow.batchId == b.id))
    valid = err = 0
    by_metric: Counter = Counter()
    by_error: Counter = Counter()
    fys: set[str] = set()
    for i, raw in enumerate(b.rawRowsJson or [], start=1):
        errors: list[dict] = []
        site_raw = str(raw.get(fields["site"], "")).strip()
        s = by_code.get(site_raw.lower()) or by_name.get(site_raw.lower())
        if not s:
            errors.append({"field": "site", "code": "UNKNOWN_SITE", "message": f"Site '{site_raw}' does not exist in {ctx.setting.companyName}"})
        elif not ctx.can_see_site(s["id"]):
            errors.append({"field": "site", "code": "OUT_OF_SCOPE", "message": f"Site '{site_raw}' is outside your ESG scope"})
        month = parse_period(raw.get(fields["period"]))
        if month is None:
            errors.append({"field": "period", "code": "BAD_PERIOD", "message": f"Period '{raw.get(fields['period'])}' is not a month (e.g. Apr-2022)"})
        elif month > date.today():
            errors.append({"field": "period", "code": "FUTURE_PERIOD", "message": f"{month:%b %Y} is in the future"})
        elif month in periods and periods[month].status in (M.PERIOD_LOCKED, M.PERIOD_RESTATED):
            errors.append({"field": "period", "code": "PERIOD_LOCKED",
                           "message": f"423 Locked — {month:%b %Y} is {periods[month].status.lower()}; locked periods change only through a restatement"})
        label = str(raw.get(fields["metric"], "")).strip()
        code = metric_map.get(label)
        meta = METRIC_BY_CODE.get(code) if code else None
        if not meta:
            errors.append({"field": "metric", "code": "UNMAPPED_METRIC", "message": f"Parameter '{label}' is not mapped to a portal metric"})
        vtxt = str(raw.get(fields["value"], "")).strip().replace(",", "")
        value = None
        try:
            value = float(vtxt)
            if value != value or value in (float("inf"), float("-inf")):
                raise ValueError
        except ValueError:
            errors.append({"field": "value", "code": "NOT_NUMERIC", "message": f"Value '{raw.get(fields['value'])}' is not a number"})
            value = None
        if value is not None and value < 0 and meta and not meta.get("allowNegative"):
            errors.append({"field": "value", "code": "NEGATIVE", "message": "Negative values are not allowed for this metric"})
        unit_raw = str(raw.get(fields["unit"], "")).strip()
        unit = conv = None
        if meta:
            unit = resolve_unit(unit_raw, meta["unit"], unit_map)
            if unit is None:
                errors.append({"field": "unit", "code": "BAD_UNIT",
                               "message": f"Unit '{unit_raw}' cannot be converted to {meta['unit']} (allowed: {', '.join(allowed_units(meta['unit']))})"})
            elif value is not None:
                try:
                    conv = to_canonical(value, unit, meta["unit"])
                except UnitError as e:
                    errors.append({"field": "unit", "code": "BAD_UNIT", "message": str(e)})
        evidence = str(raw.get(fields["evidence"], "")).strip() if fields.get("evidence") else ""
        parsed = None
        if not errors:
            parsed = {"plantId": s["id"], "siteCode": s["code"], "siteName": s["name"], "month": month.isoformat(), "metricCode": code,
                      "metricName": meta["name"], "value": value, "unit": unit, "canonicalValue": conv.value, "canonicalUnit": conv.unit,
                      "conversionNote": conv.note, "evidence": evidence or None}
            valid += 1
            by_metric[code] += 1
            fys.add(fy_of(month))
        else:
            err += 1
            for e in errors:
                by_error[e["code"]] += 1
        db.add(M.LegacyImportRow(batchId=b.id, rowNo=i, dataJson={"raw": raw, "parsed": parsed}, status="VALID" if not errors else "ERROR",
                                 errors=errors or None))
    summary = {"rows": b.rowCount, "valid": valid, "errors": err, "byMetric": dict(by_metric), "byError": dict(by_error), "fys": sorted(fys),
               "validatedAt": _now().isoformat()}
    b.validCount, b.errorCount, b.status = valid, err, "VALIDATED"
    b.mappingJson = {**mj, "summary": summary}
    await audit(db, ctx.partition, ctx.user, "MIGRATION_VALIDATE", "LegacyImportBatch", b.id, summary)
    await db.commit()
    await db.refresh(b)
    err_rows = (await db.execute(select(M.LegacyImportRow).where(M.LegacyImportRow.batchId == b.id, M.LegacyImportRow.status == "ERROR")
                                 .order_by(M.LegacyImportRow.rowNo).limit(200))).scalars().all()
    return {"batch": await _batch_out(db, b), "summary": summary, "errorRows": [_row_out(r) for r in err_rows]}


@router.post("/migration/batches/{bid}/import")
async def import_batch(bid: str, ctx: EsgCtx = Depends(IMPORT), db: AsyncSession = Depends(get_db)):
    b = await _batch(db, ctx, bid)
    if b.status == "IMPORTED":
        raise HTTPException(status.HTTP_409_CONFLICT, "This batch has already been imported")
    if b.status != "VALIDATED":
        raise HTTPException(status.HTTP_409_CONFLICT, "Validate the batch before importing")
    rows = (await db.execute(select(M.LegacyImportRow).where(M.LegacyImportRow.batchId == b.id, M.LegacyImportRow.status == "VALID")
                             .order_by(M.LegacyImportRow.rowNo))).scalars().all()
    months = sorted({date.fromisoformat(r.dataJson["parsed"]["month"]) for r in rows})
    periods = {p.periodMonth: p for p in (await db.execute(select(M.EsgReportingPeriod).where(
        M.EsgReportingPeriod.partition == ctx.partition, M.EsgReportingPeriod.periodMonth.in_(months or [date(1900, 1, 1)])))).scalars()}
    created_periods = []
    for m in months:
        if m not in periods:
            p = M.EsgReportingPeriod(partition=ctx.partition, fy=fy_of(m), periodMonth=m, status=M.PERIOD_OPEN)
            db.add(p)
            periods[m] = p
            created_periods.append(m.isoformat())
    await db.flush()
    current = {(r.plantId, r.periodMonth, r.metricCode): r for r in (await db.execute(select(M.EsgActivityRecord).where(
        M.EsgActivityRecord.partition == ctx.partition, M.EsgActivityRecord.isCurrent.is_(True),
        M.EsgActivityRecord.periodMonth.in_(months or [date(1900, 1, 1)])))).scalars()}
    now = _now()
    imported = unchanged = refused = 0
    fys: set[str] = set()
    pending: list[tuple[M.LegacyImportRow, M.EsgActivityRecord]] = []
    for row in rows:
        p = row.dataJson["parsed"]
        m = date.fromisoformat(p["month"])
        period = periods[m]
        if period.status in (M.PERIOD_LOCKED, M.PERIOD_RESTATED):  # 423-style row refusal
            row.status = "ERROR"
            row.errors = [{"field": "period", "code": "PERIOD_LOCKED",
                           "message": f"423 Locked — {m:%b %Y} is {period.status.lower()}; locked periods change only through a restatement"}]
            refused += 1
            continue
        key = (p["plantId"], m, p["metricCode"])
        prev = current.get(key)
        if prev and prev.value == p["value"] and prev.unit == p["unit"] and prev.sourceType == "IMPORT" and (prev.sourceRef or None) == p["evidence"] \
                and prev.status == M.REC_APPROVED:
            row.status, row.recordId = "IMPORTED", prev.id
            row.dataJson = {**row.dataJson, "note": "Unchanged — identical to the current imported record"}
            unchanged += 1
            continue
        rec = M.EsgActivityRecord(
            partition=ctx.partition, plantId=p["plantId"], periodId=period.id, periodMonth=m, metricCode=p["metricCode"],
            value=p["value"], unit=p["unit"], normalisedValue=p["canonicalValue"], normalisedUnit=p["canonicalUnit"],
            conversionNote=p["conversionNote"], sourceType="IMPORT", sourceRef=p["evidence"], makerId=ctx.user.id,
            status=M.REC_APPROVED, comment=f"Legacy import: {b.fileName} row {row.rowNo}",
            reviewComment="Imported from a previous tool's export; reconciled against the previously filed report.",
            version=(prev.version + 1) if prev else 1, supersedesId=prev.id if prev else None, isCurrent=True,
            importBatchId=b.id, createdAt=now, submittedAt=now, reviewedAt=now)
        if prev:
            prev.isCurrent = False
            prev.status = M.REC_SUPERSEDED
        db.add(rec)
        current[key] = rec
        row.status = "IMPORTED"
        pending.append((row, rec))
        imported += 1
        fys.add(fy_of(m))
    await db.flush()
    for row, rec in pending:
        row.recordId = rec.id
    b.importedCount = imported + unchanged
    b.errorCount = b.errorCount + refused
    b.validCount = b.validCount - refused
    b.status = "IMPORTED"
    await audit(db, ctx.partition, ctx.user, "MIGRATION_IMPORT", "LegacyImportBatch", b.id,
                {"imported": imported, "unchanged": unchanged, "refusedLocked": refused, "periodsCreated": created_periods, "fys": sorted(fys)})
    run_info = None
    if imported:
        all_fys = await _all_fys(db, ctx.partition)
        try:
            run, _res, ih, oh = await run_calculation(db, ctx.partition, all_fys, ctx.user.id, title=f"Calculation after the legacy import of {b.fileName}")
        except RestatementRequired as e:
            # the records are in; the calculation waits for the restatement run a factor change asked for
            run_info = {"runId": None, "skipped": str(e), "fys": e.fys}
        else:
            await audit(db, ctx.partition, ctx.user, "CALC_RUN", "EsgCalculationRun", run.id, {"fys": all_fys, "outputsHash": oh, "trigger": "MIGRATION"})
            run_info = {"runId": run.id, "inputsHash": ih, "outputsHash": oh, "fys": all_fys}
    await db.commit()
    await db.refresh(b)
    return {"batch": await _batch_out(db, b), "imported": imported, "unchanged": unchanged, "refusedLocked": refused,
            "periodsCreated": created_periods, "fys": sorted(fys) or (b.mappingJson or {}).get("summary", {}).get("fys", []), "calc": run_info}


_FACTOR_DEPENDENT = ("GHG_", "ENERGY_")
TOLERANCE_PCT = 0.5


@router.get("/migration/reconciliation")
async def reconciliation(fy: str | None = None, ctx: EsgCtx = Depends(IMPORT), db: AsyncSession = Depends(get_db)):
    filed_all = (await db.execute(select(M.FiledDisclosureValue).where(M.FiledDisclosureValue.partition == ctx.partition))).scalars().all()
    fys = sorted({f.fy for f in filed_all})
    if fy is None:
        fy = fys[-1] if fys else None
    filed = sorted([f for f in filed_all if f.fy == fy], key=lambda f: list(RESULTS).index(f.resultCode) if f.resultCode in RESULTS else 999)
    run = await _run_for_fy(db, ctx.partition, fy) if fy else None
    res = await _fy_totals(db, ctx.partition, [fy], [f.resultCode for f in filed]) if fy else {}
    rows, summary = [], Counter()
    for f in filed:
        r = res.get((fy, f.resultCode))
        unit = f.unit or RESULTS.get(f.resultCode, ("", ""))[1]
        computed = r.value if (r and r.computable) else None
        note = None
        if r is None:
            note = "No figure for this FY — import or enter the activity data first."
        elif not r.inputRecordIds:
            computed, note = None, "No activity data for this FY in the portal."
        elif f.resultCode.startswith(_FACTOR_DEPENDENT) and not r.factorIds and (r.value or 0) == 0:
            computed, note = None, f"No emission-factor set covers {fy}; this figure cannot be recomputed from the imported activity data."
        elif computed is None:
            note = r.note or "Cannot be computed."
        delta = delta_pct = None
        if computed is None:
            st = "MISSING"
        else:
            delta = computed - f.value
            delta_pct = (delta * 100 / f.value) if f.value else (0.0 if computed == 0 else None)
            st = "MATCH" if (delta_pct is not None and abs(delta_pct) <= TOLERANCE_PCT) else "MISMATCH"
        summary[st] += 1
        rows.append({"resultCode": f.resultCode, "label": result_label(f.resultCode), "unit": unit, "filedValue": f.value,
                     "filedSource": f.source, "computedValue": computed, "resultId": r.id if r else None,
                     "delta": None if delta is None else round(delta, 6), "deltaPct": None if delta_pct is None else round(delta_pct, 3),
                     "status": st, "note": note})
    return {"fy": fy, "availableFys": fys, "tolerancePct": TOLERANCE_PCT, "runId": run.id if run else None,
            "summary": {"MATCH": summary["MATCH"], "MISMATCH": summary["MISMATCH"], "MISSING": summary["MISSING"]}, "rows": rows}
