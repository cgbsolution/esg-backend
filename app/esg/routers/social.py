"""Social and governance (WS6), behind ``ff_social``.

* ``/forms``: the BRSR social and governance forms, one per table, a year at a time:
  draft, submit, then approve or return as a whole (maker ≠ checker).
* ``/policies`` and ``/policy-matrix``: the policy register and the BRSR Section B
  policy and management process matrix built from it; ``/policy-answers``: the
  Section B answers kept per year beside the register (questions 5 to 9 and 12).
* ``/safeops360``: the live safety feed: the state of each month, the syncs, a
  sync now, the link settings, and (for the demo instance only) the controls that
  stand in for people working in SafeOps360.
"""

from __future__ import annotations

from datetime import date, datetime, timezone

import hashlib
import mimetypes

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import get_db

from .. import models as M
from ..access import EsgCtx, audit, client_ip, fy_of, require_esg
from ..common import parse_month, site_map, store_bytes, user_names
from ..flags import need_flag
from ..models_social import (FREQUENCIES, POLICY_ACTIVE, POLICY_RETIRED, PRINCIPLES, REVIEWERS,
                             MockSafeOps360Hours, MockSafeOps360Incident, MockSafeOps360Instance, MockSafeOps360Signoff, EsgPolicy,
                             EsgSafeOpsLink, EsgSafeOpsMonth, EsgSafeOpsSync)
from ..safeops360 import client as K
from ..safeops360 import mock as SM
from ..safeops360 import sync as SY
from ..social import catalog as C
from ..social import forms as F
from ..social import policies as PM
from ..social.policies import policy_matrix
from .connectors import cron_words

router = APIRouter(prefix="/api/esg/social", tags=["esg-social"])


def _dep(perm: str | None):
    dep = require_esg(perm)

    async def inner(ctx: EsgCtx = Depends(dep)) -> EsgCtx:
        need_flag(ctx, "ff_social")
        return ctx
    return inner


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _fy(fy: str | None) -> str:
    if fy is None:
        return fy_of(_now().date())
    if not fy.startswith("FY ") or len(fy) != 10:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "fy looks like FY 2025-26")
    return fy


def _lang(lang: str | None, ctx: EsgCtx) -> str:
    want = lang or (ctx.setting.defaultLocale if getattr(ctx.setting, "defaultLocale", None) else "en")
    return want if want in C.LANGS else "en"


async def _corp(db: AsyncSession, ctx: EsgCtx) -> str:
    plant = await F.corporate_site(db, ctx.partition)
    if not ctx.can_see_site(plant):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "The company-wide forms are filed at the corporate office, which is not one of your sites.")
    return plant


# ── forms ───────────────────────────────────────────────────────────────────
@router.get("/forms")
async def forms(fy: str | None = None, lang: str | None = None, ctx: EsgCtx = Depends(_dep("ESG.READ")), db: AsyncSession = Depends(get_db)):
    fy, lang = _fy(fy), _lang(lang, ctx)
    states = await F.load_all(db, ctx.partition, fy)
    period = states[0].period if states else None
    return {"fy": fy, "catalogue": C.VERSION, "month": F.form_month(fy).isoformat(), "periodStatus": period.status if period else None,
            "principles": [{"key": k, "label": v} for k, v in C.PRINCIPLES],
            "forms": [{"key": s.table.key, "brsr": s.table.brsr, "principle": s.table.principle, "title": C.pick(s.table.title, lang),
                       "owner": s.table.owner, "gri": list(s.table.gri), "indicator": s.table.indicator, "feed": s.table.feed,
                       "status": s.status() if not s.table.feed else "FEED", "counts": s.counts()} for s in states]}


@router.get("/forms/{key}")
async def form(key: str, fy: str | None = None, lang: str | None = None, ctx: EsgCtx = Depends(_dep("ESG.READ")),
               db: AsyncSession = Depends(get_db)):
    fy, lang, t = _fy(fy), _lang(lang, ctx), F.table(key)
    s = await F.load(db, ctx.partition, fy, t)
    values, _ = await F.year_values(db, ctx.partition, fy, drafts=s)
    names = await user_names(db, {r.makerId for r in s.records.values()} | {r.checkerId for r in s.records.values()})
    plant = s.plant
    out = F.form_out(s, lang, values, names)
    out["canEdit"] = ctx.has("ESG.ENTER") and ctx.can_see_site(plant) and not out["locked"] and not t.feed
    out["canReview"] = ctx.has("ESG.CHECK") and ctx.can_see_site(plant) and not out["locked"]
    from ..models_quality import REASON_CODES

    out["reasonCodes"] = [{"code": k, "label": v} for k, v in REASON_CODES.items()]
    return out


class FormIn(BaseModel):
    fy: str
    values: dict[str, float | None] = Field(default_factory=dict)
    comment: str | None = None


