"""ESG value chain (F10) and apparel chemistry (F12).

Value chain
-----------
* Partners ranked by share of purchases (upstream) / sales (downstream); the
  ≥ 2 % and top-10 flags drive who must answer the BRSR Core-lite questionnaire.
* A questionnaire is reached by a one-time random token. Only its SHA-256 and a
  short prefix are stored; the full link is returned once, at creation.
* PUBLIC portal endpoints (``/portal/supplier/{token}``) need no login. Unknown,
  expired or revoked tokens get a plain 404, every view bumps ``accessCount``,
  and the payload carries nothing but this partner's own questionnaire.
* On submit the answers go through the supplier checks (app.esg.suppliers),
  which include the cross-check against the partner's on-site audit summary
  (an NC in an audit area contradicts a "Yes" to the related question), and the
  DQ engine is re-run so DQ.SUPPLIER_CONTRADICTION appears (or auto-clears when
  the answer is corrected). Nothing a supplier sends is used before review:
  accepting the answers is what makes a supplier-reported S1+S2 figure the
  partner's supplier-specific Scope 3 figure, and the BRSR value-chain
  aggregates count accepted answers only.

Chemistry
---------
* Screening matches inventory CAS numbers against the partition's RSL / MRSL read
  as substance groups (every member CAS of a group), and the line's tested
  concentration against the group's limit; a group CAS without a test result
  "needs test result". Re-running is idempotent: one CAPA per inventory line
  above its limit, ever.
* Wastewater results are judged against two-sided limits in code. Every
  exceedance raises one CAPA (kind WASTEWATER), when recorded or at the next
  screening. See app.esg.apparel.site_checks.
"""

from __future__ import annotations

import hashlib
import mimetypes
import secrets
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import get_db
from app.services.modules import is_enabled_for_plant

from .. import models as M
from ..access import EsgCtx, audit, client_ip, require_esg
from ..formatting import day
from ..common import site_map, store_bytes, user_names
from ..dq import run_dq
from ..flags import need_flag
from ..suppliers import service as SS

router = APIRouter(prefix="/api/esg", tags=["esg-value_chain"])
UTC = timezone.utc

VC = "ESG.VALUE_CHAIN"
VC_MOD = "ESG_VALUE_CHAIN"
CHEM = "ESG.CHEMISTRY"
CHEM_MOD = "ESG_CHEMISTRY"

APPAREL_METRICS = ("VC.WASTEWATER_CONFORMANCE_PCT", "VC.MRSL_CONFORMANCE_PCT")


def _chem():
    """Chemistry is an apparel feature (WS4): hidden, like Higg, for a company without ``ff_apparel``."""
    dep = require_esg(CHEM, CHEM_MOD)

    async def inner(ctx: EsgCtx = Depends(dep)) -> EsgCtx:
        need_flag(ctx, "ff_apparel")
        return ctx
    return inner


TEMPLATE_CODE = "BRSR_CORE_LITE_APPAREL"
PORTAL_PATH = "/esg-supplier/"
TOKEN_PREFIX_LEN = 12
QUESTIONNAIRE_TTL_DAYS = 90


def _now() -> datetime:
    return datetime.now(UTC)


def _today() -> date:
    return date.today()


# ── questionnaire template (BRSR Core-lite + apparel chemistry) ─────────────
# kind: number | percent | yesno. Codes match the seeded SupplierResponse rows.
TEMPLATE: list[dict] = [
    {"code": "S1S2_TCO2E", "section": "Environment (BRSR Core-lite)", "kind": "number", "unit": "tCO2e", "required": True,
     "evidence": True, "text": "Scope 1 + Scope 2 GHG emissions of the facilities that supply us, for the last financial year",
     "help": "Location-based Scope 2. Attach your GHG inventory or verification statement if you have one."},
    {"code": "ENERGY_GJ", "section": "Environment (BRSR Core-lite)", "kind": "number", "unit": "GJ", "required": False,
     "evidence": False, "text": "Total energy consumed by those facilities", "help": "Electricity, fuels and steam, converted to GJ."},
    {"code": "RENEWABLE_PCT", "section": "Environment (BRSR Core-lite)", "kind": "percent", "unit": "%", "required": True,
     "evidence": False, "text": "Share of electricity from renewable sources", "help": "Rooftop solar, green PPA or green tariff."},
    {"code": "WATER_KL", "section": "Environment (BRSR Core-lite)", "kind": "number", "unit": "kL", "required": True,
     "evidence": False, "text": "Total water withdrawal", "help": "All sources: borewell, municipal, tanker, rainwater."},
    {"code": "WASTE_T", "section": "Environment (BRSR Core-lite)", "kind": "number", "unit": "t", "required": False,
     "evidence": False, "text": "Total waste generated", "help": "Hazardous and non-hazardous, in tonnes."},
    {"code": "WASTEWATER_COMPLIANT", "section": "Apparel chemistry", "kind": "yesno", "unit": None, "required": True,
     "evidence": True, "text": "Were all treated wastewater samples within your consent / ZDHC-style limits during the year?",
     "help": "Attach your latest wastewater test report. If any sample exceeded a limit, answer No and explain."},
    {"code": "MRSL_CONFORMANCE", "section": "Apparel chemistry", "kind": "yesno", "unit": None, "required": True,
     "evidence": True, "text": "Do all chemical formulations used in our products conform to the current MRSL?",
     "help": "Attach your MRSL conformance declaration or chemical inventory screening result."},
    {"code": "LTIFR", "section": "Social", "kind": "number", "unit": "per million hours worked", "required": True,
     "evidence": False, "text": "Lost-time injury frequency rate (LTIFR), employees and workers", "help": "Lost-time injuries × 1,000,000 ÷ hours worked."},
    {"code": "WOMEN_PCT", "section": "Social", "kind": "percent", "unit": "%", "required": True,
     "evidence": False, "text": "Women as a share of the total workforce", "help": "Employees and workers, permanent and contract."},
]
TEMPLATE_BY_CODE = {q["code"]: q for q in TEMPLATE}

# Audit area → questionnaire question it can be checked against.
AREA_QUESTION = {
    "Wastewater": "WASTEWATER_COMPLIANT",
    "Chemical storage": "MRSL_CONFORMANCE",
    "Chemical management": "MRSL_CONFORMANCE",
    "Health & safety": "LTIFR",
}


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _iso(v) -> str | None:
    return v.isoformat() if v else None


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _expired(q: M.SupplierQuestionnaire) -> bool:
    return _aware(q.expiresAt) <= _now()


def _yes(answer: str | None) -> bool:
    return bool(answer) and answer.strip().lower().startswith("yes")


def _audit_ncs(p: M.ValueChainPartner) -> list[dict]:
    s = p.auditFindingSummary or {}
    return [f for f in (s.get("findings") or []) if (f.get("result") or "").upper() == "NC"]


# ── value chain: internal ───────────────────────────────────────────────────
async def _partners(db: AsyncSession, partition: str, fy: str | None) -> tuple[str | None, list[M.ValueChainPartner]]:
    fys = [f for (f,) in (await db.execute(select(M.ValueChainPartner.fyLabel).where(
        M.ValueChainPartner.partition == partition).distinct())).all()]
    if not fys:
        return None, []
    fy = fy if fy in fys else sorted(fys)[-1]
    rows = (await db.execute(select(M.ValueChainPartner).where(
        M.ValueChainPartner.partition == partition, M.ValueChainPartner.fyLabel == fy))).scalars().all()
    rows = sorted(rows, key=lambda p: (-(p.sharePct or 0), p.code))
    return fy, rows


async def _questionnaires(db: AsyncSession, partner_ids: list[str]) -> dict[str, list[M.SupplierQuestionnaire]]:
    out: dict[str, list[M.SupplierQuestionnaire]] = defaultdict(list)
    if not partner_ids:
        return out
    for q in (await db.execute(select(M.SupplierQuestionnaire).where(M.SupplierQuestionnaire.partnerId.in_(partner_ids))
                               .order_by(M.SupplierQuestionnaire.createdAt.desc()))).scalars():
        out[q.partnerId].append(q)
    return out


def _q_state(q: M.SupplierQuestionnaire | None) -> str:
    if q is None:
        return "NOT_SENT"
    if q.status == "SENT" and _expired(q):
        return "EXPIRED"
    return q.status


def _latest_answered(qs: list[M.SupplierQuestionnaire], accepted_only: bool = False) -> M.SupplierQuestionnaire | None:
    """The newest questionnaire with submitted answers; with ``accepted_only`` the newest one a reviewer accepted."""
    return next((q for q in qs if q.status in (("REVIEWED",) if accepted_only else ("RESPONDED", "REVIEWED"))), None)


def _rank_map(rows: list[M.ValueChainPartner]) -> dict[str, int]:
    ranks: dict[str, int] = {}
    for side in ("UPSTREAM", "DOWNSTREAM"):
        for i, p in enumerate([p for p in rows if p.side == side]):
            ranks[p.id] = i + 1
    return ranks


