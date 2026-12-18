"""ESG strategy API — F11 missions & reductions, F13 double materiality,
F14 climate risk & net-zero pathway.

Module ``ESG_STRATEGY``. Missions are readable with ESG.READ; materiality and
climate need ESG.STRATEGY. The public stakeholder-survey endpoints
(``/portal/survey/{token}``) authenticate by an unguessable token whose
SHA-256 is all the database stores.

Benefit sign-off
----------------
``POST /benefits/{bid}/validate`` is the only way a claimed saving starts to
count. ``app.models.benefit.validation_blockers`` is its separation-of-duties
rule; the objective view calls the same function to say in advance why a viewer
would be refused.

Methods (all deterministic — documented in the payloads as ``method``)
---------------------------------------------------------------------
* Objective progress and status — see ``app/esg/progress.py``, shared with the
  board view.
* Materiality — impact score = mean EXTERNAL rating per topic; financial score
  = mean INTERNAL rating per topic (1–5 Likert). Material when either score ≥
  its threshold.
* Climate risk = exposure × vulnerability (each 1–5, so 1–25).
* Pathway — BAU grows from the latest complete-FY actual at the historical
  CAGR (clamped 0–8 %/yr); each lever ramps linearly from its start year to
  its full annual abatement in its full year; pathway = BAU − Σ levers. Target
  line falls linearly from the base year to the near-term cut, then to a 90 %
  cut (residual neutralised) at the net-zero year. Gap = pathway − target.
"""

from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timezone
from statistics import mean

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import get_db
from app.models.benefit import REJECTED, VALIDATED, EsgBenefit, validation_blockers
from app.services.modules import is_enabled_for_plant

from .. import models as M
from ..access import EsgCtx, audit, need_site, require_esg
from ..formatting import day, noun
from ..common import site_map, user_names
from ..progress import PROGRESS_METHOD, ProgressBook, all_fys, complete_fys, fy_label, fy_start, fy_totals, mission_progress, r3

router = APIRouter(prefix="/api/esg", tags=["esg-strategy"])
MODULE = "ESG_STRATEGY"
UTC = timezone.utc


def _now() -> datetime:
    return datetime.now(UTC)


# ═══════════════════════════════════════════════════════════════════════════
# F11 — missions, objectives, linked benefits
# ═══════════════════════════════════════════════════════════════════════════
@router.get("/missions")
async def missions(ctx: EsgCtx = Depends(require_esg("ESG.READ", MODULE)), db: AsyncSession = Depends(get_db)):
    c, out = await mission_progress(db, ctx.partition)
    all_objs = [o for m in out for o in m["objectives"]]
    return {
        "asOfFy": c.as_of, "runId": c.run_id, "method": PROGRESS_METHOD,
        "summary": {"missions": len(out), "objectives": len(all_objs),
                    "rag": {k: sum(1 for m in out if m["rag"] == k) for k in ("GREEN", "AMBER", "RED", "NOT_TRACKED")},
                    "claimedBenefitLines": sum(o["benefitCount"] for o in all_objs)},
        "missions": out,
    }


@router.get("/missions/objectives/{oid}")
async def objective(oid: str, ctx: EsgCtx = Depends(require_esg("ESG.READ", MODULE)), db: AsyncSession = Depends(get_db)):
    o = await db.get(M.EsgObjective, oid)
    if o is None or o.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Objective not found")
    ms = await db.get(M.EsgMission, o.missionId)
    c = ProgressBook(db, ctx.partition)
    await c.load([o])
    s = c.summary(o)

    # glide path: linear baseline → target per FY vs calculated FY actuals
    b0, t0 = fy_start(o.baselineYear), fy_start(o.targetYear)
    known_fys = set(await all_fys(db, ctx.partition))
    path = []
    for y in range(b0, max(t0, b0) + 1):
        fy = fy_label(y)
        frac = (y - b0) / (t0 - b0) if t0 > b0 else 1.0
        r = c.totals.get((fy, o.metricCode)) if o.metricCode else None
        partial = fy in known_fys and fy not in c.complete
        path.append({"fy": fy, "target": round(o.baselineValue + (o.targetValue - o.baselineValue) * frac, 3),
                     "actual": (r3(r.value) if r is not None and r.computable and not partial else None),
                     "actualResultId": r.id if r is not None and not partial else None,
                     "ytdActual": r3(r.value) if r is not None and partial else None, "partial": partial})

    # linked benefits
    lines = [(ln, c.benefits[ln.benefitId]) for ln in c.links.get(o.id, []) if ln.benefitId in c.benefits]
    names = await user_names(db, {b.validatedById for _, b in lines} | {b.createdById for _, b in lines})
    can_validate = ctx.has("ESG.BENEFIT_VALIDATE")
    rows, hidden = [], 0
    for ln, b in sorted(lines, key=lambda x: x[1].projectNo):
        if not ctx.can_see_site(b.plantId):
            hidden += 1
            continue
        blockers = validation_blockers(b, ctx.user.id) if b.status == "PENDING_VALIDATION" else []
        rows.append({
            "benefitId": b.id, "linkId": ln.id, "projectNo": b.projectNo, "projectTitle": b.title,
            "plantId": b.plantId, "siteName": b.siteName, "unit": b.unit, "status": b.status,
            "claimed": b.projectedValue, "recordedRealised": b.realizedValue,
            "validated": b.realizedValue if b.status == "VALIDATED" else None,
            "countsTowardProgress": b.status == "VALIDATED",
            "validationNote": b.validationNote, "rejectionReason": b.validationNote if b.status == "REJECTED" else None,
            "validatedBy": names.get(b.validatedById), "validatedAt": b.validatedAt.isoformat() if b.validatedAt else None,
            "recordedBy": names.get(b.createdById), "validationBlockers": blockers,
        })
    sites = await site_map(db, ctx.partition)
    for r in rows:
        r["siteCode"] = sites.get(r["plantId"], {}).get("code")
    return {
        **s, "mission": {"id": ms.id, "code": ms.code, "name": ms.name, "pillar": ms.pillar} if ms else None,
        "asOfFy": c.as_of, "runId": c.run_id, "method": PROGRESS_METHOD, "glidePath": path,
        "benefits": rows, "rejected": [r for r in rows if r["status"] == "REJECTED"],
        "hiddenOutOfScope": hidden, "canValidate": can_validate,
    }