class ReviewIn(BaseModel):
    fy: str
    action: str = Field(pattern="^(approve|return)$")
    comment: str | None = None
    reasonCode: str | None = None
    justification: str | None = None


@router.post("/forms/{key}/draft")
async def form_draft(key: str, body: FormIn, ctx: EsgCtx = Depends(_dep("ESG.ENTER")), db: AsyncSession = Depends(get_db)):
    await _corp(db, ctx)
    s = await F.save_draft(db, ctx.partition, ctx.user, _fy(body.fy), F.table(key), body.values)
    await db.commit()
    return {"ok": True, "status": s.status(), "counts": s.counts()}


@router.post("/forms/{key}/submit")
async def form_submit(key: str, body: FormIn, ctx: EsgCtx = Depends(_dep("ESG.ENTER")), db: AsyncSession = Depends(get_db)):
    await _corp(db, ctx)
    s, filed = await F.submit(db, ctx.partition, ctx.user, _fy(body.fy), F.table(key), body.values, body.comment)
    await db.commit()
    return {"ok": True, "submitted": len(filed), "status": s.status(), "counts": s.counts()}


@router.post("/forms/{key}/review")
async def form_review(key: str, body: ReviewIn, ctx: EsgCtx = Depends(_dep("ESG.CHECK")), db: AsyncSession = Depends(get_db)):
    await _corp(db, ctx)
    try:
        s, n = await F.review(db, ctx.partition, ctx.user, _fy(body.fy), F.table(key), body.action, body.comment, body.reasonCode,
                              body.justification)
    except HTTPException as e:
        if isinstance(e.detail, dict) and e.detail.get("code") == "JUSTIFICATION_REQUIRED":
            await db.commit()  # keep the fresh scores
        raise
    await db.commit()
    return {"ok": True, ("approved" if body.action == "approve" else "returned"): n, "status": s.status()}


# ── policy register ─────────────────────────────────────────────────────────
class PolicyIn(BaseModel):
    name: str = Field(min_length=3, max_length=200)
    principles: list[str] = Field(min_length=1)
    ownerId: str | None = None
    ownerFunction: str | None = None
    boardApprovedOn: date | None = None
    lastReviewedOn: date | None = None
    nextReviewOn: date | None = None
    reviewedBy: str | None = None
    reviewFrequency: str | None = None
    evidenceId: str | None = None
    webLink: str | None = Field(default=None, max_length=500)
    translatedToProcedures: bool = False
    extendsToValueChain: bool = False
    standards: str | None = Field(default=None, max_length=2000)
    independentAssessment: bool = False
    assessor: str | None = None
    reason: str | None = None


POLICY_FIELDS = [f for f in PolicyIn.model_fields if f != "reason"]


def _policy_out(p: EsgPolicy, names: dict[str, str]) -> dict:
    return {"id": p.id, **{f: getattr(p, f) for f in POLICY_FIELDS}, "owner": names.get(p.ownerId), "status": p.status, "version": p.version,
            "boardApprovedOn": p.boardApprovedOn.isoformat() if p.boardApprovedOn else None,
            "lastReviewedOn": p.lastReviewedOn.isoformat() if p.lastReviewedOn else None,
            "nextReviewOn": p.nextReviewOn.isoformat() if p.nextReviewOn else None,
            "reviewOverdue": bool(p.status == POLICY_ACTIVE and p.nextReviewOn and p.nextReviewOn < _now().date()),
            "updatedAt": p.updatedAt.isoformat() if getattr(p, "updatedAt", None) else None}


def _snapshot(p: EsgPolicy) -> dict:
    return {f: (v.isoformat() if isinstance(v := getattr(p, f), date) else v) for f in POLICY_FIELDS} | {"status": p.status, "version": p.version}


async def _check_policy(db: AsyncSession, ctx: EsgCtx, body: PolicyIn) -> None:
    bad = [x for x in body.principles if x not in PRINCIPLES]
    if bad:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Principles are P1 to P9, not {', '.join(bad)}")
    if body.reviewedBy and body.reviewedBy not in REVIEWERS:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Reviewed by is one of {', '.join(REVIEWERS)}")
    if body.reviewFrequency and body.reviewFrequency not in FREQUENCIES:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Review frequency is one of {', '.join(FREQUENCIES)}")
    if body.independentAssessment and not (body.assessor or "").strip():
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Name the agency that assessed the policy independently")
    if body.lastReviewedOn and body.nextReviewOn and body.nextReviewOn < body.lastReviewedOn:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The next review comes after the last one")
    if body.webLink and not body.webLink.startswith(("https://", "http://")):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The web link starts with https://")
    if body.ownerId:
        from ..tenancy import tenant_user_ids

        if body.ownerId not in await tenant_user_ids(db, ctx.partition):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The owner is not a person of this company")
    if body.evidenceId:
        ev = await db.get(M.EsgEvidence, body.evidenceId)
        if ev is None or ev.partition != ctx.partition or ev.deletedAt is not None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The policy document was not found")