@router.get("/value-chain/partners")
async def list_partners(fy: str | None = None, category: str | None = None,
                        flag: str | None = Query(None, pattern="^(TWO_PCT|TOP_TEN|FLAGGED|MSME|CONTRADICTION|RESPONDED|NOT_SENT)$"),
                        side: str | None = Query(None, pattern="^(UPSTREAM|DOWNSTREAM)$"),
                        ctx: EsgCtx = Depends(require_esg(VC, VC_MOD)), db: AsyncSession = Depends(get_db)):
    fy, rows = await _partners(db, ctx.partition, fy)
    fys = sorted({f for (f,) in (await db.execute(select(M.ValueChainPartner.fyLabel).where(
        M.ValueChainPartner.partition == ctx.partition).distinct())).all()})
    qmap = await _questionnaires(db, [p.id for p in rows])
    contra_q = set((await db.execute(select(M.SupplierResponse.questionnaireId).where(
        M.SupplierResponse.contradictsAudit.is_(True), M.SupplierResponse.isDraft.is_(False)))).scalars().all())
    ranks = _rank_map(rows)
    items = []
    for p in rows:
        qs = qmap.get(p.id, [])
        latest = qs[0] if qs else None
        answered = _latest_answered(qs)
        items.append({
            "id": p.id, "code": p.code, "name": p.name, "side": p.side, "category": p.category, "state": p.state,
            "isMsme": p.isMsme, "spendInr": p.spendInr, "salesInr": p.salesInr, "sharePct": p.sharePct, "rank": ranks.get(p.id),
            "shareBasis": "purchases" if p.side == "UPSTREAM" else "sales",
            "isTwoPct": p.isTwoPct, "isTopTen": p.isTopTen, "questionnaireStatus": _q_state(latest),
            "questionnaireId": latest.id if latest else None, "dueDate": _iso(latest.dueDate) if latest else None,
            "respondedAt": _iso(answered.respondedAt) if answered else None,
            "hasContradiction": any(q.id in contra_q for q in qs),
            "auditRef": (p.auditFindingSummary or {}).get("auditRef"), "auditNcCount": len(_audit_ncs(p)),
            "supplierScope3Tco2e": p.scope3EmissionsTco2e, "hasGreenCredit": bool(p.greenCreditNote),
        })
    summary = {
        "total": len(items), "twoPct": sum(1 for i in items if i["isTwoPct"]), "topTen": sum(1 for i in items if i["isTopTen"]),
        "flagged": sum(1 for i in items if i["isTwoPct"] or i["isTopTen"]),
        "responded": sum(1 for i in items if i["respondedAt"]),
        "flaggedResponded": sum(1 for i in items if i["respondedAt"] and (i["isTwoPct"] or i["isTopTen"])),
        "sent": sum(1 for i in items if i["questionnaireStatus"] != "NOT_SENT"),
        "contradictions": sum(1 for i in items if i["hasContradiction"]), "msme": sum(1 for i in items if i["isMsme"]),
        "totalSpendInr": sum(p.spendInr for p in rows), "totalSalesInr": sum(p.salesInr for p in rows),
    }
    categories = sorted({i["category"] for i in items})
    if category:
        items = [i for i in items if i["category"] == category]
    if side:
        items = [i for i in items if i["side"] == side]
    if flag:
        pred = {
            "TWO_PCT": lambda i: i["isTwoPct"], "TOP_TEN": lambda i: i["isTopTen"],
            "FLAGGED": lambda i: i["isTwoPct"] or i["isTopTen"], "MSME": lambda i: i["isMsme"],
            "CONTRADICTION": lambda i: i["hasContradiction"], "RESPONDED": lambda i: bool(i["respondedAt"]),
            "NOT_SENT": lambda i: i["questionnaireStatus"] == "NOT_SENT",
        }[flag]
        items = [i for i in items if pred(i)]
    return {"fy": fy, "fys": fys, "categories": categories, "summary": summary, "items": items}


def _cert_status(valid_until: date, today: date | None = None) -> tuple[str, int]:
    today = today or _today()
    days = (valid_until - today).days
    if days < 0:
        return "EXPIRED", days
    if days <= 30:
        return "EXPIRING", days
    return "VALID", days


def _cert_out(c: M.EsgInputCertificate, partner_names: dict[str, str] | None = None) -> dict:
    st, days = _cert_status(c.validUntil)
    return {"id": c.id, "partnerId": c.partnerId, "partnerName": (partner_names or {}).get(c.partnerId or "", c.holderName),
            "holderName": c.holderName, "certType": c.certType, "certNumber": c.certNumber, "scope": c.scope,
            "validFrom": _iso(c.validFrom), "validUntil": _iso(c.validUntil), "status": st, "daysToExpiry": days}


async def _evidence_rows(db: AsyncSession, questionnaire_ids: list[str]) -> list[M.EsgEvidence]:
    if not questionnaire_ids:
        return []
    return (await db.execute(
        select(M.EsgEvidence).join(M.EsgEvidenceLink, M.EsgEvidenceLink.evidenceId == M.EsgEvidence.id)
        .where(M.EsgEvidenceLink.recordId.in_(questionnaire_ids), M.EsgEvidenceLink.recordKind == "SUPPLIER_QUESTIONNAIRE",
               M.EsgEvidence.deletedAt.is_(None))
        .order_by(M.EsgEvidence.capturedAt)
    )).scalars().all()


def _ev_out(e: M.EsgEvidence) -> dict:
    return {"id": e.id, "name": e.originalName, "sizeBytes": e.sizeBytes, "mimeType": e.mimeType, "sha256": e.sha256,
            "capturedAt": _iso(e.capturedAt), "captureMethod": e.captureMethod}


def _answers_out(resps: list[M.SupplierResponse], ev: dict[str, M.EsgEvidence], defn: dict | None = None) -> list[dict]:
    """Submitted answers only: a supplier's unsent draft is theirs until they submit it."""
    qs = [(s["title"], q) for s in (defn or {}).get("sections", []) for q in s["questions"]] or [(t["section"], t) for t in TEMPLATE]
    meta = {q["code"]: (sec, q) for sec, q in qs}
    order = {q["code"]: i for i, (_, q) in enumerate(qs)}
    out = []
    for r in sorted([r for r in resps if not r.isDraft], key=lambda r: order.get(r.questionCode, 99)):
        sec, t = meta.get(r.questionCode, (None, {}))
        e = ev.get(r.evidenceId or "")
        out.append({"id": r.id, "questionCode": r.questionCode, "question": t.get("text", r.questionCode), "section": sec,
                    "kind": t.get("kind"), "unit": t.get("unit"), "answer": r.answer, "numericValue": r.numericValue,
                    "evidence": _ev_out(e) if e else None, "contradictsAudit": r.contradictsAudit,
                    "contradictionNote": r.contradictionNote, "answeredAt": _iso(r.answeredAt),
                    "reviewStatus": r.reviewStatus, "reviewComment": r.reviewComment})
    return out


async def _get_partner(db: AsyncSession, ctx: EsgCtx, partner_id: str) -> M.ValueChainPartner:
    p = await db.get(M.ValueChainPartner, partner_id)
    if p is None or p.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Partner not found")
    return p