class ValidateBenefitIn(BaseModel):
    accept: bool
    realizedValue: float | None = Field(default=None, ge=0)
    note: str | None = Field(default=None, max_length=1000)


@router.post("/benefits/{bid}/validate")
async def validate_benefit(bid: str, body: ValidateBenefitIn, ctx: EsgCtx = Depends(require_esg("ESG.BENEFIT_VALIDATE", MODULE)),
                           db: AsyncSession = Depends(get_db)):
    """Independent sign-off. The person who recorded the saving is refused, and
    a decision is final."""
    b = (await db.execute(select(EsgBenefit).where(EsgBenefit.id == bid).with_for_update())).scalar_one_or_none()
    if b is None or b.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Benefit not found")
    need_site(ctx, b.plantId)
    blockers = validation_blockers(b, ctx.user.id)
    if blockers:
        raise HTTPException(status.HTTP_403_FORBIDDEN, " ".join(blockers))
    if body.accept:
        if body.realizedValue is None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Enter the measured saving to validate it.")
        b.status, b.realizedValue = VALIDATED, body.realizedValue
    else:
        if not (body.note or "").strip():
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Give the reason for rejecting this claim.")
        b.status, b.realizedValue = REJECTED, None
    b.validationNote = (body.note or "").strip() or None
    b.validatedById, b.validatedAt = ctx.user.id, datetime.now(timezone.utc)
    await audit(db, ctx.partition, ctx.user, f"BENEFIT_{b.status}", "EsgBenefit", b.id,
                {"projectNo": b.projectNo, "claimed": b.projectedValue, "validated": b.realizedValue, "unit": b.unit, "note": b.validationNote})
    return {"id": b.id, "status": b.status, "realizedValue": b.realizedValue, "note": b.validationNote}



# ═══════════════════════════════════════════════════════════════════════════
# F13 — double materiality
# ═══════════════════════════════════════════════════════════════════════════
AUDIENCES = ("INTERNAL", "EXTERNAL")
GROUPS = {"INTERNAL": ["Employees", "Management"], "EXTERNAL": ["Investors", "Customers", "Suppliers", "Communities", "NGOs"]}
DEMO_TOKENS = {"INTERNAL": "demo-survey-internal", "EXTERNAL": "demo-survey-external"}
MATERIALITY_METHOD = (
    "Impact materiality (inside-out) = mean rating from external stakeholders (investors, customers, suppliers, communities, "
    "NGOs); financial materiality (outside-in) = mean rating from internal stakeholders (employees, management). Ratings are "
    "1–5. A topic is material when either score is at or above its threshold. Manual adjustments need a reason and are "
    "audited; re-scoring recomputes from responses and clears adjustments. Approval needs a person other than whoever last "
    "scored or adjusted."
)