@router.get("/policies")
async def policies(include_retired: bool = False, ctx: EsgCtx = Depends(_dep("ESG.READ")), db: AsyncSession = Depends(get_db)):
    q = select(EsgPolicy).where(EsgPolicy.partition == ctx.partition)
    if not include_retired:
        q = q.where(EsgPolicy.status == POLICY_ACTIVE)
    rows = (await db.execute(q.order_by(EsgPolicy.name))).scalars().all()
    names = await user_names(db, {p.ownerId for p in rows})
    docs = {e.id: e for e in (await db.execute(select(M.EsgEvidence).where(
        M.EsgEvidence.partition == ctx.partition, M.EsgEvidence.id.in_([p.evidenceId for p in rows if p.evidenceId])))).scalars()}
    out = [_policy_out(p, names) | {"document": {"id": d.id, "name": d.originalName} if (d := docs.get(p.evidenceId or "")) else None}
           for p in rows]
    can_edit = ctx.has("ESG.REPORT")
    people = []
    if can_edit:
        from ..tenancy import tenant_user_ids

        people = sorted(({"id": i, "name": n} for i, n in (await user_names(db, await tenant_user_ids(db, ctx.partition))).items()),
                        key=lambda x: x["name"])
    return {"policies": out, "principles": list(PRINCIPLES), "reviewers": list(REVIEWERS), "frequencies": list(FREQUENCIES),
            "canEdit": can_edit, "people": people}


@router.post("/policies/document")
async def policy_document(request: Request, file: UploadFile = File(...), ctx: EsgCtx = Depends(_dep("ESG.REPORT")),
                          db: AsyncSession = Depends(get_db)):
    """Keep a policy's document (a PDF) as evidence of the company; the same file uploaded again is the stored copy."""
    content = await file.read()
    if not content:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "The file is empty")
    if len(content) > 15 * 1024 * 1024:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "Files up to 15 MB are accepted")
    mime = file.content_type or mimetypes.guess_type(file.filename or "")[0] or "application/octet-stream"
    if mime != "application/pdf":
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "Upload the policy as a PDF")
    sha = hashlib.sha256(content).hexdigest()
    same = (await db.execute(select(M.EsgEvidence).where(M.EsgEvidence.partition == ctx.partition, M.EsgEvidence.sha256 == sha,
                                                         M.EsgEvidence.deletedAt.is_(None)).limit(1))).scalar_one_or_none()
    if same is not None:
        return {"id": same.id, "name": same.originalName, "sha256": sha, "reused": True}
    plant = await F.corporate_site(db, ctx.partition)
    sha, key = store_bytes(ctx.partition, content, ".pdf")
    e = M.EsgEvidence(partition=ctx.partition, plantId=plant, storageKey=key, sha256=sha, sizeBytes=len(content), mimeType=mime,
                      originalName=file.filename or "policy.pdf", captureMethod="UPLOAD", capturedById=ctx.user.id, capturedAt=_now())
    db.add(e)
    await db.flush()
    await audit(db, ctx.partition, ctx.user, "EVIDENCE_UPLOAD", "EsgEvidence", e.id, {"sha256": sha, "use": "policy", "ip": client_ip(request)})
    await db.commit()
    return {"id": e.id, "name": e.originalName, "sha256": sha, "reused": False}


@router.post("/policies")
async def add_policy(body: PolicyIn, ctx: EsgCtx = Depends(_dep("ESG.REPORT")), db: AsyncSession = Depends(get_db)):
    await _check_policy(db, ctx, body)
    p = EsgPolicy(partition=ctx.partition, **{f: getattr(body, f) for f in POLICY_FIELDS}, status=POLICY_ACTIVE, version=1,
                  createdById=ctx.user.id)
    p.principles = sorted(set(body.principles), key=PRINCIPLES.index)
    db.add(p)
    await db.flush()
    await audit(db, ctx.partition, ctx.user, "POLICY_CREATE", "EsgPolicy", p.id, {"name": p.name}, after=_snapshot(p), reason=body.reason)
    await db.commit()
    return {"id": p.id}


@router.put("/policies/{pid}")
async def edit_policy(pid: str, body: PolicyIn, ctx: EsgCtx = Depends(_dep("ESG.REPORT")), db: AsyncSession = Depends(get_db)):
    p = await db.get(EsgPolicy, pid)
    if p is None or p.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Policy not found")
    if p.status != POLICY_ACTIVE:
        raise HTTPException(status.HTTP_409_CONFLICT, "A retired policy is kept as it was")
    await _check_policy(db, ctx, body)
    before = _snapshot(p)
    for f in POLICY_FIELDS:
        setattr(p, f, getattr(body, f))
    p.principles = sorted(set(body.principles), key=PRINCIPLES.index)
    after = _snapshot(p)
    if {k: v for k, v in after.items() if k != "version"} == {k: v for k, v in before.items() if k != "version"}:
        return {"id": p.id, "version": p.version, "changed": False}
    p.version += 1
    after["version"] = p.version
    await audit(db, ctx.partition, ctx.user, "POLICY_UPDATE", "EsgPolicy", p.id, {"name": p.name},
                before={k: v for k, v in before.items() if after.get(k) != v}, after={k: v for k, v in after.items() if before.get(k) != v},
                reason=body.reason)
    await db.commit()
    return {"id": p.id, "version": p.version, "changed": True}