@router.get("/value-chain/partners/{partner_id}")
async def partner_detail(partner_id: str, ctx: EsgCtx = Depends(require_esg(VC, VC_MOD)), db: AsyncSession = Depends(get_db)):
    p = await _get_partner(db, ctx, partner_id)
    _, rows = await _partners(db, ctx.partition, p.fyLabel)
    rank = _rank_map(rows).get(p.id)
    qs = (await _questionnaires(db, [p.id])).get(p.id, [])
    resps = (await db.execute(select(M.SupplierResponse).where(M.SupplierResponse.questionnaireId.in_([q.id for q in qs] or [""])))).scalars().all()
    by_q: dict[str, list[M.SupplierResponse]] = defaultdict(list)
    for r in resps:
        by_q[r.questionnaireId].append(r)
    evidence = await _evidence_rows(db, [q.id for q in qs])
    ev = {e.id: e for e in evidence}
    names = await user_names(db, {q.sentById for q in qs})
    reviews = {}
    if qs:
        for a in (await db.execute(select(M.EsgAuditLog).where(
            M.EsgAuditLog.partition == ctx.partition, M.EsgAuditLog.action.in_(["QUESTIONNAIRE_REVIEW", "QUESTIONNAIRE_ACCEPT"]),
            M.EsgAuditLog.entityId.in_([q.id for q in qs])))).scalars():
            reviews[a.entityId] = {"by": a.actorLabel, "at": _iso(a.createdAt),
                                   "note": (a.detailJson or {}).get("note") or (a.detailJson or {}).get("comment")}
    q_out = []
    for q in qs:
        defn = await SS.definition(db, ctx.partition, q.templateCode, q.templateVersion)
        q_out.append({
            "id": q.id, "templateCode": q.templateCode, "status": _q_state(q), "tokenPrefix": q.tokenPrefix,
            "sentBy": names.get(q.sentById), "sentAt": _iso(q.createdAt), "dueDate": _iso(q.dueDate), "respondedAt": _iso(q.respondedAt),
            "expiresAt": _iso(q.expiresAt), "expired": _expired(q), "accessCount": q.accessCount, "review": reviews.get(q.id),
            "templateVersion": q.templateVersion, "campaignId": q.campaignId, "submitCount": q.submitCount,
            "answers": _answers_out(by_q.get(q.id, []), ev, defn),
            "evidence": [_ev_out(e) for e in evidence if e.id in {x.evidenceId for x in by_q.get(q.id, [])}],
        })
    answered = _latest_answered(qs)
    latest_answers = {r.questionCode: r for r in by_q.get(answered.id, [])} if answered else {}
    s = p.auditFindingSummary or {}
    comparison = []
    for f in (s.get("findings") or []):
        code = AREA_QUESTION.get(f.get("area"))
        r = latest_answers.get(code) if code else None
        comparison.append({
            "area": f.get("area"), "result": f.get("result"), "note": f.get("note"), "questionCode": code,
            "question": TEMPLATE_BY_CODE.get(code or "", {}).get("text"),
            "answer": (r.answer if r and r.answer else (None if not r or r.numericValue is None else str(r.numericValue))),
            "contradicts": bool(r and r.contradictsAudit), "contradictionNote": r.contradictionNote if r else None,
        })
    contradictions = [{"questionnaireId": r.questionnaireId, "questionCode": r.questionCode,
                       "question": TEMPLATE_BY_CODE.get(r.questionCode, {}).get("text", r.questionCode),
                       "answer": r.answer, "note": r.contradictionNote} for r in resps if r.contradictsAudit and not r.isDraft]
    dq = (await db.execute(select(M.EsgDataQualityIssue).where(
        M.EsgDataQualityIssue.partition == ctx.partition, M.EsgDataQualityIssue.ruleCode == "DQ.SUPPLIER_CONTRADICTION"))).scalars().all()
    dq_for = [{"id": i.id, "status": i.status, "severity": i.severity, "message": i.message}
              for i in dq if (i.detailJson or {}).get("partnerId") == p.id]
    certs = (await db.execute(select(M.EsgInputCertificate).where(
        M.EsgInputCertificate.partition == ctx.partition, M.EsgInputCertificate.partnerId == p.id)
        .order_by(M.EsgInputCertificate.validUntil))).scalars().all()
    return {
        "partner": {"id": p.id, "code": p.code, "name": p.name, "side": p.side, "category": p.category, "state": p.state,
                    "country": p.country, "isMsme": p.isMsme, "fy": p.fyLabel, "spendInr": p.spendInr, "salesInr": p.salesInr,
                    "sharePct": p.sharePct, "rank": rank, "isTwoPct": p.isTwoPct, "isTopTen": p.isTopTen,
                    "contactEmail": p.contactEmail, "vendorProfileId": p.vendorProfileId,
                    "supplierScope3Tco2e": p.scope3EmissionsTco2e, "greenCreditNote": p.greenCreditNote},
        "audit": s or None, "comparison": comparison, "questionnaires": q_out, "contradictions": contradictions,
        "dqIssues": dq_for, "evidence": [_ev_out(e) for e in evidence],
        "certificates": [_cert_out(c, {p.id: p.name}) for c in certs],
        "template": TEMPLATE,
    }


class SendIn(BaseModel):
    dueDate: date | None = None
    note: str | None = Field(None, max_length=500)


@router.post("/value-chain/partners/{partner_id}/questionnaire")
async def send_questionnaire(partner_id: str, body: SendIn, request: Request,
                             ctx: EsgCtx = Depends(require_esg(VC, VC_MOD)), db: AsyncSession = Depends(get_db)):
    p = await _get_partner(db, ctx, partner_id)
    today = _today()
    due = body.dueDate or (today + timedelta(days=30))
    if due < today:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "The due date cannot be in the past")
    now = _now()
    expires = max(now + timedelta(days=QUESTIONNAIRE_TTL_DAYS), datetime.combine(due, datetime.min.time(), UTC) + timedelta(days=30))
    # Re-sending revokes any still-unanswered link to the same partner — one live link per partner.
    revoked = []
    for old in (await db.execute(select(M.SupplierQuestionnaire).where(
            M.SupplierQuestionnaire.partnerId == p.id, M.SupplierQuestionnaire.status == "SENT"))).scalars():
        if not _expired(old):
            old.expiresAt = now
            revoked.append(old.id)
    token = "vcq_" + secrets.token_urlsafe(32)
    q = M.SupplierQuestionnaire(partition=ctx.partition, partnerId=p.id, templateCode=TEMPLATE_CODE, tokenHash=_hash(token),
                                tokenPrefix=token[:TOKEN_PREFIX_LEN], status="SENT", sentById=ctx.user.id, dueDate=due,
                                expiresAt=expires, accessCount=0)
    db.add(q)
    await db.flush()
    await audit(db, ctx.partition, ctx.user, "QUESTIONNAIRE_SEND", "SupplierQuestionnaire", q.id,
                {"partnerId": p.id, "partnerCode": p.code, "tokenPrefix": q.tokenPrefix, "dueDate": due.isoformat(),
                 "revoked": revoked, "note": body.note, "ip": client_ip(request)})
    await db.commit()
    return {"id": q.id, "partnerId": p.id, "partnerName": p.name, "status": q.status, "tokenPrefix": q.tokenPrefix,
            "dueDate": due.isoformat(), "expiresAt": q.expiresAt.isoformat(), "token": token, "portalPath": f"{PORTAL_PATH}{token}",
            "revokedQuestionnaireIds": revoked,
            "notice": "This link is shown once. Copy it now and send it to the supplier contact — only a fingerprint is stored."}


class ReviewIn(BaseModel):
    note: str | None = Field(None, max_length=2000)
    reasonCode: str | None = Field(None, max_length=40)
    justification: str | None = Field(None, max_length=2000)


@router.post("/value-chain/questionnaires/{qid}/review")
async def review_questionnaire(qid: str, body: ReviewIn, ctx: EsgCtx = Depends(require_esg(VC, VC_MOD)), db: AsyncSession = Depends(get_db)):
    """Accept the answers: the same acceptance as the supplier review queue, with the same checks."""
    q = await db.get(M.SupplierQuestionnaire, qid)
    if q is None or q.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Questionnaire not found")
    if q.status != "RESPONDED":
        raise HTTPException(status.HTTP_409_CONFLICT, f"Only a responded questionnaire can be reviewed (this one is {q.status.lower()})")
    out = await SS.accept(db, ctx, q, body.note, body.reasonCode, body.justification, _now())
    await db.commit()
    return {"id": q.id, **out}


def _num(r: M.SupplierResponse | None) -> float | None:
    return r.numericValue if r is not None and r.numericValue is not None else None