def _h(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _survey_path(token: str) -> str:
    return f"/esg-survey/{token}"


async def _topics(db: AsyncSession, partition: str) -> list[M.MaterialityTopic]:
    return list((await db.execute(select(M.MaterialityTopic).where(M.MaterialityTopic.partition == partition)
                                  .order_by(M.MaterialityTopic.pillar, M.MaterialityTopic.code))).scalars())


async def _assessment(db: AsyncSession, ctx: EsgCtx, aid: str) -> M.MaterialityAssessment:
    a = await db.get(M.MaterialityAssessment, aid)
    if a is None or a.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Assessment not found")
    return a


async def _last_scorer(db: AsyncSession, partition: str, aid: str) -> M.EsgAuditLog | None:
    return (await db.execute(select(M.EsgAuditLog).where(
        M.EsgAuditLog.partition == partition, M.EsgAuditLog.entity == "MaterialityAssessment", M.EsgAuditLog.entityId == aid,
        M.EsgAuditLog.action.in_(["MATERIALITY_SCORE", "MATERIALITY_ADJUST"]))
        .order_by(M.EsgAuditLog.createdAt.desc(), M.EsgAuditLog.id.desc()).limit(1))).scalar_one_or_none()


def _compute_scores(topics: list[M.MaterialityTopic], responses: list[M.StakeholderSurveyResponse], it: float, ft: float) -> dict:
    out = {}
    for t in topics:
        ext = [r.ratingsJson.get(t.code) for r in responses if r.audience == "EXTERNAL" and isinstance(r.ratingsJson.get(t.code), (int, float))]
        inn = [r.ratingsJson.get(t.code) for r in responses if r.audience == "INTERNAL" and isinstance(r.ratingsJson.get(t.code), (int, float))]
        imp = round(mean(ext), 2) if ext else None
        fin = round(mean(inn), 2) if inn else None
        out[t.code] = {"impact": imp, "financial": fin, "impactN": len(ext), "financialN": len(inn),
                       "computedImpact": imp, "computedFinancial": fin,
                       "material": bool((imp is not None and imp >= it) or (fin is not None and fin >= ft)),
                       "adjusted": False, "reason": None}
    return out


@router.get("/materiality")
async def materiality(assessmentId: str | None = None, ctx: EsgCtx = Depends(require_esg("ESG.STRATEGY", MODULE)),
                      db: AsyncSession = Depends(get_db)):
    topics = await _topics(db, ctx.partition)
    all_a = (await db.execute(select(M.MaterialityAssessment).where(M.MaterialityAssessment.partition == ctx.partition)
                              .order_by(M.MaterialityAssessment.createdAt.desc()))).scalars().all()
    a = next((x for x in all_a if x.id == assessmentId), None) if assessmentId else (all_a[0] if all_a else None)
    if assessmentId and a is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Assessment not found")
    base = {"topics": [{"id": t.id, "code": t.code, "name": t.name, "pillar": t.pillar, "description": t.description,
                        "narrativeSlot": t.narrativeSlot} for t in topics],
            "assessments": [{"id": x.id, "fy": x.fy, "name": x.name, "status": x.status} for x in all_a],
            "method": MATERIALITY_METHOD, "groups": GROUPS}
    if a is None:
        return {**base, "assessment": None}
    resp = (await db.execute(select(M.StakeholderSurveyResponse).where(M.StakeholderSurveyResponse.assessmentId == a.id))).scalars().all()
    by_group: dict[tuple[str, str], int] = {}
    for r in resp:
        by_group[(r.audience, r.stakeholderGroup)] = by_group.get((r.audience, r.stakeholderGroup), 0) + 1
    last = await _last_scorer(db, ctx.partition, a.id)
    narr = (await db.execute(select(M.EsgNarrative).where(M.EsgNarrative.partition == ctx.partition, M.EsgNarrative.fy == a.fy,
                                                         M.EsgNarrative.slotKey == "NARR.P4"))).scalar_one_or_none()
    names = await user_names(db, {a.approvedById, last.actorId if last else None, narr.authorId if narr else None})
    tmap = {t.code: t for t in topics}
    scores = []
    for code, s in (a.scoresJson or {}).items():
        t = tmap.get(code)
        if t is None:
            continue
        scores.append({"code": code, "name": t.name, "pillar": t.pillar, **s})
    scores.sort(key=lambda s: -max(s.get("impact") or 0, s.get("financial") or 0))
    return {
        **base,
        "assessment": {"id": a.id, "fy": a.fy, "name": a.name, "status": a.status, "impactThreshold": a.impactThreshold,
                       "financialThreshold": a.financialThreshold, "approvedBy": names.get(a.approvedById),
                       "approvedById": a.approvedById, "approvedAt": a.approvedAt.isoformat() if a.approvedAt else None,
                       "scored": bool(a.scoresJson),
                       "lastScoredBy": ({"id": last.actorId, "name": names.get(last.actorId) or last.actorLabel,
                                         "action": last.action, "at": last.createdAt.isoformat()} if last else None)},
        "responses": {"total": len(resp), "byAudience": {k: sum(1 for r in resp if r.audience == k) for k in AUDIENCES},
                      "byGroup": [{"audience": k[0], "group": k[1], "count": v} for k, v in sorted(by_group.items())]},
        "scores": scores,
        "materialTopics": [s for s in scores if s.get("material")],
        "narrative": ({"id": narr.id, "slotKey": narr.slotKey, "fy": narr.fy, "status": narr.status, "text": narr.text,
                       "author": names.get(narr.authorId), "updatedAt": narr.updatedAt.isoformat() if narr.updatedAt else None}
                      if narr else {"slotKey": "NARR.P4", "fy": a.fy, "status": "EMPTY", "text": "", "id": None}),
    }


@router.post("/materiality/{aid}/score")
async def score(aid: str, ctx: EsgCtx = Depends(require_esg("ESG.STRATEGY", MODULE)), db: AsyncSession = Depends(get_db)):
    a = await _assessment(db, ctx, aid)
    if a.status == "APPROVED":
        raise HTTPException(status.HTTP_409_CONFLICT, "This assessment is approved. Reopen it before re-scoring.")
    topics = await _topics(db, ctx.partition)
    resp = (await db.execute(select(M.StakeholderSurveyResponse).where(M.StakeholderSurveyResponse.assessmentId == a.id))).scalars().all()
    if not resp:
        raise HTTPException(status.HTTP_409_CONFLICT, "No survey responses yet — share the survey links first.")
    a.scoresJson = _compute_scores(topics, list(resp), a.impactThreshold, a.financialThreshold)
    a.status = "SCORING"
    n_mat = sum(1 for s in a.scoresJson.values() if s["material"])
    await audit(db, ctx.partition, ctx.user, "MATERIALITY_SCORE", "MaterialityAssessment", a.id,
                {"responses": len(resp), "material": n_mat, "method": "impact=mean(EXTERNAL), financial=mean(INTERNAL)"})
    await db.commit()
    return {"ok": True, "status": a.status, "responses": len(resp), "materialCount": n_mat, "topics": len(a.scoresJson)}


class AdjustIn(BaseModel):
    topicCode: str
    impact: float | None = Field(None, ge=1, le=5)
    financial: float | None = Field(None, ge=1, le=5)
    reason: str = Field(min_length=5, max_length=1000)


@router.patch("/materiality/{aid}/scores")
async def adjust(aid: str, body: AdjustIn, ctx: EsgCtx = Depends(require_esg("ESG.STRATEGY", MODULE)), db: AsyncSession = Depends(get_db)):
    a = await _assessment(db, ctx, aid)
    if a.status == "APPROVED":
        raise HTTPException(status.HTTP_409_CONFLICT, "This assessment is approved. Reopen it before adjusting scores.")
    if not a.scoresJson:
        raise HTTPException(status.HTTP_409_CONFLICT, "Score the assessment before adjusting a topic.")
    if body.topicCode not in a.scoresJson:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown topic")
    if body.impact is None and body.financial is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Give a new impact or financial score.")
    scores = {k: dict(v) for k, v in a.scoresJson.items()}
    s = scores[body.topicCode]
    before = {"impact": s.get("impact"), "financial": s.get("financial"), "material": s.get("material")}
    if body.impact is not None:
        s["impact"] = round(body.impact, 2)
    if body.financial is not None:
        s["financial"] = round(body.financial, 2)
    s["material"] = bool((s["impact"] is not None and s["impact"] >= a.impactThreshold)
                         or (s["financial"] is not None and s["financial"] >= a.financialThreshold))
    s["adjusted"], s["reason"] = True, body.reason.strip()
    a.scoresJson = scores  # reassign so the JSON column is flagged dirty
    after = {"impact": s["impact"], "financial": s["financial"], "material": s["material"]}
    await audit(db, ctx.partition, ctx.user, "MATERIALITY_ADJUST", "MaterialityAssessment", a.id,
                {"topic": body.topicCode, "before": before, "after": after, "reason": s["reason"]})
    await db.commit()
    return {"ok": True, "topicCode": body.topicCode, "before": before, "after": after}


def _p4_text(a: M.MaterialityAssessment, topics: dict[str, M.MaterialityTopic], resp: list[M.StakeholderSurveyResponse],
             approver: str, company: str) -> str:
    mats = sorted(((c, s) for c, s in (a.scoresJson or {}).items() if s.get("material") and c in topics),
                  key=lambda cs: -max(cs[1].get("impact") or 0, cs[1].get("financial") or 0))
    grp = lambda aud: ", ".join(sorted({r.stakeholderGroup for r in resp if r.audience == aud})) or "none"  # noqa: E731
    n_in, n_ex = sum(1 for r in resp if r.audience == "INTERNAL"), sum(1 for r in resp if r.audience == "EXTERNAL")
    lines = [
        f"{company} identified its material topics for {a.fy} through a double materiality assessment approved by {approver} "
        f"on {day(_now())}. {len(resp)} stakeholder survey responses were received — {n_in} internal ({grp('INTERNAL')}) and "
        f"{n_ex} external ({grp('EXTERNAL')}).",
        f"Impact materiality is the mean rating of external stakeholders and financial materiality the mean rating of internal "
        f"stakeholders on a 1–5 scale; a topic is material where either score is at least {a.impactThreshold:g} (impact) or "
        f"{a.financialThreshold:g} (financial).",
        f"Material topics ({len(mats)}):",
    ]
    for i, (c, s) in enumerate(mats, 1):
        adj = " — score adjusted: " + s["reason"] if s.get("adjusted") and s.get("reason") else ""
        lines.append(f"{i}. {topics[c].name} (impact {s.get('impact') or 0:.2f}, financial {s.get('financial') or 0:.2f}){adj}")
    return "\n".join(lines)


@router.post("/materiality/{aid}/approve")
async def approve(aid: str, ctx: EsgCtx = Depends(require_esg("ESG.STRATEGY", MODULE)), db: AsyncSession = Depends(get_db)):
    a = await _assessment(db, ctx, aid)
    if a.status == "APPROVED":
        raise HTTPException(status.HTTP_409_CONFLICT, "This assessment is already approved.")
    if not a.scoresJson:
        raise HTTPException(status.HTTP_409_CONFLICT, "Score the assessment before approving it.")
    last = await _last_scorer(db, ctx.partition, a.id)
    if last is not None and last.actorId == ctx.user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN,
                            "You scored or adjusted this assessment last. A different person must approve it (maker ≠ approver).")
    topics = {t.code: t for t in await _topics(db, ctx.partition)}
    resp = list((await db.execute(select(M.StakeholderSurveyResponse).where(M.StakeholderSurveyResponse.assessmentId == a.id))).scalars())
    now = _now()
    a.status, a.approvedById, a.approvedAt = "APPROVED", ctx.user.id, now
    text = _p4_text(a, topics, resp, ctx.user.name, ctx.setting.companyName)
    n = (await db.execute(select(M.EsgNarrative).where(M.EsgNarrative.partition == ctx.partition, M.EsgNarrative.fy == a.fy,
                                                       M.EsgNarrative.slotKey == "NARR.P4"))).scalar_one_or_none()
    if n is None:
        n = M.EsgNarrative(partition=ctx.partition, fy=a.fy, slotKey="NARR.P4")
        db.add(n)
    n.text, n.status, n.authorId, n.approvedById, n.approvedAt = text, "DRAFT", ctx.user.id, None, None
    n.aiAssisted, n.aiDraftId = False, None
    await db.flush()
    material = [c for c, s in a.scoresJson.items() if s.get("material")]
    await audit(db, ctx.partition, ctx.user, "MATERIALITY_APPROVE", "MaterialityAssessment", a.id,
                {"materialTopics": material, "lastScoredBy": last.actorId if last else None})
    await audit(db, ctx.partition, ctx.user, "NARRATIVE_SAVE", "EsgNarrative", n.id,
                {"slot": "NARR.P4", "source": "materiality approval", "assessmentId": a.id, "aiAssisted": False})
    await db.commit()
    return {"ok": True, "status": a.status, "materialTopics": material, "narrative": {"id": n.id, "slotKey": "NARR.P4", "fy": a.fy, "status": n.status}}