class RetireIn(BaseModel):
    reason: str = Field(min_length=5)


@router.post("/policies/{pid}/retire")
async def retire_policy(pid: str, body: RetireIn, ctx: EsgCtx = Depends(_dep("ESG.REPORT")), db: AsyncSession = Depends(get_db)):
    p = await db.get(EsgPolicy, pid)
    if p is None or p.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Policy not found")
    if p.status == POLICY_RETIRED:
        raise HTTPException(status.HTTP_409_CONFLICT, "Already retired")
    p.status = POLICY_RETIRED
    await audit(db, ctx.partition, ctx.user, "POLICY_RETIRE", "EsgPolicy", p.id, {"name": p.name},
                before={"status": POLICY_ACTIVE}, after={"status": POLICY_RETIRED}, reason=body.reason)
    await db.commit()
    return {"ok": True}


@router.get("/policy-matrix")
async def policy_matrix_route(fy: str | None = None, ctx: EsgCtx = Depends(_dep("ESG.READ")), db: AsyncSession = Depends(get_db)):
    return await policy_matrix(db, ctx.partition, _fy(fy))


# ── Section B answers kept beside the register (questions 5 to 9 and 12) ─────
class PrincipleAnswerIn(BaseModel):
    fy: str
    commitments: str | None = Field(default=None, max_length=4000)
    performance: str | None = Field(default=None, max_length=4000)
    notCoveredReasons: list[str] = Field(default_factory=list)
    notCoveredOther: str | None = Field(default=None, max_length=2000)
    reason: str | None = None


class GovernanceIn(BaseModel):
    fy: str
    directorStatement: str | None = Field(default=None, max_length=8000)
    authorityName: str | None = Field(default=None, max_length=200)
    authorityDesignation: str | None = Field(default=None, max_length=200)
    authorityDin: str | None = Field(default=None, max_length=20)
    hasCommittee: bool | None = None
    committeeDetails: str | None = Field(default=None, max_length=4000)
    reason: str | None = None


def _clean(v):
    return (v.strip() or None) if isinstance(v, str) else v


async def _save_answer(db: AsyncSession, ctx: EsgCtx, row, new: bool, fields: tuple[str, ...], vals: dict, entity: str, detail: dict,
                       reason: str | None) -> dict:
    """Keep one Section B answer: version and audit like a policy edit; nothing is written when nothing changed."""
    before = {f: getattr(row, f) for f in fields} if not new else {}
    if not new and before == vals:
        return {"id": row.id, "version": row.version, "changed": False}
    if new and not any(v not in (None, []) for v in vals.values()):
        return {"id": None, "version": 0, "changed": False}
    for f, v in vals.items():
        setattr(row, f, v)
    row.updatedById = ctx.user.id
    if new:
        row.version = 1
        db.add(row)
        await db.flush()
        await audit(db, ctx.partition, ctx.user, f"{entity}_CREATE", type(row).__name__, row.id, detail,
                    after={**{k: v for k, v in vals.items() if v not in (None, [])}, "version": 1}, reason=reason)
    else:
        row.version += 1
        await audit(db, ctx.partition, ctx.user, f"{entity}_UPDATE", type(row).__name__, row.id, detail,
                    before={**{k: v for k, v in before.items() if vals[k] != v}, "version": row.version - 1},
                    after={**{k: v for k, v in vals.items() if before[k] != v}, "version": row.version}, reason=reason)
    await db.commit()
    return {"id": row.id, "version": row.version, "changed": True}


@router.get("/policy-answers")
async def policy_answers(fy: str | None = None, ctx: EsgCtx = Depends(_dep("ESG.READ")), db: AsyncSession = Depends(get_db)):
    out = await PM.answers(db, ctx.partition, _fy(fy))
    names = await user_names(db, {p["updatedById"] for p in out["principles"]} | {out["governance"]["updatedById"]})
    for a in [*out["principles"], out["governance"]]:
        a["updatedBy"] = names.get(a.pop("updatedById") or "")
    return out | {"canEdit": ctx.has("ESG.REPORT")}