@router.get("/value-chain/brsr")
async def value_chain_brsr(fy: str | None = None, ctx: EsgCtx = Depends(require_esg(VC, VC_MOD)), db: AsyncSession = Depends(get_db)):
    fy, rows = await _partners(db, ctx.partition, fy)
    qmap = await _questionnaires(db, [p.id for p in rows])
    ranks = _rank_map(rows)
    answered = {p.id: _latest_answered(qmap.get(p.id, []), accepted_only=True) for p in rows}
    waiting = {p.id for p in rows if not answered.get(p.id) and _latest_answered(qmap.get(p.id, []))}
    qids = [q.id for q in answered.values() if q]
    resp: dict[str, dict[str, M.SupplierResponse]] = defaultdict(dict)
    for r in (await db.execute(select(M.SupplierResponse).where(M.SupplierResponse.questionnaireId.in_(qids or [""])))).scalars():
        resp[r.questionnaireId][r.questionCode] = r

    def block(side: str) -> dict:
        ps = [p for p in rows if p.side == side and p.isTwoPct]
        basis = "spendInr" if side == "UPSTREAM" else "salesInr"
        total_value = sum(getattr(p, basis) for p in rows if p.side == side)
        flagged_value = sum(getattr(p, basis) for p in ps)
        resp_ps = [p for p in ps if answered.get(p.id)]
        resp_value = sum(getattr(p, basis) for p in resp_ps)

        def ans(p, code):
            q = answered.get(p.id)
            return resp[q.id].get(code) if q else None

        ren = [(getattr(p, basis), _num(ans(p, "RENEWABLE_PCT"))) for p in resp_ps]
        ren = [(w, v) for w, v in ren if v is not None]
        ghg = [_num(ans(p, "S1S2_TCO2E")) for p in resp_ps]
        ghg = [v for v in ghg if v is not None]
        water = [_num(ans(p, "WATER_KL")) for p in resp_ps]
        water = [v for v in water if v is not None]
        ww = [ans(p, "WASTEWATER_COMPLIANT") for p in resp_ps]
        ww = [r for r in ww if r is not None]
        mrsl = [ans(p, "MRSL_CONFORMANCE") for p in resp_ps]
        mrsl = [r for r in mrsl if r is not None]
        ltifr = [(getattr(p, basis), _num(ans(p, "LTIFR"))) for p in resp_ps]
        ltifr = [(w, v) for w, v in ltifr if v is not None]
        women = [(getattr(p, basis), _num(ans(p, "WOMEN_PCT"))) for p in resp_ps]
        women = [(w, v) for w, v in women if v is not None]

        def wavg(pairs):
            tw = sum(w for w, _ in pairs)
            return round(sum(w * v for w, v in pairs) / tw, 2) if tw > 0 else None

        ww_ok = [r for r in ww if _yes(r.answer) and not r.contradictsAudit]
        contra = [r for r in ww if r.contradictsAudit]
        nc = lambda v: v is None  # noqa: E731
        metrics = [
            {"code": "VC.COVERAGE_COUNT_PCT", "label": "Partners ≥ 2% that responded (by count)", "unit": "%",
             "value": round(len(resp_ps) * 100 / len(ps), 1) if ps else None},
            {"code": "VC.COVERAGE_VALUE_PCT", "label": f"Value of business covered by responses (share of ≥ 2% partners' {'purchases' if side == 'UPSTREAM' else 'sales'})",
             "unit": "%", "value": round(resp_value * 100 / flagged_value, 1) if flagged_value else None},
            {"code": "VC.S1S2_TCO2E", "label": "Scope 1 + 2 emissions reported by partners", "unit": "tCO2e",
             "value": round(sum(ghg), 1) if ghg else None, "basis": f"{len(ghg)} of {len(resp_ps)} respondents"},
            {"code": "VC.RENEWABLE_PCT", "label": "Renewable electricity share (weighted by value of business)", "unit": "%",
             "value": wavg(ren), "basis": f"{len(ren)} respondents"},
            {"code": "VC.WATER_KL", "label": "Water withdrawal reported by partners", "unit": "kL",
             "value": round(sum(water), 0) if water else None, "basis": f"{len(water)} respondents"},
            {"code": "VC.WASTEWATER_CONFORMANCE_PCT", "label": "Respondents declaring wastewater within limits (excluding audit contradictions)",
             "unit": "%", "value": round(len(ww_ok) * 100 / len(ww), 1) if ww else None,
             "basis": f"{len(ww_ok)} of {len(ww)}; {len(contra)} contradicted by a site audit or a failed test"},
            {"code": "VC.MRSL_CONFORMANCE_PCT", "label": "Respondents declaring MRSL conformance", "unit": "%",
             "value": round(sum(1 for r in mrsl if _yes(r.answer)) * 100 / len(mrsl), 1) if mrsl else None, "basis": f"{len(mrsl)} respondents"},
            {"code": "VC.LTIFR", "label": "LTIFR (weighted by value of business)", "unit": "per million hours worked", "value": wavg(ltifr),
             "basis": f"{len(ltifr)} respondents"},
            {"code": "VC.WOMEN_PCT", "label": "Women in partners' workforce (weighted)", "unit": "%", "value": wavg(women),
             "basis": f"{len(women)} respondents"},
        ]
        if not ctx.flags.get("ff_apparel"):
            metrics = [m for m in metrics if m["code"] not in APPAREL_METRICS]
        for m in metrics:
            m["computable"] = not nc(m["value"])
            if not m["computable"]:
                m["note"] = "No partner response carries this figure — cannot be computed (not shown as 0)."
        return {
            "side": side, "basis": "purchases" if side == "UPSTREAM" else "sales", "partnersTotal": sum(1 for p in rows if p.side == side),
            "partnersTwoPct": len(ps), "respondents": len(resp_ps), "awaitingReview": sum(1 for p in ps if p.id in waiting),
            "totalValueInr": total_value, "twoPctValueInr": flagged_value,
            "twoPctSharePct": round(flagged_value * 100 / total_value, 2) if total_value else None,
            "metrics": metrics, "contradictions": len(contra),
            "partners": [{"id": p.id, "code": p.code, "name": p.name, "rank": ranks.get(p.id), "sharePct": p.sharePct,
                          "responded": bool(answered.get(p.id)), "awaitingReview": p.id in waiting,
                          "status": _q_state((qmap.get(p.id) or [None])[0]),
                          "contradiction": any(r.contradictsAudit for r in (resp[answered[p.id].id].values() if answered.get(p.id) else []))}
                         for p in ps],
        }

    upstream = block("UPSTREAM")
    downstream = block("DOWNSTREAM")
    top = [p for p in rows if p.isTopTen]
    top.sort(key=lambda p: ranks.get(p.id, 999))
    green = [{"id": p.id, "code": p.code, "name": p.name, "rank": ranks.get(p.id), "sharePct": p.sharePct, "side": p.side,
              "greenCreditNote": p.greenCreditNote, "reported": bool(p.greenCreditNote)} for p in top]
    fys = sorted({f for (f,) in (await db.execute(select(M.ValueChainPartner.fyLabel).where(
        M.ValueChainPartner.partition == ctx.partition).distinct())).all()})
    return {"fy": fy, "fys": fys, "disclosureCode": "C.VC.CORE", "upstream": upstream, "downstream": downstream,
            "greenCredit": {"partners": green, "reported": sum(1 for g in green if g["reported"]), "total": len(green),
                            "note": "Green credits generated or procured by the top ten value-chain partners (BRSR Core, Principle 6 leadership)."},
            "method": ("Partners ≥ 2% of purchases (upstream) or sales (downstream) for the FY. Aggregates use each partner's latest "
                       "questionnaire whose answers a reviewer accepted; answers still waiting for review are not counted. Weighted averages are weighted by value of business. Answers contradicted by a site "
                       "audit are excluded from conformance counts and listed separately.")}


# ── value chain: PUBLIC supplier portal ─────────────────────────────────────
def _not_found() -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, "This questionnaire link is not valid. It may have expired or been replaced — ask the person who sent it for a new link.")


async def _by_token(db: AsyncSession, token: str) -> tuple[M.SupplierQuestionnaire, M.ValueChainPartner]:
    if not token or len(token) > 200 or not is_enabled_for_plant(VC_MOD, None) or not is_enabled_for_plant("ESG_CORE", None):
        raise _not_found()
    q = (await db.execute(select(M.SupplierQuestionnaire).where(M.SupplierQuestionnaire.tokenHash == _hash(token)))).scalar_one_or_none()
    if q is None or _expired(q):
        raise _not_found()
    p = await db.get(M.ValueChainPartner, q.partnerId)
    if p is None or p.partition != q.partition:
        raise _not_found()
    return q, p


async def _company(db: AsyncSession, partition: str) -> str:
    s = (await db.execute(select(M.EsgTenantSetting).where(M.EsgTenantSetting.partition == partition))).scalar_one_or_none()
    return s.companyName if s else "Our company"


def _portal_answer(r: M.SupplierResponse) -> dict:
    return {"questionCode": r.questionCode, "answer": r.answer, "numericValue": r.numericValue, "evidenceId": r.evidenceId}


@router.get("/portal/supplier/{token}")
async def portal_get(token: str, db: AsyncSession = Depends(get_db)):
    q, p = await _by_token(db, token)
    q.accessCount = (q.accessCount or 0) + 1
    answers = (await db.execute(select(M.SupplierResponse).where(M.SupplierResponse.questionnaireId == q.id))).scalars().all()
    previous: list[M.SupplierResponse] = []
    if not answers:
        prev_q = (await db.execute(select(M.SupplierQuestionnaire).where(
            M.SupplierQuestionnaire.partnerId == p.id, M.SupplierQuestionnaire.id != q.id,
            M.SupplierQuestionnaire.status.in_(["RESPONDED", "REVIEWED"])).order_by(M.SupplierQuestionnaire.respondedAt.desc()).limit(1))).scalar_one_or_none()
        if prev_q:
            previous = (await db.execute(select(M.SupplierResponse).where(M.SupplierResponse.questionnaireId == prev_q.id))).scalars().all()
    evidence = await _evidence_rows(db, [q.id])
    company = await _company(db, q.partition)
    await db.commit()
    return {
        "company": company, "partnerName": p.name, "fy": p.fyLabel, "status": q.status, "dueDate": _iso(q.dueDate),
        "respondedAt": _iso(q.respondedAt), "editable": q.status in LEGACY_EDITABLE,
        "questions": [{k: v for k, v in t.items()} for t in TEMPLATE],
        "answers": [_portal_answer(r) for r in answers],
        "previousAnswers": [{"questionCode": r.questionCode, "answer": r.answer, "numericValue": r.numericValue} for r in previous],
        "evidence": [{"id": e.id, "name": e.originalName, "sizeBytes": e.sizeBytes, "mimeType": e.mimeType} for e in evidence],
    }


# A link sent before the portal can still be answered, and re-answered until review.
LEGACY_EDITABLE = ("SENT", "IN_PROGRESS", "RESPONDED", "RETURNED")
ALLOWED_MIME = {"application/pdf", "text/csv", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}