@router.post("/materiality/{aid}/reopen")
async def reopen(aid: str, ctx: EsgCtx = Depends(require_esg("ESG.STRATEGY", MODULE)), db: AsyncSession = Depends(get_db)):
    a = await _assessment(db, ctx, aid)
    if a.status != "APPROVED":
        raise HTTPException(status.HTTP_409_CONFLICT, "Only an approved assessment can be reopened.")
    a.status, a.approvedById, a.approvedAt = "SCORING", None, None
    await audit(db, ctx.partition, ctx.user, "MATERIALITY_REOPEN", "MaterialityAssessment", a.id, {})
    await db.commit()
    return {"ok": True, "status": a.status}


def _link_status(a: M.MaterialityAssessment) -> dict:
    out = {}
    for aud, h in (("INTERNAL", a.internalTokenHash), ("EXTERNAL", a.externalTokenHash)):
        demo = DEMO_TOKENS[aud] if h and h == _h(DEMO_TOKENS[aud]) else None
        out[aud.lower()] = {"audience": aud, "active": bool(h), "url": _survey_path(demo) if demo else None, "demoToken": bool(demo)}
    return out


@router.get("/materiality/{aid}/links")
async def links(aid: str, ctx: EsgCtx = Depends(require_esg("ESG.STRATEGY", MODULE)), db: AsyncSession = Depends(get_db)):
    """Links are stored as SHA-256 only, so an issued link cannot be shown
    again — except the published demo tokens. Regenerate to get fresh links."""
    a = await _assessment(db, ctx, aid)
    return {**_link_status(a), "note": "Survey links are stored hashed. Regenerate to issue new links (old links stop working)."}