@router.put("/policy-answers/principles/{principle}")
async def save_principle_answer(principle: str, body: PrincipleAnswerIn, ctx: EsgCtx = Depends(_dep("ESG.REPORT")),
                                db: AsyncSession = Depends(get_db)):
    if principle not in PRINCIPLES:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Principles are P1 to P9")
    fy = _fy(body.fy)
    bad = [r for r in body.notCoveredReasons if r not in PM.NOT_COVERED_REASONS]
    if bad:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Reasons are {', '.join(PM.NOT_COVERED_REASONS)}, not {', '.join(bad)}")
    vals = {"commitments": _clean(body.commitments), "performance": _clean(body.performance),
            "notCoveredReasons": [r for r in PM.NOT_COVERED_REASONS if r in body.notCoveredReasons], "notCoveredOther": _clean(body.notCoveredOther)}
    if "OTHER" in vals["notCoveredReasons"] and not vals["notCoveredOther"]:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Say what the other reason is")
    if vals["notCoveredOther"] and "OTHER" not in vals["notCoveredReasons"]:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Choose 'any other reason' to give one in words")
    if vals["notCoveredReasons"] and (await PM.register(db, ctx.partition, fy))[1][principle]:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                            f"A policy covers {principle} at the end of {fy}, so question 12 does not apply to it")
    row = (await db.execute(select(PM.EsgPolicyPrinciple).where(PM.EsgPolicyPrinciple.partition == ctx.partition, PM.EsgPolicyPrinciple.fy == fy,
                                                               PM.EsgPolicyPrinciple.principle == principle))).scalar_one_or_none()
    new = row is None
    if new:
        row = PM.EsgPolicyPrinciple(partition=ctx.partition, fy=fy, principle=principle)
    return await _save_answer(db, ctx, row, new, PM.PRINCIPLE_FIELDS, vals, "POLICY_ANSWER", {"fy": fy, "principle": principle}, _clean(body.reason))


@router.put("/policy-answers/governance")
async def save_governance_answer(body: GovernanceIn, ctx: EsgCtx = Depends(_dep("ESG.REPORT")), db: AsyncSession = Depends(get_db)):
    fy = _fy(body.fy)
    vals = {f: _clean(getattr(body, f)) for f in PM.GOVERNANCE_FIELDS}
    if vals["authorityDin"] and not (vals["authorityDin"].isdigit() and len(vals["authorityDin"]) == 8):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "A DIN is 8 digits")
    if vals["hasCommittee"] and not vals["committeeDetails"]:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Give the committee's details: its name, members and how often it meets")
    if not vals["hasCommittee"]:
        vals["committeeDetails"] = None
    row = (await db.execute(select(PM.EsgPolicyGovernance).where(PM.EsgPolicyGovernance.partition == ctx.partition,
                                                                PM.EsgPolicyGovernance.fy == fy))).scalar_one_or_none()
    new = row is None
    if new:
        row = PM.EsgPolicyGovernance(partition=ctx.partition, fy=fy)
    return await _save_answer(db, ctx, row, new, PM.GOVERNANCE_FIELDS, vals, "POLICY_GOVERNANCE", {"fy": fy}, _clean(body.reason))


# ── SafeOps360 ──────────────────────────────────────────────────────────────
_SYNC_BY = {"SCHEDULE": "Schedule", "SEED": "First load"}


def _sync_out(s: EsgSafeOpsSync, names: dict[str, str], *, full: bool = False) -> dict:
    d = {"id": s.id, "trigger": s.trigger, "by": names.get(s.triggeredById) if s.triggeredById else _SYNC_BY.get(s.trigger, s.trigger.title()),
         "startedAt": s.startedAt.isoformat(), "finishedAt": s.finishedAt.isoformat() if s.finishedAt else None, "status": s.status,
         "from": s.fromMonth.isoformat(), "to": s.toMonth.isoformat(), "error": s.error, "counts": s.countsJson or {},
         "payloadSha256": s.payloadSha256}
    if full:
        d["outcomes"] = s.outcomesJson or []
    return d


async def _link(db: AsyncSession, ctx: EsgCtx) -> EsgSafeOpsLink:
    ln = await SY.get_link(db, ctx.partition)
    if ln is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "SafeOps360 is not connected for this company")
    return ln