@router.post("/portal/supplier/{token}/evidence")
async def portal_evidence(token: str, request: Request, file: UploadFile = File(...), questionCode: str | None = Form(None),
                          db: AsyncSession = Depends(get_db)):
    q, p = await _by_token(db, token)
    if q.status not in LEGACY_EDITABLE:
        raise HTTPException(status.HTTP_409_CONFLICT, "This questionnaire has been reviewed and can no longer be changed.")
    if questionCode and questionCode not in TEMPLATE_BY_CODE:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Unknown question")
    content = await file.read()
    if not content:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "The file is empty")
    if len(content) > 10 * 1024 * 1024:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "Files up to 10 MB are accepted")
    mime = (file.content_type or mimetypes.guess_type(file.filename or "")[0] or "application/octet-stream").split(";")[0]
    if not (mime in ALLOWED_MIME or mime.startswith("image/")):
        raise HTTPException(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "Upload a PDF, a photo, or a CSV / XLSX file")
    ext = mimetypes.guess_extension(mime) or ""
    sha, key = store_bytes(q.partition, content, ext)
    label = f"supplier:{q.tokenPrefix}"
    name = (file.filename or "evidence").replace("\\", "/").split("/")[-1][:200]
    e = M.EsgEvidence(partition=q.partition, plantId=None, storageKey=key, sha256=sha, sizeBytes=len(content), mimeType=mime,
                      originalName=name, captureMethod="UPLOAD", capturedById=label, capturedAt=_now())
    db.add(e)
    await db.flush()
    db.add(M.EsgEvidenceLink(evidenceId=e.id, recordId=q.id, recordKind="SUPPLIER_QUESTIONNAIRE"))
    db.add(M.EsgEvidenceAccess(evidenceId=e.id, userId=None, actorLabel=label, action="UPLOAD", ip=client_ip(request)))
    await audit(db, q.partition, None, "SUPPLIER_EVIDENCE_UPLOAD", "EsgEvidence", e.id,
                {"questionnaireId": q.id, "questionCode": questionCode, "sha256": sha, "ip": client_ip(request)}, actor_label=label)
    await db.commit()
    return {"id": e.id, "name": e.originalName, "sizeBytes": e.sizeBytes, "mimeType": mime, "questionCode": questionCode}


class AnswerIn(BaseModel):
    questionCode: str
    answer: str | None = Field(None, max_length=2000)
    numericValue: float | None = None
    evidenceId: str | None = None


class PortalSubmitIn(BaseModel):
    answers: list[AnswerIn]
    respondentName: str | None = Field(None, max_length=200)
    respondentRole: str | None = Field(None, max_length=200)


async def _refresh_dq(db: AsyncSession, partition: str) -> dict:
    latest = (await db.execute(select(M.EsgReportingPeriod.periodMonth).where(M.EsgReportingPeriod.partition == partition)
                               .order_by(M.EsgReportingPeriod.periodMonth.desc()).limit(1))).scalar_one_or_none()
    if latest is None:
        return {}
    sm = await site_map(db, partition)
    return await run_dq(db, partition, [latest], {k: v["name"] for k, v in sm.items()})


@router.post("/portal/supplier/{token}/submit")
async def portal_submit(token: str, body: PortalSubmitIn, request: Request, db: AsyncSession = Depends(get_db)):
    q, p = await _by_token(db, token)
    if q.status not in LEGACY_EDITABLE:
        raise HTTPException(status.HTTP_409_CONFLICT, "This questionnaire has been reviewed and can no longer be changed.")
    given: dict[str, AnswerIn] = {}
    errors: list[str] = []
    for a in body.answers:
        t = TEMPLATE_BY_CODE.get(a.questionCode)
        if t is None:
            errors.append(f"Unknown question {a.questionCode}")
            continue
        if t["kind"] in ("number", "percent"):
            if a.numericValue is None:
                continue
            if a.numericValue < 0 or (t["kind"] == "percent" and a.numericValue > 100):
                errors.append(f"{t['text']}: enter a value {'between 0 and 100' if t['kind'] == 'percent' else 'of 0 or more'} ({t['unit']})")
        elif not (a.answer or "").strip():
            continue
        given[a.questionCode] = a
    missing = [t["text"] for t in TEMPLATE if t["required"] and t["code"] not in given]
    if missing:
        errors.append("Please answer: " + "; ".join(missing))
    own_ev = {e.id for e in await _evidence_rows(db, [q.id])}
    for a in given.values():
        if a.evidenceId and a.evidenceId not in own_ev:
            errors.append(f"Evidence for {a.questionCode} was not uploaded with this questionnaire")
    if errors:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, {"message": errors[0], "errors": errors})

    existing = {r.questionCode: r for r in (await db.execute(select(M.SupplierResponse).where(
        M.SupplierResponse.questionnaireId == q.id))).scalars()}
    now = _now()
    for code, a in given.items():
        t = TEMPLATE_BY_CODE[code]
        text = (a.answer or "").strip() or None
        num = a.numericValue if t["kind"] in ("number", "percent") else None
        r = existing.pop(code, None)
        if r is None:
            r = M.SupplierResponse(questionnaireId=q.id, questionCode=code)
            db.add(r)
        r.answer, r.numericValue, r.evidenceId = text, num, a.evidenceId
        r.enteredValue, r.enteredUnit = num, t["unit"] if num is not None else None
        r.answeredAt, r.updatedAt, r.isDraft, r.reviewStatus, r.reviewComment = now, now, False, "PENDING", None
    for r in existing.values():  # answers withdrawn on resubmission
        await db.delete(r)
    q.status, q.respondedAt, q.submittedAt, q.submitCount = "RESPONDED", now, now, (q.submitCount or 0) + 1
    await db.flush()
    # The same checks as the portal, the audit cross-check among them. Nothing is used until a reviewer accepts.
    found = await SS.score(db, q, p, await SS.definition(db, q.partition, q.templateCode, q.templateVersion), now)
    label = f"supplier:{q.tokenPrefix}"
    await audit(db, q.partition, None, "SUPPLIER_RESPONSE_SUBMIT", "SupplierQuestionnaire", q.id,
                {"partnerId": p.id, "answers": len(given), "contradictions": sum(1 for f in found if f.rule == "AUDIT_CONTRADICTION"),
                 "flags": [f.rule for f in found], "respondentName": body.respondentName, "respondentRole": body.respondentRole,
                 "ip": client_ip(request)}, actor_label=label)
    await _refresh_dq(db, q.partition)
    await db.commit()
    return {"status": "RESPONDED", "respondedAt": now.isoformat(), "answers": len(given),
            "message": "Thank you — your answers have been received. They are reviewed before they are used."}


# ── chemistry ───────────────────────────────────────────────────────────────
CAPA_KINDS = ("CHEMISTRY", "WASTEWATER")  # the CAPAs the Chemistry page lists and closes


async def _site_checkers(db: AsyncSession, plant_ids: list[str]) -> dict[str, str]:
    from ..apparel import site_checks as SC
    return await SC.site_checkers(db, plant_ids)


async def _next_capa_no(db: AsyncSession, partition: str) -> int:
    from ..apparel import site_checks as SC
    return await SC.next_capa_no(db, partition)


def _chem_site():
    """Recording a site's results: any ESG user of the company with the feature on; who may record for
    which site is checked per site (``site_checks.can_record``)."""
    dep = require_esg("ESG.READ", CHEM_MOD)

    async def inner(ctx: EsgCtx = Depends(dep)) -> EsgCtx:
        need_flag(ctx, "ff_apparel")
        return ctx
    return inner


def _match_out(c: M.EsgSiteChemical, rules) -> dict | None:
    m = rules.substance(c.matchedCas or c.casNumber, c.testedConcentration, c.testedUnit) if (c.matchedCas or c.casNumber) else None
    return m.out() if m else None


async def assess_site_line(db: AsyncSession, ctx: EsgCtx, c: M.EsgSiteChemical, rules, now: datetime, sm: dict, checkers: dict,
                           existing: dict, numbering: list[int | None]) -> tuple[object, M.EsgIssueCapa | None, bool]:
    """Screen one site line; raise its CAPA when the restricted substance is above its group's limit.
    (result, the line's CAPA if any, whether it was raised now)."""
    from ..apparel import site_checks as SC

    r = rules.assess(c.productName, c.supplierName, c.casNumber, c.testedConcentration, c.testedUnit)
    c.conformance, c.zdhcLevel, c.screenNote = r.conformance, r.level, r.note
    c.matchedSubstanceId = r.match.row.id if r.match else None
    c.matchedCas = r.match.entry.cas if r.match else None
    c.zdhcProductId, c.screenedAt = (r.product.id if r.product else None), now
    capa = existing.get(c.id)
    if not r.failed_substance:
        return r, capa, False
    new = capa is None
    if new:
        if numbering[0] is None:
            numbering[0] = await SC.next_capa_no(db, ctx.partition)
        capa = SC.chem_capa(c, r.match, sm.get(c.plantId, {}).get("code") or "", f"{SC.CAPA_PREFIX}{numbering[0]:04d}",
                            checkers.get(c.plantId) or ctx.user.name, now.date())
        capa.createdAt = capa.updatedAt = now
        db.add(capa)
        await db.flush()
        existing[c.id] = capa
        numbering[0] += 1
        e = r.match.entry
        await audit(db, ctx.partition, ctx.user, "CAPA_RAISE", "EsgIssueCapa", capa.id,
                    {"refNo": capa.refNo, "kind": "CHEMISTRY", "chemicalId": c.id, "casNumber": e.cas, "group": e.group_code,
                     "substanceId": e.row.id, "tested": c.testedConcentration, "testedUnit": c.testedUnit, "limit": e.limit, "limitUnit": e.unit})
    c.capaRef = capa.refNo
    return r, capa, new