class RegenIn(BaseModel):
    audience: str = Field("BOTH", pattern="^(INTERNAL|EXTERNAL|BOTH)$")


@router.post("/materiality/{aid}/links")
async def regenerate_links(aid: str, body: RegenIn, ctx: EsgCtx = Depends(require_esg("ESG.STRATEGY", MODULE)),
                           db: AsyncSession = Depends(get_db)):
    a = await _assessment(db, ctx, aid)
    if a.status == "APPROVED":
        raise HTTPException(status.HTTP_409_CONFLICT, "The survey is closed — this assessment is approved.")
    out = _link_status(a)
    for aud in (("INTERNAL", "EXTERNAL") if body.audience == "BOTH" else (body.audience,)):
        tok = secrets.token_urlsafe(24)
        if aud == "INTERNAL":
            a.internalTokenHash = _h(tok)
        else:
            a.externalTokenHash = _h(tok)
        out[aud.lower()] = {"audience": aud, "active": True, "url": _survey_path(tok), "demoToken": False, "fresh": True}
    await audit(db, ctx.partition, ctx.user, "MATERIALITY_LINKS_REGENERATE", "MaterialityAssessment", a.id, {"audience": body.audience})
    await db.commit()
    return {**out, "note": "Copy these links now — they are stored hashed and cannot be shown again."}


# ── public survey (no login; token-authenticated) ───────────────────────────
async def _by_token(db: AsyncSession, token: str) -> tuple[M.MaterialityAssessment, str]:
    if not token or len(token) > 200:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This survey link is not valid or has been replaced.")
    h = _h(token)
    a = (await db.execute(select(M.MaterialityAssessment).where(
        or_(M.MaterialityAssessment.internalTokenHash == h, M.MaterialityAssessment.externalTokenHash == h)).limit(1))).scalar_one_or_none()
    if a is None or not is_enabled_for_plant(MODULE, None):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "This survey link is not valid or has been replaced.")
    return a, ("INTERNAL" if a.internalTokenHash == h else "EXTERNAL")


@router.get("/portal/survey/{token}")
async def survey_get(token: str, db: AsyncSession = Depends(get_db)):
    a, aud = await _by_token(db, token)
    setting = (await db.execute(select(M.EsgTenantSetting).where(M.EsgTenantSetting.partition == a.partition))).scalar_one_or_none()
    topics = await _topics(db, a.partition)
    return {"assessment": {"name": a.name, "fy": a.fy}, "companyName": setting.companyName if setting else "",
            "audience": aud, "groups": GROUPS[aud], "closed": a.status == "APPROVED",
            "topics": [{"code": t.code, "name": t.name, "pillar": t.pillar, "description": t.description} for t in topics],
            "scale": {"min": 1, "max": 5, "labels": {"1": "Not important", "2": "Slightly important", "3": "Important",
                                                     "4": "Very important", "5": "Critical"}}}