@router.get("/safeops360")
async def safeops360(ctx: EsgCtx = Depends(_dep("ESG.READ")), db: AsyncSession = Depends(get_db)):
    ln = await SY.get_link(db, ctx.partition)
    if ln is None:
        return {"connected": False}
    months = (await db.execute(select(EsgSafeOpsMonth).where(EsgSafeOpsMonth.partition == ctx.partition)
                               .order_by(EsgSafeOpsMonth.periodMonth.desc()))).scalars().all()
    periods = {p.periodMonth: p.status for p in (await db.execute(select(M.EsgReportingPeriod).where(
        M.EsgReportingPeriod.partition == ctx.partition))).scalars()}
    blockers = {i.periodMonth for i in (await db.execute(select(M.EsgDataQualityIssue).where(
        M.EsgDataQualityIssue.partition == ctx.partition, M.EsgDataQualityIssue.ruleCode == "DQ.SAFEOPS360_UNAVAILABLE",
        M.EsgDataQualityIssue.status == M.DQ_OPEN))).scalars()}
    syncs = (await db.execute(select(EsgSafeOpsSync).where(EsgSafeOpsSync.partition == ctx.partition)
                              .order_by(EsgSafeOpsSync.startedAt.desc()).limit(20))).scalars().all()
    waiting = (await db.execute(select(func.count()).select_from(M.EsgDataTask).join(
        M.EsgActivityRecord, M.EsgActivityRecord.id == M.EsgDataTask.currentRecordId).where(
        M.EsgDataTask.partition == ctx.partition, M.EsgDataTask.status == M.TASK_SUBMITTED, M.EsgActivityRecord.makerId == SY.MAKER))).scalar_one()
    restatements = (await db.execute(select(M.EsgRestatement).where(
        M.EsgRestatement.partition == ctx.partition, M.EsgRestatement.origin == "safeops360", M.EsgRestatement.status == "REQUESTED")
        .order_by(M.EsgRestatement.periodMonth, M.EsgRestatement.plantId))).scalars().all()
    groups: dict[str, dict] = {}
    sites = await site_map(db, ctx.partition)
    for x in restatements:
        g = groups.setdefault(x.groupKey or x.id, {"id": x.id, "periodMonth": x.periodMonth.isoformat(), "site": sites.get(x.plantId, {}).get("code"),
                                                   "figures": []})
        g["figures"].append({"metricCode": x.metricCode, "metric": _metric_name(x.metricCode), "newValue": x.newValue, "unit": x.newUnit})
    names = await user_names(db, {s.triggeredById for s in syncs})
    mock = ln.baseUrl.startswith(K.MOCK_SCHEME)
    inst = (await db.execute(select(MockSafeOps360Instance).where(MockSafeOps360Instance.partition == ctx.partition))).scalar_one_or_none() if mock else None
    return {"connected": True, "enabled": ln.enabled, "autoApprove": ln.autoApprove, "schedule": ln.schedule, "scheduleText": cron_words(ln.schedule),
            "tenantRef": ln.tenantRef,
            "mock": mock, "instanceUp": inst.available if inst else None, "baseUrl": None if mock else ln.baseUrl, "webUrl": ln.webUrl,
            "keyId": ln.keyId, "secretSet": bool(K.secret_for(ln.credentialsRef, mock=False)), "secretName": K.env_name(ln.credentialsRef),
            "months": [{"month": m.periodMonth.isoformat(), "status": m.status, "periodStatus": periods.get(m.periodMonth),
                        "lastAttemptAt": m.lastAttemptAt.isoformat(), "lastSuccessAt": m.lastSuccessAt.isoformat() if m.lastSuccessAt else None,
                        "error": m.error, "approvedInSource": m.approvedInSource, "blocker": m.periodMonth in blockers} for m in months],
            "waitingReview": waiting, "restatements": list(groups.values()),
            "syncs": [_sync_out(s, names) for s in syncs],
            "canSync": ctx.has("ESG.CLOSE"), "canConfigure": ctx.has("ESG.ADMIN"), "canDemo": mock and ctx.has("ESG.ADMIN")}


def _metric_name(code: str) -> str:
    from ..catalog import METRIC_BY_CODE

    return METRIC_BY_CODE.get(code, {}).get("name", code)


@router.get("/safeops360/syncs/{sid}")
async def safeops360_sync(sid: str, ctx: EsgCtx = Depends(_dep("ESG.READ")), db: AsyncSession = Depends(get_db)):
    s = await db.get(EsgSafeOpsSync, sid)
    if s is None or s.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Sync not found")
    return _sync_out(s, await user_names(db, {s.triggeredById}), full=True)


class SyncIn(BaseModel):
    months: list[str] | None = None


@router.post("/safeops360/sync")
async def safeops360_sync_now(body: SyncIn, ctx: EsgCtx = Depends(_dep("ESG.CLOSE")), db: AsyncSession = Depends(get_db)):
    await _link(db, ctx)
    months = [parse_month(m) for m in body.months] if body.months else None
    try:
        s = await SY.sync(db, ctx.partition, trigger="MANUAL", user=ctx.user, months=months)
    except SY.SyncError as e:
        raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from e
    await db.commit()
    return _sync_out(s, {ctx.user.id: ctx.user.name}, full=True)


class LinkIn(BaseModel):
    enabled: bool
    autoApprove: bool
    schedule: str | None = None
    reason: str | None = None