async def screen_sites(db: AsyncSession, ctx: EsgCtx, now: datetime) -> dict:
    """Screen the sites' inventories against the restricted-substance groups (a substance above its
    group's limit raises a CAPA) and, with ZDHC (WS4), the suppliers' inventories; then raise a CAPA
    for every wastewater exceedance that has none. Re-runnable: nothing is raised twice."""
    from ..apparel import rsl as R
    from ..apparel import site_checks as SC
    from ..apparel import zdhc as Z

    subs = (await db.execute(select(M.EsgRestrictedSubstance).where(M.EsgRestrictedSubstance.partition == ctx.partition))).scalars().all()
    rules, zlist = await Z.screen_rules(db, ctx.partition, now.date())
    chems = [c for c in (await db.execute(select(M.EsgSiteChemical).where(M.EsgSiteChemical.partition == ctx.partition))).scalars()
             if ctx.can_see_site(c.plantId)]
    sm = await site_map(db, ctx.partition)
    existing = {c.sourceId: c for c in (await db.execute(select(M.EsgIssueCapa).where(
        M.EsgIssueCapa.partition == ctx.partition, M.EsgIssueCapa.sourceKind == "CHEMISTRY"))).scalars()}
    checkers = await SC.site_checkers(db, list({c.plantId for c in chems}))
    counts = {k: 0 for k in Z.CONFORMANCES}
    created: list[str] = []
    failures = []
    numbering: list[int | None] = [None]
    for c in chems:
        r, capa, new = await assess_site_line(db, ctx, c, rules, now, sm, checkers, existing, numbering)
        counts[c.conformance] += 1
        if new:
            created.append(capa.refNo)
        if not r.failed_substance:
            continue
        m = r.match
        failures.append({"chemicalId": c.id, "plantId": c.plantId, "siteCode": sm.get(c.plantId, {}).get("code"),
                         "productName": c.productName, "casNumber": m.entry.cas, "substance": m.entry.substance, "listCode": m.entry.row.listCode,
                         "group": m.entry.group_name, "testedValue": c.testedConcentration, "testedUnit": c.testedUnit,
                         "limitValue": m.entry.limit, "limitUnit": m.entry.unit, "capaRef": capa.refNo, "capaId": capa.id})
    suppliers = await Z.screen_suppliers(db, ctx, rules, now)
    ww = [t for t in await SC.failing_site_tests(db, ctx.partition) if ctx.can_see_site(t.plantId)]
    ww_capas = await SC.raise_ww_capas(db, ctx.partition, ctx.user, ww, now)
    created += [c.refNo for c in ww_capas]
    info = R.list_info(ctx.setting, list(subs))
    await audit(db, ctx.partition, ctx.user, "CHEMISTRY_SCREEN", "EsgSiteChemical", None,
                {"screened": len(chems), **counts, "capasCreated": created, "zdhcList": zlist.id if zlist else None,
                 "restrictedList": info["label"] if info else None, "wastewaterCapas": [c.refNo for c in ww_capas],
                 "suppliers": {k: v for k, v in suppliers.items() if k != "findings"}})
    return {"screened": len(chems), "conformant": counts["CONFORMANT"], "notFound": counts["NOT_FOUND"], "nonConformant": counts["NON_CONFORMANT"],
            "needsTest": counts["NEEDS_TEST"], "unscreened": counts["UNSCREENED"], "capasCreated": created,
            "wastewaterCapasCreated": [c.refNo for c in ww_capas], "failures": failures, "screenedAt": now.isoformat(),
            "rslVersion": subs[0].listVersion if subs else None, "restrictedList": info,
            "zdhcList": {"id": zlist.id, "version": zlist.listVersion, "fileName": zlist.fileName} if zlist else None, "suppliers": suppliers}


@router.post("/chemistry/screen")
async def chemistry_screen(ctx: EsgCtx = Depends(_chem()), db: AsyncSession = Depends(get_db)):
    """Screen the sites' and suppliers' inventories and raise the CAPAs that are due (see ``screen_sites``)."""
    out = await screen_sites(db, ctx, _now())
    await db.commit()
    return out


@router.get("/chemistry/summary")
async def chemistry_summary(ctx: EsgCtx = Depends(_chem()), db: AsyncSession = Depends(get_db)):
    sm = await site_map(db, ctx.partition)
    rows = (await db.execute(select(M.EsgSiteChemical.plantId, M.EsgSiteChemical.conformance, func.count(), func.max(M.EsgSiteChemical.screenedAt))
                             .where(M.EsgSiteChemical.partition == ctx.partition)
                             .group_by(M.EsgSiteChemical.plantId, M.EsgSiteChemical.conformance))).all()
    from ..apparel import rsl as R
    from ..apparel import site_checks as SC

    per: dict[str, dict] = {}
    for pid, conf, n, last in rows:
        if not ctx.can_see_site(pid):
            continue
        d = per.setdefault(pid, {"total": 0, "CONFORMANT": 0, "NOT_FOUND": 0, "NON_CONFORMANT": 0, "NEEDS_TEST": 0, "UNSCREENED": 0, "screenedAt": None})
        d["total"] += n
        d[conf] = d.get(conf, 0) + n
        if last and (d["screenedAt"] is None or last > d["screenedAt"]):
            d["screenedAt"] = last
    capas = [c for c in (await db.execute(select(M.EsgIssueCapa).where(M.EsgIssueCapa.partition == ctx.partition,
                                                                       M.EsgIssueCapa.sourceKind.in_(CAPA_KINDS)))).scalars().all()
             if ctx.can_see_site(c.plantId)]
    ww_map: dict[str, list[int]] = {}
    for t in (await db.execute(select(M.EsgWastewaterTest).where(M.EsgWastewaterTest.partition == ctx.partition))).scalars():
        w = ww_map.setdefault(t.plantId, [0, 0])
        w[0] += 1
        w[1] += 0 if SC.ww_passed(t) else 1
    sites = []
    for pid, d in per.items():
        s = sm.get(pid, {})
        st = ("NOT_SCREENED" if d["screenedAt"] is None else "NON_CONFORMANT" if d["NON_CONFORMANT"]
              else "NEEDS_TEST" if d["NEEDS_TEST"] else "CONFORMANT")
        n, f = ww_map.get(pid, (0, 0))
        sites.append({"plantId": pid, "siteCode": s.get("code"), "siteName": s.get("name"), "total": d["total"],
                      "conformant": d["CONFORMANT"], "notFound": d["NOT_FOUND"], "nonConformant": d["NON_CONFORMANT"], "needsTest": d["NEEDS_TEST"],
                      "unscreened": d["UNSCREENED"], "screenedAt": _iso(d["screenedAt"]), "status": st,
                      "screenedPct": round((d["total"] - d["UNSCREENED"]) * 100 / d["total"], 1) if d["total"] and d["screenedAt"] else 0.0,
                      "openCapas": sum(1 for c in capas if c.plantId == pid and c.status == "OPEN"),
                      "wastewaterTests": n, "wastewaterFailures": f})
    sites.sort(key=lambda x: x["siteCode"] or "")
    certs = (await db.execute(select(M.EsgInputCertificate).where(M.EsgInputCertificate.partition == ctx.partition))).scalars().all()
    cst = [_cert_status(c.validUntil)[0] for c in certs]
    last = max((s["screenedAt"] for s in sites if s["screenedAt"]), default=None)
    subs = (await db.execute(select(M.EsgRestrictedSubstance).where(M.EsgRestrictedSubstance.partition == ctx.partition).limit(1))).scalars().all()
    info = R.list_info(ctx.setting, list(subs))
    return {"sites": sites, "lastScreenedAt": last, "rslVersion": subs[0].listVersion if subs else None, "restrictedList": info,
            "totals": {"sites": len(sites), "chemicals": sum(s["total"] for s in sites), "conformant": sum(s["conformant"] for s in sites),
                       "notFound": sum(s["notFound"] for s in sites), "nonConformant": sum(s["nonConformant"] for s in sites),
                       "needsTest": sum(s["needsTest"] for s in sites), "unscreened": sum(s["unscreened"] for s in sites),
                       "sitesNonConformant": sum(1 for s in sites if s["status"] == "NON_CONFORMANT"),
                       "openCapas": sum(1 for c in capas if c.status == "OPEN"),
                       "openCapasChemistry": sum(1 for c in capas if c.status == "OPEN" and c.sourceKind == "CHEMISTRY"),
                       "openCapasWastewater": sum(1 for c in capas if c.status == "OPEN" and c.sourceKind == "WASTEWATER"),
                       "wastewaterFailures": sum(s["wastewaterFailures"] for s in sites),
                       "certificatesExpiring": cst.count("EXPIRING"), "certificatesExpired": cst.count("EXPIRED")}}