class SurveyIn(BaseModel):
    stakeholderGroup: str = Field(min_length=2, max_length=80)
    ratings: dict[str, int]


@router.post("/portal/survey/{token}")
async def survey_post(token: str, body: SurveyIn, db: AsyncSession = Depends(get_db)):
    a, aud = await _by_token(db, token)
    if a.status == "APPROVED":
        raise HTTPException(status.HTTP_409_CONFLICT, "This survey has closed — the assessment has been approved.")
    if body.stakeholderGroup not in GROUPS[aud]:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"Choose one of: {', '.join(GROUPS[aud])}")
    codes = {t.code for t in await _topics(db, a.partition)}
    unknown = set(body.ratings) - codes
    if unknown:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"Unknown {noun(len(unknown), 'topic')}: {', '.join(sorted(unknown))}")
    missing = codes - set(body.ratings)
    if missing:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"Rate every topic — {len(missing)} still unrated.")
    if any(not (1 <= v <= 5) for v in body.ratings.values()):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Ratings must be between 1 and 5.")
    r = M.StakeholderSurveyResponse(assessmentId=a.id, audience=aud, stakeholderGroup=body.stakeholderGroup,
                                    ratingsJson={k: int(v) for k, v in body.ratings.items()})
    db.add(r)
    await db.flush()
    await audit(db, a.partition, None, "SURVEY_RESPONSE", "StakeholderSurveyResponse", r.id,
                {"assessmentId": a.id, "audience": aud, "group": body.stakeholderGroup}, actor_label=f"Survey respondent ({aud.lower()})")
    await db.commit()
    return {"ok": True, "id": r.id, "audience": aud}


# ═══════════════════════════════════════════════════════════════════════════
# F14 — climate risk & net zero
# ═══════════════════════════════════════════════════════════════════════════
HAZARDS = {"FLOOD": "Flood", "HEAT": "Extreme heat", "WATER_STRESS": "Water stress"}
RISK_METHOD = ("Risk = exposure × vulnerability (each scored 1–5, so 1–25), per site and hazard, from a static fictional "
               "hazard dataset. Bands: Low < 6, Medium 6–9.9, High 10–14.9, Severe ≥ 15. Sites ranked by total risk across hazards.")


def _band(r: float) -> str:
    return "LOW" if r < 6 else "MEDIUM" if r < 10 else "HIGH" if r < 15 else "SEVERE"


@router.get("/climate/risk")
async def climate_risk(scenario: str | None = None, ctx: EsgCtx = Depends(require_esg("ESG.STRATEGY", MODULE)),
                       db: AsyncSession = Depends(get_db)):
    scenarios = sorted({s for (s,) in (await db.execute(select(M.ClimateRiskSite.scenario).where(M.ClimateRiskSite.partition == ctx.partition))).all()})
    sc = scenario or (scenarios[0] if scenarios else "SSP2-4.5")
    if scenarios and sc not in scenarios:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Unknown scenario {sc}")
    rows = (await db.execute(select(M.ClimateRiskSite).where(M.ClimateRiskSite.partition == ctx.partition, M.ClimateRiskSite.scenario == sc))).scalars().all()
    sites = await site_map(db, ctx.partition)
    by: dict[str, dict] = {}
    horizon = None
    for r in rows:
        if not ctx.can_see_site(r.plantId):
            continue
        horizon = r.horizon
        s = sites.get(r.plantId, {})
        e = by.setdefault(r.plantId, {"plantId": r.plantId, "code": s.get("code"), "name": s.get("name"), "state": s.get("state"),
                                      "town": s.get("town"), "siteType": s.get("siteType"), "hazards": {}})
        risk = round(r.exposureScore * r.vulnerabilityScore, 2)
        e["hazards"][r.hazard] = {"exposure": r.exposureScore, "vulnerability": r.vulnerabilityScore, "risk": risk, "band": _band(risk), "note": r.note}
    out = list(by.values())
    for e in out:
        hz = e["hazards"]
        e["totalRisk"] = round(sum(h["risk"] for h in hz.values()), 2)
        e["maxRisk"] = max((h["risk"] for h in hz.values()), default=0)
        e["topHazard"] = max(hz, key=lambda k: hz[k]["risk"]) if hz else None
        e["band"] = _band(e["maxRisk"])
    out.sort(key=lambda e: (-e["totalRisk"], -e["maxRisk"], e["code"] or ""))
    for i, e in enumerate(out, 1):
        e["rank"] = i
    counts = {b: sum(1 for e in out for h in e["hazards"].values() if h["band"] == b) for b in ("LOW", "MEDIUM", "HIGH", "SEVERE")}
    return {"scenario": sc, "scenarios": scenarios, "horizon": horizon, "hazards": [{"code": k, "label": v} for k, v in HAZARDS.items()],
            "sites": out, "bandCounts": counts, "method": RISK_METHOD, "demoData": True}