@router.put("/safeops360/link")
async def safeops360_link(body: LinkIn, ctx: EsgCtx = Depends(_dep("ESG.ADMIN")), db: AsyncSession = Depends(get_db)):
    ln = await _link(db, ctx)
    if body.schedule:
        from .. import jobs

        try:
            jobs.last_due(body.schedule, _now())
        except Exception as e:  # noqa: BLE001
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The schedule is a cron line, e.g. 30 6 * * *") from e
    before = {"enabled": ln.enabled, "autoApprove": ln.autoApprove, "schedule": ln.schedule}
    ln.enabled, ln.autoApprove, ln.schedule = body.enabled, body.autoApprove, body.schedule
    after = {"enabled": ln.enabled, "autoApprove": ln.autoApprove, "schedule": ln.schedule}
    if before != after:
        await audit(db, ctx.partition, ctx.user, "CONFIG_CHANGE", "EsgSafeOpsLink", ln.id, {"setting": "safeops360"},
                    before=before, after=after, reason=body.reason)
    await db.commit()
    return after


@router.get("/safeops360/incidents/{ref}")
async def safeops360_incident(ref: str, ctx: EsgCtx = Depends(_dep("ESG.READ")), db: AsyncSession = Depends(get_db)):
    """One incident, read from SafeOps360 itself (what a lineage deep link opens)."""
    ln = await _link(db, ctx)
    try:
        inc = await K.get_json(base_url=ln.baseUrl, tenant=ln.tenantRef, key_id=ln.keyId, credentials_ref=ln.credentialsRef,
                               path=f"/api/v1/incidents/{ref}", params={})
    except K.Unavailable as e:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, f"SafeOps360 could not be reached: {e}") from e
    except K.Refused as e:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"SafeOps360 has no incident {ref}") from e
    used = (await db.execute(select(M.EsgActivityRecord).where(
        M.EsgActivityRecord.partition == ctx.partition, M.EsgActivityRecord.origin == "safeops360",
        M.EsgActivityRecord.periodMonth == date.fromisoformat(inc["date"]).replace(day=1)))).scalars().all()
    sites = await site_map(db, ctx.partition)
    entries = [{"recordId": r.id, "metricCode": r.metricCode, "metric": _metric_name(r.metricCode), "value": r.value, "status": r.status,
                "isCurrent": r.isCurrent, "version": r.version, "site": sites.get(r.plantId, {}).get("code")}
               for r in used if any(i.get("ref") == ref for i in (r.sourceDetailJson or {}).get("incidents", []))]
    return {"incident": inc, "entries": sorted(entries, key=lambda e: (e["metricCode"], -e["version"])),
            "openInSafeOps360": None if ln.baseUrl.startswith(K.MOCK_SCHEME) else SY.incident_url(ln, ref)}


# ── the demo SafeOps360 instance: people working in SafeOps360 ──────────────
async def _demo(db: AsyncSession, ctx: EsgCtx) -> EsgSafeOpsLink:
    ln = await _link(db, ctx)
    if not ln.baseUrl.startswith(K.MOCK_SCHEME):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Only the demo SafeOps360 instance can be changed from here")
    return ln


@router.get("/safeops360/demo/incidents")
async def demo_incidents(month: str, site: str | None = None, ctx: EsgCtx = Depends(_dep("ESG.ADMIN")), db: AsyncSession = Depends(get_db)):
    await _demo(db, ctx)
    m = parse_month(month)
    q = select(MockSafeOps360Incident).where(MockSafeOps360Incident.partition == ctx.partition, MockSafeOps360Incident.occurredOn >= m,
                                             MockSafeOps360Incident.occurredOn < SY._next_month(m))
    if site:
        q = q.where(MockSafeOps360Incident.siteCode == site)
    incs = (await db.execute(q.order_by(MockSafeOps360Incident.siteCode, MockSafeOps360Incident.ref))).scalars().all()
    offs = {o.siteCode: o for o in (await db.execute(select(MockSafeOps360Signoff).where(
        MockSafeOps360Signoff.partition == ctx.partition, MockSafeOps360Signoff.periodMonth == m))).scalars()}
    hours = (await db.execute(select(MockSafeOps360Hours.siteCode, func.sum(MockSafeOps360Hours.value)).where(
        MockSafeOps360Hours.partition == ctx.partition, MockSafeOps360Hours.periodMonth == m, MockSafeOps360Hours.bucket != "HS_TRAINED")
        .group_by(MockSafeOps360Hours.siteCode))).all()
    return {"month": m.isoformat(), "incidents": [SM.incident_out(i) for i in incs],
            "sites": [{"siteCode": s, "hours": h, "signedOff": offs[s].approvedAt.isoformat() if s in offs else None} for s, h in sorted(hours)],
            "categories": ["FATALITY", "LTI", "MTC", "RWC", "FAC", "NEAR_MISS", "PROPERTY"]}


class IncidentIn(BaseModel):
    category: str | None = Field(default=None, pattern="^(FATALITY|LTI|MTC|RWC|FAC|NEAR_MISS|PROPERTY)$")
    personGroup: str | None = Field(default=None, pattern="^(EMP|WRK)$")
    employment: str | None = Field(default=None, pattern="^(PERM|OTHER)$")
    highConsequence: bool | None = None
    title: str | None = Field(default=None, max_length=200)