CONFORMANCE_RE = "^(CONFORMANT|NOT_FOUND|NON_CONFORMANT|NEEDS_TEST|UNSCREENED)(,(CONFORMANT|NOT_FOUND|NON_CONFORMANT|NEEDS_TEST|UNSCREENED))*$"


def _chem_line_out(c: M.EsgSiteChemical, sm: dict, subs: dict, capas: dict, rules) -> dict:
    s = subs.get(c.matchedSubstanceId or "")
    capa = capas.get(c.capaRef or "")
    match = _match_out(c, rules) if rules is not None and c.matchedSubstanceId else None
    return {"id": c.id, "plantId": c.plantId, "siteCode": sm.get(c.plantId, {}).get("code"), "productName": c.productName,
            "supplierName": c.supplierName, "casNumber": c.casNumber, "usage": c.usage, "quantityKg": c.quantityKg,
            "conformance": c.conformance, "screenedAt": _iso(c.screenedAt), "zdhcLevel": c.zdhcLevel, "screenNote": c.screenNote,
            "matchedSubstance": ({"id": s.id, "substance": match["substance"] if match else s.substance, "listCode": s.listCode,
                                  "substanceGroup": s.substanceGroup, "casNumber": match["casNumber"] if match else s.casNumber,
                                  "group": match["group"] if match else s.substanceGroup,
                                  "limitValue": match["limitValue"] if match else s.limitValue,
                                  "limitUnit": match["limitUnit"] if match else s.limitUnit} if s else None),
            "match": match,
            "test": ({"value": c.testedConcentration, "unit": c.testedUnit or (match or {}).get("limitUnit") or "mg/kg", "reportRef": c.testReportRef,
                      "testedOn": _iso(c.testedOn)} if c.testedConcentration is not None else None),
            "capa": ({"id": capa.id, "refNo": capa.refNo, "status": capa.status, "dueDate": _iso(capa.dueDate), "ownerName": capa.ownerName}
                     if capa else None)}


@router.get("/chemistry/inventory")
async def chemistry_inventory(plantId: str | None = None,
                              conformance: str | None = Query(None, pattern=CONFORMANCE_RE),
                              ctx: EsgCtx = Depends(_chem()), db: AsyncSession = Depends(get_db)):
    """Site inventory lines. ``conformance`` takes one state or several, comma-separated
    (``NON_CONFORMANT,NEEDS_TEST`` lists every line that needs action on a restricted substance)."""
    from ..apparel import zdhc as Z

    q = select(M.EsgSiteChemical).where(M.EsgSiteChemical.partition == ctx.partition)
    if plantId:
        if not ctx.can_see_site(plantId):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "This site is outside your ESG scope.")
        q = q.where(M.EsgSiteChemical.plantId == plantId)
    if conformance:
        q = q.where(M.EsgSiteChemical.conformance.in_(conformance.split(",")))
    rows = [c for c in (await db.execute(q)).scalars().all() if ctx.can_see_site(c.plantId)]
    subs = {s.id: s for s in (await db.execute(select(M.EsgRestrictedSubstance).where(M.EsgRestrictedSubstance.partition == ctx.partition))).scalars()}
    capas = {c.refNo: c for c in (await db.execute(select(M.EsgIssueCapa).where(M.EsgIssueCapa.partition == ctx.partition))).scalars()}
    sm = await site_map(db, ctx.partition)
    rules = Z.Screen(list(subs.values()), [], _today())
    order = {"NON_CONFORMANT": 0, "NEEDS_TEST": 1, "NOT_FOUND": 2, "UNSCREENED": 3, "CONFORMANT": 4}
    rows.sort(key=lambda c: (order.get(c.conformance, 4), sm.get(c.plantId, {}).get("code") or "", c.productName))
    out = [_chem_line_out(c, sm, subs, capas, rules) for c in rows]
    return {"items": out, "total": len(out)}


class ChemTestIn(BaseModel):
    concentration: float = Field(..., ge=0)
    unit: str = Field("mg/kg", min_length=1, max_length=12)
    reportRef: str = Field(..., min_length=2, max_length=200)
    testedOn: date


@router.post("/chemistry/inventory/{chem_id}/test")
async def chemistry_record_test(chem_id: str, body: ChemTestIn, ctx: EsgCtx = Depends(_chem_site()), db: AsyncSession = Depends(get_db)):
    """A lab result for the restricted substance in a site's product. The line is screened again at
    once; above its group's limit it raises its CAPA. The site's checker or contributor, or the
    sustainability team, may record it."""
    from ..apparel import rsl as R
    from ..apparel import site_checks as SC
    from ..apparel import zdhc as Z

    c = await db.get(M.EsgSiteChemical, chem_id)
    if c is None or c.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Inventory line not found")
    await SC.can_record(db, ctx, c.plantId)
    if body.testedOn > _today():
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The test date is in the future.")
    unit = body.unit.strip()
    if unit not in R.UNITS:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Give the result in one of: {', '.join(sorted(R.UNITS))}.")
    before = {"testedConcentration": c.testedConcentration, "testedUnit": c.testedUnit, "testReportRef": c.testReportRef,
              "testedOn": _iso(c.testedOn), "conformance": c.conformance}
    c.testedConcentration, c.testedUnit, c.testReportRef, c.testedOn = body.concentration, unit, body.reportRef.strip(), body.testedOn
    rules, _lst = await Z.screen_rules(db, ctx.partition, _today())
    now = _now()
    sm = await site_map(db, ctx.partition)
    existing = {x.sourceId: x for x in (await db.execute(select(M.EsgIssueCapa).where(
        M.EsgIssueCapa.partition == ctx.partition, M.EsgIssueCapa.sourceKind == "CHEMISTRY", M.EsgIssueCapa.sourceId == c.id))).scalars()}
    r, capa, new = await assess_site_line(db, ctx, c, rules, now, sm, await SC.site_checkers(db, [c.plantId]), existing, [None])
    await audit(db, ctx.partition, ctx.user, "CHEMICAL_TEST_RECORD", "EsgSiteChemical", c.id,
                {"plantId": c.plantId, "productName": c.productName, "capaRaised": capa.refNo if new else None}, before=before,
                after={"testedConcentration": c.testedConcentration, "testedUnit": unit, "testReportRef": c.testReportRef,
                       "testedOn": _iso(c.testedOn), "conformance": c.conformance})
    await db.commit()
    subs = {s.id: s for s in (await db.execute(select(M.EsgRestrictedSubstance).where(M.EsgRestrictedSubstance.partition == ctx.partition))).scalars()}
    return {**_chem_line_out(c, sm, subs, {capa.refNo: capa} if capa else {}, rules), "capaRaised": capa.refNo if new else None}


@router.get("/chemistry/rsl")
async def chemistry_rsl(ctx: EsgCtx = Depends(_chem()), db: AsyncSession = Depends(get_db)):
    """The company's list, row by row and read as substance groups (each group's limit and member CAS numbers)."""
    from ..apparel import rsl as R

    rows = (await db.execute(select(M.EsgRestrictedSubstance).where(M.EsgRestrictedSubstance.partition == ctx.partition)
                             .order_by(M.EsgRestrictedSubstance.listCode, M.EsgRestrictedSubstance.substanceGroup, M.EsgRestrictedSubstance.substance))).scalars().all()
    ent = R.entries(list(rows))
    return {"items": [{"id": s.id, "listCode": s.listCode, "listVersion": s.listVersion, "casNumber": s.casNumber, "substance": s.substance,
                       "substanceGroup": s.substanceGroup, "group": ent[s.casNumber.strip()].group_name if s.casNumber.strip() in ent else s.substanceGroup,
                       "limitValue": s.limitValue, "limitUnit": s.limitUnit} for s in rows],
            "listVersion": rows[0].listVersion if rows else None, "restrictedList": R.list_info(ctx.setting, list(rows)),
            "groups": R.groups_out(list(rows)),
            "counts": {"RSL": sum(1 for s in rows if s.listCode == "RSL"), "MRSL": sum(1 for s in rows if s.listCode == "MRSL")}}


def _ww_test_out(t: M.EsgWastewaterTest, sm: dict, capa: M.EsgIssueCapa | None = None) -> dict:
    from ..apparel import site_checks as SC

    lo, hi = SC.ww_limits(t)
    passed = SC.ww_passed(t)
    side, pct = SC.ww_exceedance(t)
    return {"id": t.id, "plantId": t.plantId, "siteCode": sm.get(t.plantId, {}).get("code"), "sampleDate": _iso(t.sampleDate),
            "labName": t.labName, "parameter": t.parameter, "value": t.value, "unit": t.unit, "limitValue": t.limitValue,
            "limitMin": lo, "limitMax": hi, "limit": SC.ww_limit_text(t), "passed": passed, "side": side,
            "exceedancePct": pct, "recordedAt": _iso(t.recordedAt), "reportRef": t.reportRef,
            "capa": ({"id": capa.id, "refNo": capa.refNo, "ownerName": capa.ownerName, "dueDate": _iso(capa.dueDate), "status": capa.status,
                      "overdue": capa.status == "OPEN" and capa.dueDate < _today()} if capa else None)}