PATHWAY_METHOD = (
    "Baseline and actuals are Scope 1 + 2 (location-based) FY totals from the latest final calculation run; calendar year = "
    "the year the FY ends (FY 2023-24 → 2024). BAU grows from the latest complete-FY actual at the historical CAGR "
    "(clamped to 0–8% a year). Each lever ramps linearly from its start year to its full annual abatement in its full "
    "year and stays there; pathway = BAU − Σ lever abatement. The target line falls linearly from the base year to the "
    "near-term cut, then to a 90% cut (residual neutralised by removals) in the net-zero year. Gap = pathway − target "
    "(positive = shortfall)."
)
S12 = "GHG_S12_LB_TCO2E"
END_YEAR = 2050


def lever_abatement(start: int, full: int, annual: float, year: int) -> float:
    if year < start:
        return 0.0
    if year >= full or full <= start:
        return float(annual)
    return float(annual) * (year - start + 1) / (full - start + 1)


def build_pathway(*, base_year: int, base_value: float, near_year: int, near_pct: float, net_zero_year: int,
                  actuals: dict[int, float], levers: list[dict], end_year: int = END_YEAR) -> dict:
    """Pure, deterministic pathway. ``actuals`` maps calendar year → tCO2e for
    complete FYs; ``levers`` are dicts with code/startYear/fullYear/annual."""
    yrs = sorted(y for y in actuals if y >= base_year)
    first = actuals.get(yrs[0]) if yrs else None
    last_y = yrs[-1] if yrs else base_year
    last_v = actuals[last_y] if yrs else base_value
    if yrs and len(yrs) >= 2 and first and first > 0:
        cagr = (last_v / first) ** (1 / (last_y - yrs[0])) - 1
    else:
        cagr = 0.02
    cagr = max(0.0, min(0.08, cagr))
    near_target = base_value * (1 - near_pct / 100.0)
    residual = base_value * 0.10
    rows = []
    for y in range(base_year, end_year + 1):
        bau = actuals[y] if y in actuals and y <= last_y else last_v * (1 + cagr) ** (y - last_y)
        if y <= near_year:
            tgt = base_value - (base_value - near_target) * ((y - base_year) / (near_year - base_year) if near_year > base_year else 1)
        elif y <= net_zero_year:
            tgt = near_target - (near_target - residual) * ((y - near_year) / (net_zero_year - near_year) if net_zero_year > near_year else 1)
        else:
            tgt = residual
        per = {lv["code"]: round(lever_abatement(lv["startYear"], lv["fullYear"], lv["annual"], y), 1) for lv in levers}
        projected = y > last_y
        ab = sum(per.values()) if projected else 0.0
        path = max(0.0, bau - ab) if projected else bau
        rows.append({"year": y, "actual": round(actuals[y], 1) if y in actuals else None, "bau": round(bau, 1),
                     "pathway": round(path, 1), "target": round(tgt, 1), "gap": round(path - tgt, 1),
                     "abatement": round(ab, 1), "levers": per if projected else {k: 0.0 for k in per}, "projected": projected})
    at = {r["year"]: r for r in rows}
    nt = at.get(near_year)
    nz = at.get(min(net_zero_year, end_year))
    return {
        "rows": rows, "bauCagrPct": round(cagr * 100, 2), "lastActualYear": last_y if yrs else None,
        "nearTerm": {"year": near_year, "target": round(near_target, 1), "pathway": nt["pathway"] if nt else None,
                     "gap": nt["gap"] if nt else None, "onTrack": bool(nt and nt["gap"] <= 0),
                     "pathwayReductionPct": round((1 - nt["pathway"] / base_value) * 100, 1) if nt and base_value else None},
        "netZero": {"year": net_zero_year, "target": round(residual, 1), "pathway": nz["pathway"] if nz else None,
                    "gap": nz["gap"] if nz else None, "onTrack": bool(nz and nz["gap"] <= 0)},
    }


async def _target(db: AsyncSession, partition: str) -> M.EsgTarget:
    t = (await db.execute(select(M.EsgTarget).where(M.EsgTarget.partition == partition).order_by(M.EsgTarget.code).limit(1))).scalar_one_or_none()
    if t is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No climate target is set up for this company.")
    return t