class NewIncidentIn(IncidentIn):
    siteCode: str
    occurredOn: date
    category: str = Field(pattern="^(FATALITY|LTI|MTC|RWC|FAC|NEAR_MISS|PROPERTY)$")
    personGroup: str = Field(pattern="^(EMP|WRK)$")
    title: str = Field(min_length=3, max_length=200)


@router.patch("/safeops360/demo/incidents/{ref}")
async def demo_edit_incident(ref: str, body: IncidentIn, ctx: EsgCtx = Depends(_dep("ESG.ADMIN")), db: AsyncSession = Depends(get_db)):
    await _demo(db, ctx)
    i = (await db.execute(select(MockSafeOps360Incident).where(MockSafeOps360Incident.partition == ctx.partition,
                                                               MockSafeOps360Incident.ref == ref))).scalar_one_or_none()
    if i is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such incident in the demo SafeOps360")
    before = SM.incident_out(i)
    for f in ("category", "personGroup", "employment", "highConsequence", "title"):
        if (v := getattr(body, f)) is not None:
            setattr(i, f, v)
    i.version, i.updatedAt = i.version + 1, _now()
    await audit(db, ctx.partition, ctx.user, "SAFEOPS360_DEMO_CHANGE", "MockSafeOps360Incident", i.id, {"ref": ref},
                before=before, after=SM.incident_out(i), reason="Demo: a change made in SafeOps360")
    await db.commit()
    return SM.incident_out(i)


@router.post("/safeops360/demo/incidents")
async def demo_add_incident(body: NewIncidentIn, ctx: EsgCtx = Depends(_dep("ESG.ADMIN")), db: AsyncSession = Depends(get_db)):
    await _demo(db, ctx)
    if body.siteCode not in {v["code"] for v in (await site_map(db, ctx.partition)).values()}:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Unknown site")
    m = body.occurredOn.replace(day=1)
    n = (await db.execute(select(func.count()).select_from(MockSafeOps360Incident).where(
        MockSafeOps360Incident.partition == ctx.partition, MockSafeOps360Incident.siteCode == body.siteCode,
        MockSafeOps360Incident.occurredOn >= m, MockSafeOps360Incident.occurredOn < SY._next_month(m)))).scalar_one()
    ref = f"INC-{body.siteCode}-{m:%y%m}-{n + 101:03d}"
    i = MockSafeOps360Incident(partition=ctx.partition, ref=ref, siteCode=body.siteCode, occurredOn=body.occurredOn, category=body.category,
                               personGroup=body.personGroup, employment=body.employment or "PERM", highConsequence=bool(body.highConsequence),
                               title=body.title, status="CLOSED", version=1, updatedAt=_now())
    db.add(i)
    await db.flush()
    await audit(db, ctx.partition, ctx.user, "SAFEOPS360_DEMO_CHANGE", "MockSafeOps360Incident", i.id, {"ref": ref},
                after=SM.incident_out(i), reason="Demo: an incident recorded in SafeOps360")
    await db.commit()
    return SM.incident_out(i)


class SignoffIn(BaseModel):
    siteCode: str
    month: str


@router.post("/safeops360/demo/signoff")
async def demo_signoff(body: SignoffIn, ctx: EsgCtx = Depends(_dep("ESG.ADMIN")), db: AsyncSession = Depends(get_db)):
    await _demo(db, ctx)
    o = await SM.sign_off(db, ctx.partition, body.siteCode, parse_month(body.month), f"{ctx.user.name} (in SafeOps360)", _now())
    await db.flush()
    await audit(db, ctx.partition, ctx.user, "SAFEOPS360_DEMO_CHANGE", "MockSafeOps360Signoff", o.id, {"site": body.siteCode, "month": body.month},
                after={"figures": o.figuresJson}, reason="Demo: the month signed off in SafeOps360")
    await db.commit()
    return {"ok": True, "approvedAt": o.approvedAt.isoformat()}


class AvailabilityIn(BaseModel):
    available: bool


@router.post("/safeops360/demo/availability")
async def demo_availability(body: AvailabilityIn, ctx: EsgCtx = Depends(_dep("ESG.ADMIN")), db: AsyncSession = Depends(get_db)):
    await _demo(db, ctx)
    inst = (await db.execute(select(MockSafeOps360Instance).where(MockSafeOps360Instance.partition == ctx.partition))).scalar_one_or_none()
    if inst is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No demo instance")
    if inst.available != body.available:
        await audit(db, ctx.partition, ctx.user, "SAFEOPS360_DEMO_CHANGE", "MockSafeOps360Instance", inst.id, {},
                    before={"available": inst.available}, after={"available": body.available},
                    reason="Demo: SafeOps360 taken down" if not body.available else "Demo: SafeOps360 back up")
        inst.available = body.available
    await db.commit()
    return {"available": inst.available}