def _capa_out(c: M.EsgIssueCapa, sm: dict, chem: M.EsgSiteChemical | None = None, ww: M.EsgWastewaterTest | None = None) -> dict:
    return {"id": c.id, "refNo": c.refNo, "sourceKind": c.sourceKind, "sourceId": c.sourceId, "plantId": c.plantId,
            "siteCode": sm.get(c.plantId or "", {}).get("code"), "siteName": sm.get(c.plantId or "", {}).get("name"),
            "title": c.title, "action": c.action, "ownerName": c.ownerName, "dueDate": _iso(c.dueDate), "status": c.status,
            "overdue": c.status == "OPEN" and c.dueDate < _today(), "createdAt": _iso(c.createdAt), "updatedAt": _iso(c.updatedAt),
            "chemical": ({"id": chem.id, "productName": chem.productName, "casNumber": chem.casNumber, "conformance": chem.conformance,
                          "matchedCas": chem.matchedCas, "testedValue": chem.testedConcentration, "testedUnit": chem.testedUnit}
                         if chem else None),
            "wastewater": ({k: v for k, v in _ww_test_out(ww, sm).items() if k != "capa"} if ww else None)}


@router.get("/chemistry/capas")
async def chemistry_capas(state: str | None = Query(None, pattern="^(OPEN|CLOSED)$"),
                          kind: str | None = Query(None, pattern="^(CHEMISTRY|WASTEWATER)$"),
                          ctx: EsgCtx = Depends(_chem()), db: AsyncSession = Depends(get_db)):
    """Corrective actions of the sites: restricted substances (CHEMISTRY) and wastewater exceedances (WASTEWATER)."""
    q = select(M.EsgIssueCapa).where(M.EsgIssueCapa.partition == ctx.partition, M.EsgIssueCapa.sourceKind.in_([kind] if kind else CAPA_KINDS))
    if state:
        q = q.where(M.EsgIssueCapa.status == state)
    rows = [c for c in (await db.execute(q.order_by(M.EsgIssueCapa.refNo))).scalars().all() if ctx.can_see_site(c.plantId)]
    ids = [r.sourceId for r in rows] or [""]
    chems = {c.id: c for c in (await db.execute(select(M.EsgSiteChemical).where(M.EsgSiteChemical.id.in_(ids)))).scalars()}
    tests = {t.id: t for t in (await db.execute(select(M.EsgWastewaterTest).where(M.EsgWastewaterTest.id.in_(ids)))).scalars()}
    sm = await site_map(db, ctx.partition)
    return {"items": [_capa_out(c, sm, chems.get(c.sourceId) if c.sourceKind == "CHEMISTRY" else None,
                                tests.get(c.sourceId) if c.sourceKind == "WASTEWATER" else None) for c in rows]}


class CloseIn(BaseModel):
    note: str = Field(..., min_length=5, max_length=2000)


@router.post("/chemistry/capas/{capa_id}/close")
async def chemistry_capa_close(capa_id: str, body: CloseIn, ctx: EsgCtx = Depends(_chem()), db: AsyncSession = Depends(get_db)):
    c = await db.get(M.EsgIssueCapa, capa_id)
    if c is None or c.partition != ctx.partition or not ctx.can_see_site(c.plantId):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "CAPA not found")
    if c.status != "OPEN":
        raise HTTPException(status.HTTP_409_CONFLICT, "This CAPA is already closed")
    c.status = "CLOSED"
    c.updatedAt = _now()  # set here, so the reply needs no reload of a server-side default
    c.action = f"{c.action}\n\nClosed {day(_today())} by {ctx.user.name}: {body.note.strip()}"
    await audit(db, ctx.partition, ctx.user, "CAPA_CLOSE", "EsgIssueCapa", c.id, {"refNo": c.refNo, "note": body.note.strip()})
    await db.commit()
    sm = await site_map(db, ctx.partition)
    return _capa_out(c, sm)


@router.get("/chemistry/wastewater")
async def chemistry_wastewater(plantId: str | None = None, ctx: EsgCtx = Depends(_chem()), db: AsyncSession = Depends(get_db)):
    """Site wastewater results, each judged against its limits (both sides), with the CAPA a failing one raised."""
    from ..apparel import site_checks as SC

    sm = await site_map(db, ctx.partition)
    all_rows = [t for t in (await db.execute(select(M.EsgWastewaterTest).where(M.EsgWastewaterTest.partition == ctx.partition)
                                             .order_by(M.EsgWastewaterTest.sampleDate.desc(), M.EsgWastewaterTest.parameter))).scalars().all()
                if ctx.can_see_site(t.plantId)]
    ok = {t.id: SC.ww_passed(t) for t in all_rows}
    fac: dict[str, dict] = {}
    for t in all_rows:
        f = fac.setdefault(t.plantId, {"plantId": t.plantId, "siteCode": sm.get(t.plantId, {}).get("code"),
                                       "siteName": sm.get(t.plantId, {}).get("name"), "tests": 0, "failures": 0, "samples": set(), "lastSample": None})
        f["tests"] += 1
        f["failures"] += 0 if ok[t.id] else 1
        f["samples"].add(t.sampleDate)
        f["lastSample"] = max(f["lastSample"] or t.sampleDate, t.sampleDate)
    facilities = sorted([{**{k: v for k, v in f.items() if k != "samples"}, "samples": len(f["samples"]), "lastSample": _iso(f["lastSample"])}
                         for f in fac.values()], key=lambda f: f["siteCode"] or "")
    if plantId:
        if not ctx.can_see_site(plantId):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "This site is outside your ESG scope.")
        rows = [t for t in all_rows if t.plantId == plantId]
    else:
        rows = all_rows
    failing = [t.id for t in rows if not ok[t.id]]
    capas = {c.sourceId: c for c in (await db.execute(select(M.EsgIssueCapa).where(
        M.EsgIssueCapa.partition == ctx.partition, M.EsgIssueCapa.sourceKind == "WASTEWATER",
        M.EsgIssueCapa.sourceId.in_(failing or [""])))).scalars()}
    return {"facilities": facilities, "plantId": plantId, "items": [_ww_test_out(t, sm, capas.get(t.id)) for t in rows],
            "failures": len(failing), "withoutCapa": sum(1 for i in failing if i not in capas)}


class SiteWwResult(BaseModel):
    parameter: str = Field(..., min_length=1, max_length=80)
    value: float
    unit: str = Field(..., max_length=20)
    limitMin: float | None = None  # the site's consent limits, when stricter than the company's
    limitMax: float | None = None


class SiteWwIn(BaseModel):
    plantId: str
    sampleDate: date
    labName: str = Field(..., min_length=2, max_length=200)
    reportRef: str | None = Field(None, max_length=200)
    results: list[SiteWwResult] = Field(..., min_length=1, max_length=60)


@router.post("/chemistry/wastewater")
async def chemistry_record_wastewater(body: SiteWwIn, ctx: EsgCtx = Depends(_chem_site()), db: AsyncSession = Depends(get_db)):
    """Record a site's wastewater lab report. Each parameter is judged against its limits; every
    exceedance raises a CAPA for the site's checker, due 30 days from now. The site's checker or
    contributor, or the sustainability team, may record it."""
    from ..apparel import site_checks as SC

    sm = await site_map(db, ctx.partition)
    if body.plantId not in sm:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Site not found")
    await SC.can_record(db, ctx, body.plantId)
    if body.sampleDate > _today():
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The sample date is in the future.")
    rows, capas = await SC.record_site_tests(db, ctx, plant_id=body.plantId, sample_date=body.sampleDate, lab=body.labName.strip(),
                                             report_ref=(body.reportRef or "").strip() or None, results=[r.model_dump() for r in body.results],
                                             now=_now())
    await db.commit()
    by = {c.sourceId: c for c in capas}
    return {"items": [_ww_test_out(t, sm, by.get(t.id)) for t in rows], "failed": [t.parameter for t in rows if not t.passed],
            "capas": [{"refNo": c.refNo, "ownerName": c.ownerName, "dueDate": _iso(c.dueDate), "title": c.title} for c in capas]}


@router.get("/chemistry/certificates")
async def chemistry_certificates(status_: str | None = Query(None, alias="status", pattern="^(VALID|EXPIRING|EXPIRED)$"),
                                 ctx: EsgCtx = Depends(_chem()), db: AsyncSession = Depends(get_db)):
    certs = (await db.execute(select(M.EsgInputCertificate).where(M.EsgInputCertificate.partition == ctx.partition)
                              .order_by(M.EsgInputCertificate.validUntil))).scalars().all()
    pnames = {pid: n for pid, n in (await db.execute(select(M.ValueChainPartner.id, M.ValueChainPartner.name).where(
        M.ValueChainPartner.partition == ctx.partition))).all()}
    items = [_cert_out(c, pnames) for c in certs]
    counts = {k: sum(1 for i in items if i["status"] == k) for k in ("VALID", "EXPIRING", "EXPIRED")}
    if status_:
        items = [i for i in items if i["status"] == status_]
    return {"asOf": _today().isoformat(), "counts": counts, "items": items}