@router.get("/climate/target")
async def climate_target(ctx: EsgCtx = Depends(require_esg("ESG.STRATEGY", MODULE)), db: AsyncSession = Depends(get_db)):
    t = await _target(db, ctx.partition)
    levers = (await db.execute(select(M.EsgDecarbLever).where(M.EsgDecarbLever.partition == ctx.partition, M.EsgDecarbLever.targetId == t.id)
                               .order_by(M.EsgDecarbLever.startYear, M.EsgDecarbLever.code))).scalars().all()
    complete = await complete_fys(db, ctx.partition)
    run_id, totals = await fy_totals(db, ctx.partition, {S12})
    actuals, actual_rows = {}, []
    for fy in complete:
        r = totals.get((fy, S12))
        if r is not None and r.computable and r.value is not None:
            actuals[fy_start(fy) + 1] = float(r.value)
            actual_rows.append({"fy": fy, "year": fy_start(fy) + 1, "value": r.value, "unit": r.unit, "resultId": r.id})
    base_r = totals.get((t.baseYear, S12))
    base_value = float(base_r.value) if base_r is not None and base_r.value is not None else t.baseValue
    base_year = fy_start(t.baseYear) + 1
    near_year = fy_start(t.nearTermYear) + 1
    lv = [{"code": x.code, "startYear": x.startYear, "fullYear": x.fullYear, "annual": x.annualAbatementTco2e} for x in levers]
    p = build_pathway(base_year=base_year, base_value=base_value, near_year=near_year, near_pct=t.nearTermReductionPct,
                      net_zero_year=t.netZeroYear, actuals=actuals, levers=lv)
    return {
        "target": {"id": t.id, "code": t.code, "name": t.name, "scopeCoverage": t.scopeCoverage, "baseYear": t.baseYear,
                   "baseValue": round(base_value, 1), "baseResultId": base_r.id if base_r is not None else None,
                   "nearTermYear": t.nearTermYear, "nearTermReductionPct": t.nearTermReductionPct, "netZeroYear": t.netZeroYear,
                   "unit": t.unit, "updatedAt": t.updatedAt.isoformat() if t.updatedAt else None},
        "levers": [{"id": x.id, "code": x.code, "name": x.name, "startYear": x.startYear, "fullYear": x.fullYear,
                    "annualAbatementTco2e": x.annualAbatementTco2e, "capexInr": x.capexInr,
                    "abatementNearTerm": round(lever_abatement(x.startYear, x.fullYear, x.annualAbatementTco2e, near_year), 1)} for x in levers],
        "actuals": actual_rows, "runId": run_id, "fyOptions": complete, "method": PATHWAY_METHOD, **p,
    }


FY_RE = r"^FY \d{4}-\d{2}$"


class TargetIn(BaseModel):
    baseYear: str | None = Field(None, pattern=FY_RE)
    nearTermYear: str | None = Field(None, pattern=FY_RE)
    nearTermReductionPct: float | None = Field(None, gt=0, le=100)
    netZeroYear: int | None = Field(None, ge=2030, le=2070)


@router.put("/climate/target")
async def update_target(body: TargetIn, ctx: EsgCtx = Depends(require_esg("ESG.STRATEGY", MODULE)), db: AsyncSession = Depends(get_db)):
    t = await _target(db, ctx.partition)
    before = {"baseYear": t.baseYear, "baseValue": t.baseValue, "nearTermYear": t.nearTermYear,
              "nearTermReductionPct": t.nearTermReductionPct, "netZeroYear": t.netZeroYear}
    base_year = body.baseYear or t.baseYear
    near = body.nearTermYear or t.nearTermYear
    nz = body.netZeroYear if body.netZeroYear is not None else t.netZeroYear
    if fy_start(near) <= fy_start(base_year):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "The near-term year must be after the base year.")
    if nz <= fy_start(near) + 1:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "The net-zero year must be after the near-term target year.")
    if body.baseYear and body.baseYear != t.baseYear:
        if body.baseYear not in await complete_fys(db, ctx.partition):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "The base year must be a complete financial year with calculated data.")
        _rid, totals = await fy_totals(db, ctx.partition, {S12})
        r = totals.get((body.baseYear, S12))
        if r is None or r.value is None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"No Scope 1 + 2 total is calculated for {body.baseYear}.")
        t.baseValue = round(float(r.value), 1)
    t.baseYear, t.nearTermYear, t.netZeroYear = base_year, near, nz
    if body.nearTermReductionPct is not None:
        t.nearTermReductionPct = round(body.nearTermReductionPct, 2)
    after = {"baseYear": t.baseYear, "baseValue": t.baseValue, "nearTermYear": t.nearTermYear,
             "nearTermReductionPct": t.nearTermReductionPct, "netZeroYear": t.netZeroYear}
    await audit(db, ctx.partition, ctx.user, "CLIMATE_TARGET_UPDATE", "EsgTarget", t.id, {"before": before, "after": after})
    await db.commit()
    return {"ok": True, "before": before, "after": after}


class LeverIn(BaseModel):
    annualAbatementTco2e: float | None = Field(None, ge=0, le=1e7)
    startYear: int | None = Field(None, ge=2020, le=2050)
    fullYear: int | None = Field(None, ge=2020, le=2060)


@router.put("/climate/levers/{lid}")
async def update_lever(lid: str, body: LeverIn, ctx: EsgCtx = Depends(require_esg("ESG.STRATEGY", MODULE)), db: AsyncSession = Depends(get_db)):
    lv = await db.get(M.EsgDecarbLever, lid)
    if lv is None or lv.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Lever not found")
    before = {"annualAbatementTco2e": lv.annualAbatementTco2e, "startYear": lv.startYear, "fullYear": lv.fullYear}
    start = body.startYear if body.startYear is not None else lv.startYear
    full = body.fullYear if body.fullYear is not None else lv.fullYear
    if full < start:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "The full-effect year cannot be before the start year.")
    lv.startYear, lv.fullYear = start, full
    if body.annualAbatementTco2e is not None:
        lv.annualAbatementTco2e = round(body.annualAbatementTco2e, 1)
    after = {"annualAbatementTco2e": lv.annualAbatementTco2e, "startYear": lv.startYear, "fullYear": lv.fullYear}
    await audit(db, ctx.partition, ctx.user, "CLIMATE_LEVER_UPDATE", "EsgDecarbLever", lv.id, {"code": lv.code, "before": before, "after": after})
    await db.commit()
    return {"ok": True, "before": before, "after": after}
