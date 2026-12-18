"""Supplier portal (WS7) working with the database: questionnaire versions and
their wording in each language, answers and drafts, checks, submission, review,
campaigns, reminders and the scorecard.

Nothing a supplier sends is used until a reviewer accepts it. Accepting is what
writes the partner's supplier-specific Scope 3 figure, and when that year already
has issued results the change is flagged for a restatement.
"""

from __future__ import annotations

import hashlib
import secrets
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

from fastapi import HTTPException, status
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import User

from .. import models as M
from ..access import EsgCtx, audit
from ..common import site_map, user_names
from ..dq import run_dq
from ..formatting import IST, count, day, num
from ..jobs import job
from ..models_quality import REASON_CODES, EsgQualityRule
from ..models_supplier import (C_ACTIVE, Q_ACCEPTED, Q_IN_PROGRESS, Q_RETURNED, Q_SENT, Q_SUBMITTED, R_ACCEPTED, R_PENDING,
                               R_RETURNED, T_PUBLISHED, TR_MACHINE, TR_REVIEWED, EsgQuestionnaireTemplate, EsgSupplierAnomaly,
                               EsgSupplierCampaign, EsgSupplierContact, EsgSupplierPrefill, EsgTranslation)
from ..notify import email, people_in_role, people_with, tell
from ..tenancy import tenant
from . import auth
from . import checks as C
from . import templates as T

UTC = timezone.utc
OPEN_STATES = (Q_SENT, Q_IN_PROGRESS, Q_RETURNED)
ANSWERED = (Q_SUBMITTED, Q_ACCEPTED)
MIN_JUSTIFICATION = 20
DEFAULT_SETTINGS = {"otp": False, "scorecard": True, "machineTranslations": True}


def now_utc() -> datetime:
    return datetime.now(UTC)


def portal_settings(setting: M.EsgTenantSetting | None) -> dict:
    return DEFAULT_SETTINGS | ((setting.settingsJson or {}).get("supplierPortal") or {} if setting else {})


async def tenant_setting(db: AsyncSession, partition: str) -> M.EsgTenantSetting | None:
    return (await db.execute(select(M.EsgTenantSetting).where(M.EsgTenantSetting.partition == partition))).scalar_one_or_none()


# ── questionnaire versions and wording ──────────────────────────────────────
async def template_row(db: AsyncSession, partition: str, code: str, version: int) -> EsgQuestionnaireTemplate | None:
    Q = EsgQuestionnaireTemplate
    return (await db.execute(select(Q).where(Q.partition == partition, Q.code == code, Q.version == version))).scalar_one_or_none()


async def definition(db: AsyncSession, partition: str, code: str, version: int) -> dict:
    row = await template_row(db, partition, code, version)
    if row is not None:
        return await _for_company(db, partition, row.definitionJson)
    built = T.BUILT_IN.get((code, version))
    if built is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Questionnaire {code} version {version} does not exist")
    return await _for_company(db, partition, built)


# Chemicals and wastewater are asked of apparel suppliers only (WS4: ``ff_apparel``).
APPAREL_QUESTIONS = frozenset({"HAS_ETP", "WASTEWATER_COMPLIANT", "MRSL_CONFORMANCE", "CHEM_INVENTORY"})


async def _for_company(db: AsyncSession, partition: str, defn: dict) -> dict:
    from ..flags import load_flags

    if (await load_flags(db, partition)).get("ff_apparel"):
        return defn
    sections = []
    for s in defn.get("sections") or []:
        qs = [q for q in s.get("questions") or [] if q.get("code") not in APPAREL_QUESTIONS]
        if qs:
            sections.append({**s, "questions": qs})
    return {**defn, "sections": sections}


async def latest_published(db: AsyncSession, partition: str, code: str) -> EsgQuestionnaireTemplate | None:
    Q = EsgQuestionnaireTemplate
    return (await db.execute(select(Q).where(Q.partition == partition, Q.code == code, Q.status == T_PUBLISHED)
                             .order_by(Q.version.desc()).limit(1))).scalar_one_or_none()


async def localised(db: AsyncSession, partition: str, code: str, defn: dict, locale: str, machine_ok: bool) -> tuple[dict, dict]:
    if locale == "en":
        return defn, {}
    tr = {t.key: (t.text, t.status, t.sourceHash) for t in (await db.execute(select(EsgTranslation).where(
        EsgTranslation.partition == partition, EsgTranslation.namespace == f"qt:{code}", EsgTranslation.locale == locale))).scalars()
          if machine_ok or t.status == TR_REVIEWED}
    if machine_ok:
        # Versions share keys, so a stored draft may be of another version's English. The drafts
        # shipped with the built-in wording fill those gaps, so no built-in string shows in English.
        from .glossary import DRAFTS

        for key, english in T.text_keys(defn).items():
            t = tr.get(key)
            if (t is None or t[2] != T.source_hash(english)) and locale in DRAFTS.get(english, {}):
                tr[key] = (DRAFTS[english][locale], TR_MACHINE, T.source_hash(english))
    return T.localise(defn, tr)


BUILT_IN_NOTE = {1: "Version 1 is the questionnaire used before the supplier portal.",
                 3: "Version 3 asks about all nine BRSR Core attributes and works out intensities and shares from the figures given."}


async def publish_built_ins(db: AsyncSession, partition: str, user_id: str | None = None) -> int:
    """Store the built-in versions a company does not have yet. Returns how many were added.
    A version number the company already used for its own wording keeps that wording."""
    added = 0
    for (code, version), defn in sorted(T.BUILT_IN.items()):
        if await template_row(db, partition, code, version) is None:
            db.add(EsgQuestionnaireTemplate(partition=partition, code=code, version=version, title=defn["title"], status=T_PUBLISHED,
                                            definitionJson=defn, createdById=user_id, publishedById=user_id, publishedAt=now_utc(),
                                            note=BUILT_IN_NOTE.get(version)))
            added += 1
    await db.flush()
    return added


async def ensure_built_ins(db: AsyncSession, partition: str, user_id: str | None = None) -> int:
    """``publish_built_ins`` for a request that may race another: losing the race is fine."""
    from sqlalchemy.exc import IntegrityError

    try:
        async with db.begin_nested():
            return await publish_built_ins(db, partition, user_id)
    except IntegrityError:
        return 0


async def default_version(db: AsyncSession, partition: str) -> int:
    """What a new campaign asks: the latest published version, or the newest built-in one
    when the company has not stored it yet (it is stored when the campaign is created)."""
    latest = await latest_published(db, partition, T.CODE)
    if latest is None:
        return T.LATEST
    if latest.version < T.LATEST and await template_row(db, partition, T.CODE, T.LATEST) is None:
        return T.LATEST
    return latest.version


# ── answers ─────────────────────────────────────────────────────────────────
async def partner_of(db: AsyncSession, q: M.SupplierQuestionnaire) -> M.ValueChainPartner:
    p = (await db.execute(select(M.ValueChainPartner).where(M.ValueChainPartner.id == q.partnerId))).scalar_one_or_none()
    if p is None or p.partition != q.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Questionnaire not found")
    return p


async def responses(db: AsyncSession, qid: str) -> dict[str, M.SupplierResponse]:
    return {r.questionCode: r for r in (await db.execute(select(M.SupplierResponse).where(M.SupplierResponse.questionnaireId == qid))).scalars()}


def plain(rs: dict[str, M.SupplierResponse]) -> dict[str, dict]:
    return {c: {"answer": r.answer, "numericValue": r.numericValue, "evidenceId": r.evidenceId} for c, r in rs.items()
            if r.answer is not None or r.numericValue is not None or r.evidenceId}


async def evidence_of(db: AsyncSession, qid: str) -> list[M.EsgEvidence]:
    return list((await db.execute(
        select(M.EsgEvidence).join(M.EsgEvidenceLink, M.EsgEvidenceLink.evidenceId == M.EsgEvidence.id)
        .where(M.EsgEvidenceLink.recordId == qid, M.EsgEvidenceLink.recordKind == "SUPPLIER_QUESTIONNAIRE", M.EsgEvidence.deletedAt.is_(None))
        .order_by(M.EsgEvidence.capturedAt))).scalars())


async def earlier(db: AsyncSession, p: M.ValueChainPartner, q: M.SupplierQuestionnaire) -> tuple[M.SupplierQuestionnaire | None, str | None]:
    """The partner's answered questionnaire for the most recent earlier year: what 'last year' means."""
    rows = (await db.execute(select(M.SupplierQuestionnaire, M.ValueChainPartner.fyLabel)
                             .join(M.ValueChainPartner, M.ValueChainPartner.id == M.SupplierQuestionnaire.partnerId)
                             .where(M.ValueChainPartner.partition == p.partition, M.ValueChainPartner.code == p.code,
                                    M.ValueChainPartner.fyLabel < p.fyLabel, M.SupplierQuestionnaire.status.in_(ANSWERED),
                                    M.SupplierQuestionnaire.id != q.id))).all()
    if not rows:
        return None, None
    rows.sort(key=lambda r: (r[1], r[0].status == Q_ACCEPTED, r[0].submittedAt or r[0].createdAt))
    return rows[-1][0], rows[-1][1]


async def offered(db: AsyncSession, q: M.SupplierQuestionnaire, p: M.ValueChainPartner, defn: dict) -> dict[str, dict]:
    """Figures the supplier can confirm instead of typing: an import such as Higg first, then last year's answer."""
    out: dict[str, dict] = {}
    prev, prev_fy = await earlier(db, p, q)
    qs = T.by_code(defn)
    if prev is not None:
        for c, r in (await responses(db, prev.id)).items():
            if c in qs and (r.numericValue is not None or r.answer) and qs[c]["kind"] != "file" and not T.is_derived(qs[c]):
                out[c] = {"numericValue": r.numericValue, "answer": r.answer, "source": "LAST_YEAR", "sourceRef": prev_fy, "verified": False}
    for f in (await db.execute(select(EsgSupplierPrefill).where(EsgSupplierPrefill.partition == p.partition, EsgSupplierPrefill.partnerCode == p.code,
                                                                EsgSupplierPrefill.fy == p.fyLabel))).scalars():
        if f.questionCode in qs and not T.is_derived(qs[f.questionCode]):
            out[f.questionCode] = {"numericValue": f.numericValue, "answer": f.answer, "source": f.source, "sourceRef": f.sourceRef,
                                   "verified": f.verified}
    return out


def _editable(q: M.SupplierQuestionnaire) -> None:
    if q.status not in OPEN_STATES:
        raise HTTPException(status.HTTP_409_CONFLICT, {"code": "NOT_EDITABLE", "message": (
            "These answers have been submitted and are being reviewed." if q.status == Q_SUBMITTED else
            "These answers have been accepted and can no longer be changed.")})


async def save(db: AsyncSession, q: M.SupplierQuestionnaire, defn: dict, items: list[dict], now: datetime) -> list[dict]:
    """Save some answers as a draft. Empty values withdraw an answer. Returns problems with what
    could not be saved (wrong type, unit or file); everything else is kept."""
    _editable(q)
    qs = T.by_code(defn)
    mine = {e.id for e in await evidence_of(db, q.id)}
    rs = await responses(db, q.id)
    bad: list[dict] = []
    for it in items:
        code = it.get("questionCode")
        qd = qs.get(code or "")
        if qd is None:
            bad.append({"questionCode": code, "problem": "unknown"})
            continue
        if T.is_derived(qd):
            continue  # worked out below from the answers it depends on, never typed
        ev = it.get("evidenceId") or None
        if ev and ev not in mine:
            bad.append({"questionCode": code, "problem": "evidence"})
            continue
        numeric = entered = unit = text = None
        if qd["kind"] in ("number", "percent"):
            v = it.get("numericValue")
            if v is not None:
                try:
                    entered, unit = float(v), (it.get("unit") or qd.get("unit"))
                    numeric = T.to_canonical(qd, entered, unit)
                except (TypeError, ValueError):
                    bad.append({"questionCode": code, "problem": "unit" if isinstance(v, int | float) else "number"})
                    continue
        elif qd["kind"] in ("yesno", "choice", "text"):
            text = (it.get("answer") or "").strip()[:2000] or None
            if qd["kind"] == "yesno" and text and T.answered_yes(text) is None:
                bad.append({"questionCode": code, "problem": "choose"})
                continue
            if qd["kind"] == "choice" and text and text not in (qd.get("options") or []):
                bad.append({"questionCode": code, "problem": "choose"})
                continue
        r = rs.get(code)
        if numeric is None and text is None and ev is None:
            await _withdraw(db, rs, code, now)
            continue
        if r is None:
            r = M.SupplierResponse(questionnaireId=q.id, questionCode=code)
            db.add(r)
            rs[code] = r
        r.numericValue, r.enteredValue, r.enteredUnit, r.answer, r.evidenceId = numeric, entered, unit, text, ev
        r.prefillSource = it.get("prefillSource") if it.get("prefillSource") in ("LAST_YEAR", "HIGG_FEM", "HIGG_FSLM") else None
        r.isDraft, r.updatedAt, r.answeredAt = True, now, now
    await apply_derived(db, q, defn, rs, now)
    if q.status == Q_SENT:
        q.status = Q_IN_PROGRESS
    q.startedAt = q.startedAt or now
    await db.flush()
    return bad


async def _withdraw(db: AsyncSession, rs: dict[str, M.SupplierResponse], code: str, now: datetime) -> None:
    """Take back an answer. One a reviewer sent back keeps its row, and the comment on it."""
    r = rs.get(code)
    if r is None:
        return
    if r.reviewStatus != R_RETURNED:
        await db.delete(r)
        rs.pop(code, None)
    else:
        r.answer = r.numericValue = r.enteredValue = r.enteredUnit = r.evidenceId = None
        r.isDraft, r.updatedAt = True, now


async def apply_derived(db: AsyncSession, q: M.SupplierQuestionnaire, defn: dict, rs: dict[str, M.SupplierResponse],
                        now: datetime) -> dict[str, float | None]:
    """Store the figures worked out from other answers (totals, intensities, shares), so a
    reviewer and the reports read them like any answer. Returns them by question code."""
    qs = T.by_code(defn)
    if not any(T.is_derived(x) for x in qs.values()):
        return {}
    got = T.derive(defn, {c: r.numericValue for c, r in rs.items()})
    for code, v in got.items():
        r = rs.get(code)
        if v is None:
            if r is not None and r.numericValue is not None:
                await _withdraw(db, rs, code, now)
            continue
        if r is None:
            r = M.SupplierResponse(questionnaireId=q.id, questionCode=code)
            db.add(r)
            rs[code] = r
        if r.numericValue != v:
            unit = qs[code].get("unit")
            r.numericValue, r.enteredValue, r.enteredUnit, r.answer, r.evidenceId = v, v, unit, None, None
            r.isDraft, r.updatedAt, r.answeredAt = True, now, now
    return got


# ── checks ──────────────────────────────────────────────────────────────────
async def _thresholds(db: AsyncSession, partition: str) -> dict[str, float]:
    rows = (await db.execute(select(EsgQualityRule).where(EsgQualityRule.partition == partition, EsgQualityRule.metricCode == "supplier:*",
                                                          EsgQualityRule.enabled.is_(True)))).scalars()
    return {r.ruleCode: r.threshold for r in rows if r.threshold is not None and r.ruleCode in C.RULES}


async def _peers(db: AsyncSession, p: M.ValueChainPartner, codes: list[str]) -> dict[str, list[float]]:
    rows = (await db.execute(select(M.SupplierResponse.questionCode, M.SupplierResponse.numericValue)
                             .join(M.SupplierQuestionnaire, M.SupplierQuestionnaire.id == M.SupplierResponse.questionnaireId)
                             .join(M.ValueChainPartner, M.ValueChainPartner.id == M.SupplierQuestionnaire.partnerId)
                             .where(M.ValueChainPartner.partition == p.partition, M.ValueChainPartner.fyLabel == p.fyLabel,
                                    M.ValueChainPartner.category == p.category, M.ValueChainPartner.code != p.code,
                                    M.SupplierQuestionnaire.status.in_(ANSWERED), M.SupplierResponse.isDraft.is_(False),
                                    M.SupplierResponse.questionCode.in_(codes), M.SupplierResponse.numericValue.is_not(None)))).all()
    out: dict[str, list[float]] = defaultdict(list)
    for c, v in rows:
        out[c].append(v)
    return out


async def _shared(db: AsyncSession, q: M.SupplierQuestionnaire, ev: list[M.EsgEvidence]) -> dict[str, str]:
    shas = {e.sha256 for e in ev}
    if not shas:
        return {}
    rows = (await db.execute(select(M.EsgEvidence.sha256, M.EsgEvidenceLink.recordId, M.EsgEvidenceLink.recordKind)
                             .join(M.EsgEvidenceLink, M.EsgEvidenceLink.evidenceId == M.EsgEvidence.id)
                             .where(M.EsgEvidence.partition == q.partition, M.EsgEvidence.sha256.in_(shas),
                                    M.EsgEvidenceLink.recordId != q.id, M.EsgEvidence.deletedAt.is_(None)))).all()
    other_q = {rid for _, rid, kind in rows if kind == "SUPPLIER_QUESTIONNAIRE"}
    names = {}
    if other_q:
        names = {qid: n for qid, n in (await db.execute(select(M.SupplierQuestionnaire.id, M.ValueChainPartner.name).join(
            M.ValueChainPartner, M.ValueChainPartner.id == M.SupplierQuestionnaire.partnerId).where(M.SupplierQuestionnaire.id.in_(other_q)))).all()}
    out: dict[str, str] = {}
    for sha, rid, kind in rows:
        out.setdefault(sha, f"the questionnaire of {names.get(rid, 'another supplier')}" if kind == "SUPPLIER_QUESTIONNAIRE" else "a site entry")
    return out


async def score(db: AsyncSession, q: M.SupplierQuestionnaire, p: M.ValueChainPartner, defn: dict, now: datetime) -> list[C.Finding]:
    """Run the checks on the answers as they stand and replace the open findings. Also keeps
    the audit-contradiction marks on the answers, which the data-quality engine reads."""
    rs = await responses(db, q.id)
    ev = {e.id: e for e in await evidence_of(db, q.id)}
    prev, _ = await earlier(db, p, q)
    last = {}
    if prev is not None:
        last = {c: C.Answer(c, r.numericValue, r.answer) for c, r in (await responses(db, prev.id)).items()}
    s = p.auditFindingSummary or {}
    ctx = C.Context(defn=defn, last_year=last, peers=await _peers(db, p, [x["code"] for x in T.questions(defn) if x["kind"] in ("number", "percent")]),
                    audit_ncs=[f for f in s.get("findings") or [] if str(f.get("result", "")).upper() == "NC"],
                    audit_ref=s.get("auditRef", ""), audit_date=s.get("auditDate", ""),
                    shared_evidence=await _shared(db, q, list(ev.values())), thresholds=await _thresholds(db, q.partition))
    answers = {c: C.Answer(c, r.numericValue, r.answer, r.enteredUnit, ev[r.evidenceId].sha256 if r.evidenceId in ev else None)
               for c, r in rs.items()}
    found = C.evaluate(answers, ctx)
    qs = T.by_code(defn)
    for c, r in rs.items():
        note = C.contradiction(qs.get(c, {}), r.answer, ctx.audit_ncs, ctx.audit_ref, ctx.audit_date) if c in qs else None
        r.contradictsAudit, r.contradictionNote = bool(note), note
    await db.execute(delete(EsgSupplierAnomaly).where(EsgSupplierAnomaly.questionnaireId == q.id, EsgSupplierAnomaly.status == "OPEN"))
    for f in found:
        db.add(EsgSupplierAnomaly(partition=q.partition, questionnaireId=q.id, questionCode=f.code, ruleCode=f.rule, severity=f.severity,
                                  observed=f.observed, expectedLow=f.low, expectedHigh=f.high, explanation=f.explanation,
                                  suggestionJson=f.suggestion, rulesVersion=C.RULES_VERSION, computedAt=now))
    await db.flush()
    return found


async def findings(db: AsyncSession, qids: list[str], open_only: bool = True) -> dict[str, list[EsgSupplierAnomaly]]:
    if not qids:
        return {}
    A = EsgSupplierAnomaly
    q = select(A).where(A.questionnaireId.in_(qids))
    q = q.where(A.status == "OPEN") if open_only else q.where(A.status.in_(["OPEN", "OVERRIDDEN"]))
    out: dict[str, list[EsgSupplierAnomaly]] = defaultdict(list)
    for a in (await db.execute(q)).scalars():
        out[a.questionnaireId].append(a)
    return out


def finding_out(a: EsgSupplierAnomaly, names: dict | None = None) -> dict:
    return {"id": a.id, "questionCode": a.questionCode, "ruleCode": a.ruleCode, "title": C.RULES.get(a.ruleCode, (a.ruleCode,))[0],
            "severity": a.severity, "explanation": a.explanation, "observed": a.observed, "expectedLow": a.expectedLow,
            "expectedHigh": a.expectedHigh, "suggestion": a.suggestionJson, "status": a.status, "reasonCode": a.reasonCode,
            "justification": a.justification, "resolvedBy": (names or {}).get(a.resolvedById), "computedAt": a.computedAt.isoformat()}


async def refresh_dq(db: AsyncSession, partition: str) -> dict:
    latest = (await db.execute(select(M.EsgReportingPeriod.periodMonth).where(M.EsgReportingPeriod.partition == partition)
                               .order_by(M.EsgReportingPeriod.periodMonth.desc()).limit(1))).scalar_one_or_none()
    if latest is None:
        return {}
    sm = await site_map(db, partition)
    return await run_dq(db, partition, [latest], {k: v["name"] for k, v in sm.items()})


# ── submit, return, accept ──────────────────────────────────────────────────
async def submit(db: AsyncSession, q: M.SupplierQuestionnaire, p: M.ValueChainPartner, defn: dict, *, contact: EsgSupplierContact | None,
                 name: str, designation: str, agreed: bool, ip: str | None, now: datetime, actor_label: str) -> dict:
    _editable(q)
    if not agreed or len(name.strip()) < 2 or len(designation.strip()) < 2:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, {"code": "ATTESTATION", "message":
                            "Give your name and designation and confirm that the answers are correct to the best of your knowledge."})
    rs = await responses(db, q.id)
    await apply_derived(db, q, defn, rs, now)
    mine = {e.id for e in await evidence_of(db, q.id)}
    probs = T.problems(defn, plain(rs), mine)
    if probs:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, {"code": "INCOMPLETE", "problems": probs,
                            "message": f"{len(probs)} answer{'s need' if len(probs) > 1 else ' needs'} attention before you can submit."})
    applies = {x["code"] for x in T.questions(defn) if T.visible(x, plain(rs))}
    for c, r in list(rs.items()):
        if c not in applies:  # an answer to a question that no longer applies is not sent
            await db.delete(r)
            rs.pop(c)
            continue
        r.isDraft, r.reviewStatus = False, R_PENDING
    q.status, q.respondedAt, q.submittedAt, q.submitCount = Q_SUBMITTED, now, now, (q.submitCount or 0) + 1
    q.attestName, q.attestDesignation, q.attestedAt, q.attestIp = name.strip()[:200], designation.strip()[:200], now, ip
    q.contactId = contact.id if contact else q.contactId
    await db.flush()
    found = await score(db, q, p, defn, now)
    await audit(db, q.partition, None, "SUPPLIER_RESPONSE_SUBMIT", "SupplierQuestionnaire", q.id,
                {"partnerId": p.id, "partnerCode": p.code, "answers": len(rs), "round": q.submitCount, "ip": ip,
                 "flags": [f.rule for f in found]},
                actor_label=actor_label, after={"status": q.status, "attestName": q.attestName, "attestDesignation": q.attestDesignation,
                                                "attestedAt": now.isoformat()})
    people = await people_with(db, q.partition, "ESG.VALUE_CHAIN")
    tell(db, q.partition, people, "SUPPLIER_SUBMITTED", f"{p.name} submitted their answers" + (" again" if q.submitCount > 1 else ""),
         f"{count(len(rs), 'answer')}, {count(sum(1 for f in found if f.severity == C.BLOCK), 'blocking flag')}.", f"/review?tab=suppliers&q={q.id}")
    await refresh_dq(db, q.partition)
    return {"status": q.status, "submittedAt": now.isoformat(), "answers": len(rs), "round": q.submitCount}


def _reviewable(q: M.SupplierQuestionnaire) -> None:
    if q.status != Q_SUBMITTED:
        raise HTTPException(status.HTTP_409_CONFLICT, f"Only submitted answers can be reviewed (these are {state_label(q).lower().replace('_', ' ')}).")


async def return_fields(db: AsyncSession, ctx: EsgCtx, q: M.SupplierQuestionnaire, fields: list[dict], message: str | None, now: datetime) -> dict:
    _reviewable(q)
    p = await partner_of(db, q)
    defn = await definition(db, q.partition, q.templateCode, q.templateVersion)
    qs = T.by_code(defn)
    clean = []
    for f in fields:
        c, note = f.get("questionCode"), (f.get("comment") or "").strip()
        if c not in qs:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Unknown question {c}")
        if not note:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Say what needs to change in the answer to: {qs[c]['text']}")
        clean.append((c, note[:2000]))
    if not clean:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Choose at least one answer to send back, with a comment.")
    rs = await responses(db, q.id)
    for c, note in clean:
        r = rs.get(c)
        if r is None:
            r = M.SupplierResponse(questionnaireId=q.id, questionCode=c, isDraft=False)
            db.add(r)
        r.reviewStatus, r.reviewComment, r.reviewedById, r.reviewedAt = R_RETURNED, note, ctx.user.id, now
    q.status, q.reviewNote = Q_RETURNED, (message or "").strip()[:2000] or None
    await audit(db, q.partition, ctx.user, "QUESTIONNAIRE_RETURN", "SupplierQuestionnaire", q.id,
                {"partnerId": p.id, "fields": [{"questionCode": c, "comment": n} for c, n in clean], "message": q.reviewNote},
                before={"status": Q_SUBMITTED}, after={"status": Q_RETURNED})
    await _mail_contacts(db, q, p, "returned", now, extra={"items": "\n".join(f"- {qs[c]['text']}\n  {n}" for c, n in clean),
                                                           "message": q.reviewNote or ""}, link_purpose="RETURNED")
    return {"status": q.status, "returned": [c for c, _ in clean]}


async def accept(db: AsyncSession, ctx: EsgCtx, q: M.SupplierQuestionnaire, comment: str | None, reason: str | None,
                 justification: str | None, now: datetime) -> dict:
    _reviewable(q)
    p = await partner_of(db, q)
    defn = await definition(db, q.partition, q.templateCode, q.templateVersion)
    found = await score(db, q, p, defn, now)
    blocks = [f for f in found if f.severity == C.BLOCK]
    just = (justification or "").strip()
    if blocks and (reason not in REASON_CODES or len(just) < MIN_JUSTIFICATION):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, {
            "code": "JUSTIFICATION_REQUIRED", "flags": [f.as_dict() for f in blocks],
            "message": f"These answers have {len(blocks)} blocking flag{'s' if len(blocks) > 1 else ''}. "
                       + ("Choose a reason: " + ", ".join(REASON_CODES.values()) + "." if reason not in REASON_CODES else
                          f"Explain why the answers are right in at least {MIN_JUSTIFICATION} characters.")})
    rs = await responses(db, q.id)
    for r in rs.values():
        r.reviewStatus, r.reviewedById, r.reviewedAt = R_ACCEPTED, ctx.user.id, now
    for a in (await findings(db, [q.id])).get(q.id, []):
        a.status, a.resolvedById, a.resolvedAt = "OVERRIDDEN", ctx.user.id, now
        if blocks:
            a.reasonCode, a.justification = reason, just
    q.status, q.reviewedById, q.reviewedAt, q.reviewNote = Q_ACCEPTED, ctx.user.id, now, (comment or "").strip()[:2000] or None
    effect = await _apply_supplier_total(db, ctx, q, p, rs)
    await audit(db, q.partition, ctx.user, "QUESTIONNAIRE_ACCEPT", "SupplierQuestionnaire", q.id,
                {"partnerId": p.id, "comment": q.reviewNote, "overridden": [f.rule for f in found], **({"scope3": effect} if effect else {})},
                before={"status": Q_SUBMITTED}, after={"status": Q_ACCEPTED},
                reason=f"{REASON_CODES[reason]}: {just}" if blocks else None)
    await _mail_contacts(db, q, p, "accepted", now)
    await refresh_dq(db, q.partition)
    return {"status": q.status, "overridden": [f.rule for f in found], "scope3": effect}


async def _apply_supplier_total(db: AsyncSession, ctx: EsgCtx, q: M.SupplierQuestionnaire, p: M.ValueChainPartner,
                                rs: dict[str, M.SupplierResponse]) -> dict | None:
    """An accepted Scope 1+2 total becomes the partner's supplier-specific Scope 3 figure: the part
    that relates to us when the supplier gave their share of output, otherwise the whole of it."""
    s12 = rs.get("S1S2_TCO2E")
    if s12 is None or s12.numericValue is None:
        return None
    share = rs.get("SHARE_OUTPUT_PCT")
    value = s12.numericValue * (share.numericValue / 100 if share and share.numericValue is not None else 1.0)
    verified = T.answered_yes(rs["S1S2_VERIFIED"].answer if rs.get("S1S2_VERIFIED") else None) is True
    return await set_supplier_figure(db, ctx, p, round(value, 3), source="supplier_portal", verified=verified, ref=f"questionnaire:{q.id}",
                                     cause_id=q.id, detail={"questionnaireId": q.id, "allocatedBy": "share of output"
                                                            if share and share.numericValue is not None else "whole total"})


SOURCE_LABEL = {"supplier_portal": "the supplier's questionnaire", "higg_import": "a Higg FEM import"}


async def set_supplier_figure(db: AsyncSession, ctx: EsgCtx, p: M.ValueChainPartner, value: float, *, source: str, verified: bool,
                              ref: str, cause_id: str, detail: dict) -> dict:
    """Make ``value`` the partner's supplier-specific Scope 3 figure for its year, unless a verified figure
    is already in use and this one is not: verified data ranks above self-assessed (WS4). The figures
    before and after are compared the way a factor change is: a year already closed gets a SCOPE3_DATA
    flag on each figure that moves, and waits for a restatement run."""
    before = {"scope3EmissionsTco2e": p.scope3EmissionsTco2e, "scope3Source": p.scope3Source, "scope3Verified": bool(p.scope3Verified),
              "scope3SourceRef": p.scope3SourceRef}
    if p.scope3EmissionsTco2e is not None and p.scope3Verified and not verified and p.scope3SourceRef != ref:
        return {"before": p.scope3EmissionsTco2e, "after": p.scope3EmissionsTco2e, "changed": False, "kept": True,
                "message": f"A verified figure from {SOURCE_LABEL.get(p.scope3Source or '', 'another source')} is already in use; "
                           "a self-assessed figure does not replace it."}
    if (p.scope3EmissionsTco2e, p.scope3Source, bool(p.scope3Verified)) == (value, source, verified):
        p.scope3SourceRef = ref
        return {"before": value, "after": value, "changed": False}
    from ..calc import run_calculation
    from ..routers.scope3 import flag_around  # a service loads a router module only when it needs it
    _, prior, _, _ = await run_calculation(db, p.partition, [p.fyLabel], ctx.user.id, persist=False)
    p.scope3EmissionsTco2e, p.scope3Source, p.scope3Verified, p.scope3SourceRef = value, source, verified, ref
    await db.flush()
    diff, flagged = await flag_around(db, ctx, [p.fyLabel], prior, "SCOPE3_DATA", cause_id)
    after = {"scope3EmissionsTco2e": value, "scope3Source": source, "scope3Verified": verified, "scope3SourceRef": ref}
    await audit(db, p.partition, ctx.user, "SUPPLIER_SCOPE3_SET", "ValueChainPartner", p.id,
                {**detail, "fy": p.fyLabel, "source": source, "verified": verified, "resultsChanged": len(diff), "flagged": flagged},
                before=before, after=after)
    return {"before": before["scope3EmissionsTco2e"], "after": value, "changed": True, "verified": verified, "resultsChanged": len(diff),
            "restatementNeeded": flagged > 0}


def state_label(q: M.SupplierQuestionnaire) -> str:
    """The five states of the campaign board, plus EXPIRED for an old link nobody used."""
    if q.status in (Q_SENT, Q_IN_PROGRESS) and q.expiresAt and (q.expiresAt if q.expiresAt.tzinfo else q.expiresAt.replace(tzinfo=UTC)) <= now_utc() \
            and not q.campaignId:
        return "EXPIRED"
    if q.status == Q_SENT:
        return "NOT_OPENED" if not q.openedAt and not q.accessCount else "IN_PROGRESS"
    return {Q_IN_PROGRESS: "IN_PROGRESS", Q_SUBMITTED: "SUBMITTED", Q_RETURNED: "RETURNED", Q_ACCEPTED: "ACCEPTED"}.get(q.status, q.status)


# ── email ───────────────────────────────────────────────────────────────────
# Short and plain. Each message says who asked, why, by when, and how to stop reminders.
MAIL = {
    "sign_in": {
        "en": ("Your sign-in link for {company}", "Use this link to sign in to the {company} supplier portal:\n\n{link}\n\nIt works once, for 30 minutes. If you did not ask for it, ignore this email."),
        "hi": ("{company} के लिए आपका साइन-इन लिंक", "{company} सप्लायर पोर्टल में साइन इन करने के लिए यह लिंक खोलें:\n\n{link}\n\nयह लिंक एक बार, 30 मिनट तक काम करता है। अगर आपने यह नहीं माँगा था, तो इस ईमेल को अनदेखा करें।"),
        "kn": ("{company} ಗಾಗಿ ನಿಮ್ಮ ಸೈನ್-ಇನ್ ಲಿಂಕ್", "{company} ಪೂರೈಕೆದಾರರ ಪೋರ್ಟಲ್‌ಗೆ ಸೈನ್ ಇನ್ ಮಾಡಲು ಈ ಲಿಂಕ್ ತೆರೆಯಿರಿ:\n\n{link}\n\nಈ ಲಿಂಕ್ ಒಮ್ಮೆ ಮಾತ್ರ, 30 ನಿಮಿಷಗಳವರೆಗೆ ಕೆಲಸ ಮಾಡುತ್ತದೆ. ನೀವು ಇದನ್ನು ಕೇಳದಿದ್ದರೆ, ಈ ಇಮೇಲ್ ಅನ್ನು ನಿರ್ಲಕ್ಷಿಸಿ."),
        "ta": ("{company} க்கான உங்கள் உள்நுழைவு இணைப்பு", "{company} சப்ளையர் போர்ட்டலில் உள்நுழைய இந்த இணைப்பைத் திறக்கவும்:\n\n{link}\n\nஇந்த இணைப்பு ஒருமுறை மட்டும், 30 நிமிடங்களுக்கு வேலை செய்யும். நீங்கள் இதைக் கேட்கவில்லை என்றால், இந்த மின்னஞ்சலைப் புறக்கணிக்கவும்."),
    },
    "invite": {
        "en": ("{company} asks for your sustainability data for {fy}", "{company} reports on its value chain under SEBI's BRSR Core. Please answer a short questionnaire about {partner} for {fy} by {due}.\n\n{message}Open the questionnaire:\n{link}\n\nThe link works once and signs you in for 14 days. You can save and come back.\n\n{footer}"),
        "hi": ("{company} ने {fy} के लिए आपका सस्टेनेबिलिटी डेटा माँगा है", "{company} SEBI के BRSR Core के तहत अपनी वैल्यू चेन पर रिपोर्ट करती है। कृपया {fy} के लिए {partner} के बारे में एक छोटी प्रश्नावली {due} तक भरें।\n\n{message}प्रश्नावली खोलें:\n{link}\n\nयह लिंक एक बार काम करता है और आपको 14 दिनों के लिए साइन इन रखता है। आप सेव करके बाद में लौट सकते हैं।\n\n{footer}"),
        "kn": ("{fy} ಗಾಗಿ ನಿಮ್ಮ ಸುಸ್ಥಿರತೆ ಡೇಟಾವನ್ನು {company} ಕೇಳುತ್ತಿದೆ", "{company} SEBI ಯ BRSR Core ಅಡಿಯಲ್ಲಿ ತನ್ನ ಮೌಲ್ಯ ಸರಪಳಿಯ ಬಗ್ಗೆ ವರದಿ ಮಾಡುತ್ತದೆ. ದಯವಿಟ್ಟು {fy} ಗಾಗಿ {partner} ಕುರಿತ ಸಣ್ಣ ಪ್ರಶ್ನಾವಳಿಗೆ {due} ರೊಳಗೆ ಉತ್ತರಿಸಿ.\n\n{message}ಪ್ರಶ್ನಾವಳಿ ತೆರೆಯಿರಿ:\n{link}\n\nಈ ಲಿಂಕ್ ಒಮ್ಮೆ ಕೆಲಸ ಮಾಡುತ್ತದೆ ಮತ್ತು 14 ದಿನಗಳವರೆಗೆ ನಿಮ್ಮನ್ನು ಸೈನ್ ಇನ್ ಆಗಿರಿಸುತ್ತದೆ. ನೀವು ಉಳಿಸಿ ನಂತರ ಹಿಂತಿರುಗಬಹುದು.\n\n{footer}"),
        "ta": ("{fy} க்கான உங்கள் நிலைத்தன்மை தரவை {company} கேட்கிறது", "{company} SEBI யின் BRSR Core கீழ் தனது மதிப்புச் சங்கிலி பற்றி அறிக்கை அளிக்கிறது. {fy} க்கான {partner} பற்றிய ஒரு சிறிய கேள்வித்தாளுக்கு {due} க்குள் பதிலளிக்கவும்.\n\n{message}கேள்வித்தாளைத் திறக்கவும்:\n{link}\n\nஇந்த இணைப்பு ஒருமுறை வேலை செய்யும், 14 நாட்கள் உங்களை உள்நுழைந்த நிலையில் வைத்திருக்கும். சேமித்து பிறகு திரும்பலாம்.\n\n{footer}"),
    },
    "reminder": {
        "en": ("Reminder: {company} questionnaire due {due}", "The {company} sustainability questionnaire for {partner} ({fy}) is due on {due}, in {days} days.\n\n{link}\n\n{footer}"),
        "hi": ("याद दिलाना: {company} प्रश्नावली की अंतिम तिथि {due}", "{partner} ({fy}) के लिए {company} की सस्टेनेबिलिटी प्रश्नावली {due} तक, यानी {days} दिनों में, भरनी है।\n\n{link}\n\n{footer}"),
        "kn": ("ಜ್ಞಾಪನೆ: {company} ಪ್ರಶ್ನಾವಳಿಯ ಕೊನೆಯ ದಿನಾಂಕ {due}", "{partner} ({fy}) ಗಾಗಿ {company} ಸುಸ್ಥಿರತೆ ಪ್ರಶ್ನಾವಳಿಯ ಕೊನೆಯ ದಿನಾಂಕ {due}, ಇನ್ನು {days} ದಿನಗಳು.\n\n{link}\n\n{footer}"),
        "ta": ("நினைவூட்டல்: {company} கேள்வித்தாள் கடைசி தேதி {due}", "{partner} ({fy}) க்கான {company} நிலைத்தன்மை கேள்வித்தாளின் கடைசி தேதி {due}, இன்னும் {days} நாட்கள்.\n\n{link}\n\n{footer}"),
    },
    "overdue": {
        "en": ("Overdue: {company} questionnaire for {fy}", "The {company} sustainability questionnaire for {partner} ({fy}) was due on {due} and is now {days} days overdue. Please complete it as soon as you can.\n\n{link}\n\n{footer}"),
        "hi": ("समय सीमा बीत गई: {fy} के लिए {company} प्रश्नावली", "{partner} ({fy}) के लिए {company} की सस्टेनेबिलिटी प्रश्नावली की अंतिम तिथि {due} थी और अब {days} दिन बीत चुके हैं। कृपया जल्द से जल्द भरें।\n\n{link}\n\n{footer}"),
        "kn": ("ಅವಧಿ ಮೀರಿದೆ: {fy} ಗಾಗಿ {company} ಪ್ರಶ್ನಾವಳಿ", "{partner} ({fy}) ಗಾಗಿ {company} ಸುಸ್ಥಿರತೆ ಪ್ರಶ್ನಾವಳಿಯ ಕೊನೆಯ ದಿನಾಂಕ {due} ಆಗಿತ್ತು, ಈಗ {days} ದಿನಗಳು ಮೀರಿವೆ. ದಯವಿಟ್ಟು ಆದಷ್ಟು ಬೇಗ ಪೂರ್ಣಗೊಳಿಸಿ.\n\n{link}\n\n{footer}"),
        "ta": ("காலக்கெடு கடந்தது: {fy} க்கான {company} கேள்வித்தாள்", "{partner} ({fy}) க்கான {company} நிலைத்தன்மை கேள்வித்தாளின் கடைசி தேதி {due}, இப்போது {days} நாட்கள் கடந்துவிட்டன. விரைவில் நிறைவு செய்யவும்.\n\n{link}\n\n{footer}"),
    },
    "returned": {
        "en": ("{company} has questions about your answers", "{company} reviewed your answers for {partner} ({fy}) and sent some back:\n\n{items}\n\n{message}\nOpen the questionnaire to change them and submit again:\n{link}\n\n{footer}"),
        "hi": ("{company} के आपके उत्तरों पर कुछ प्रश्न हैं", "{company} ने {partner} ({fy}) के लिए आपके उत्तरों की समीक्षा की और कुछ वापस भेजे हैं:\n\n{items}\n\n{message}\nउन्हें बदलने और फिर से जमा करने के लिए प्रश्नावली खोलें:\n{link}\n\n{footer}"),
        "kn": ("ನಿಮ್ಮ ಉತ್ತರಗಳ ಬಗ್ಗೆ {company} ಗೆ ಪ್ರಶ್ನೆಗಳಿವೆ", "{company} {partner} ({fy}) ಗಾಗಿ ನಿಮ್ಮ ಉತ್ತರಗಳನ್ನು ಪರಿಶೀಲಿಸಿ ಕೆಲವನ್ನು ಹಿಂದಿರುಗಿಸಿದೆ:\n\n{items}\n\n{message}\nಅವುಗಳನ್ನು ಬದಲಾಯಿಸಿ ಮತ್ತೆ ಸಲ್ಲಿಸಲು ಪ್ರಶ್ನಾವಳಿ ತೆರೆಯಿರಿ:\n{link}\n\n{footer}"),
        "ta": ("உங்கள் பதில்கள் குறித்து {company} க்கு கேள்விகள் உள்ளன", "{company} {partner} ({fy}) க்கான உங்கள் பதில்களை மதிப்பாய்வு செய்து சிலவற்றைத் திருப்பி அனுப்பியுள்ளது:\n\n{items}\n\n{message}\nஅவற்றை மாற்றி மீண்டும் சமர்ப்பிக்க கேள்வித்தாளைத் திறக்கவும்:\n{link}\n\n{footer}"),
    },
    "accepted": {
        "en": ("{company} has accepted your answers", "Thank you. {company} has reviewed and accepted your answers for {partner} ({fy}).\n\n{footer}"),
        "hi": ("{company} ने आपके उत्तर स्वीकार कर लिए हैं", "धन्यवाद। {company} ने {partner} ({fy}) के लिए आपके उत्तरों की समीक्षा करके उन्हें स्वीकार कर लिया है।\n\n{footer}"),
        "kn": ("{company} ನಿಮ್ಮ ಉತ್ತರಗಳನ್ನು ಸ್ವೀಕರಿಸಿದೆ", "ಧನ್ಯವಾದಗಳು. {company} {partner} ({fy}) ಗಾಗಿ ನಿಮ್ಮ ಉತ್ತರಗಳನ್ನು ಪರಿಶೀಲಿಸಿ ಸ್ವೀಕರಿಸಿದೆ.\n\n{footer}"),
        "ta": ("{company} உங்கள் பதில்களை ஏற்றுக்கொண்டது", "நன்றி. {company} {partner} ({fy}) க்கான உங்கள் பதில்களை மதிப்பாய்வு செய்து ஏற்றுக்கொண்டது.\n\n{footer}"),
    },
}
FOOTER = {
    "en": "You receive this because {company} asked {partner} for data it must report. To stop reminders (not the request itself): {optout}",
    "hi": "आपको यह ईमेल इसलिए मिला क्योंकि {company} ने {partner} से वह डेटा माँगा है जिसकी उसे रिपोर्ट करनी है। रिमाइंडर बंद करने के लिए (अनुरोध नहीं): {optout}",
    "kn": "{company} ವರದಿ ಮಾಡಬೇಕಾದ ಡೇಟಾವನ್ನು {partner} ನಿಂದ ಕೇಳಿರುವುದರಿಂದ ನಿಮಗೆ ಈ ಇಮೇಲ್ ಬಂದಿದೆ. ಜ್ಞಾಪನೆಗಳನ್ನು ನಿಲ್ಲಿಸಲು (ವಿನಂತಿಯನ್ನಲ್ಲ): {optout}",
    "ta": "{company} அறிக்கை அளிக்க வேண்டிய தரவை {partner} இடம் கேட்டதால் இந்த மின்னஞ்சல் உங்களுக்கு வந்துள்ளது. நினைவூட்டல்களை நிறுத்த (கோரிக்கையை அல்ல): {optout}",
}


class _Blank(dict):
    def __missing__(self, k):
        return ""


def render(template: str, locale: str, **v) -> tuple[str, str]:
    loc = locale if locale in MAIL[template] else "en"
    subject, body = MAIL[template][loc]
    vals = _Blank(v)
    vals["footer"] = FOOTER[loc].format_map(vals) if "optout" in v else ""
    return subject.format_map(vals), body.format_map(vals).strip() + "\n"


async def contacts_for(db: AsyncSession, partition: str, partner_code: str) -> list[EsgSupplierContact]:
    return list((await db.execute(select(EsgSupplierContact).where(EsgSupplierContact.partition == partition,
                                                                  EsgSupplierContact.partnerCode == partner_code,
                                                                  EsgSupplierContact.isActive.is_(True)).order_by(EsgSupplierContact.email))).scalars())


async def company_name(db: AsyncSession, partition: str) -> str:
    s = await tenant_setting(db, partition)
    return (s.shortName or s.companyName) if s else "Our company"


async def _mail_contacts(db: AsyncSession, q: M.SupplierQuestionnaire, p: M.ValueChainPartner, template: str, now: datetime, *,
                         extra: dict | None = None, link_purpose: str | None = None, dedupe: str | None = None,
                         only_reminders: bool = False) -> int:
    company, sent = await company_name(db, q.partition), 0
    for c in await contacts_for(db, q.partition, p.code):
        if only_reminders and c.remindersOff:
            continue
        link = await auth.new_link(db, c, link_purpose, now, q.id) if link_purpose else ""
        subject, body = render(template, c.locale, company=company, partner=p.name, fy=p.fyLabel, due=day(q.dueDate) if q.dueDate else "",
                               link=link, optout=auth.optout_url(c.id), **(extra or {}))
        sent += int(await email(db, q.partition, c.email, f"supplier.{template}", subject, body, locale=c.locale,
                                ref=("SupplierQuestionnaire", q.id), dedupe=f"{dedupe}:{c.id}" if dedupe else None, when=now,
                                headers={"List-Unsubscribe": f"<{auth.optout_url(c.id)}>", "Auto-Submitted": "auto-generated"},
                                sensitive=bool(link)))
    return sent


async def send_sign_in(db: AsyncSession, c: EsgSupplierContact, now: datetime) -> None:
    link = await auth.new_link(db, c, "SIGN_IN", now)
    subject, body = render("sign_in", c.locale, company=await company_name(db, c.partition), link=link)
    await email(db, c.partition, c.email, "supplier.sign_in", subject, body, locale=c.locale, ref=("EsgSupplierContact", c.id), when=now,
                headers={"Auto-Submitted": "auto-generated"}, sensitive=True)


async def invite(db: AsyncSession, q: M.SupplierQuestionnaire, p: M.ValueChainPartner, campaign: EsgSupplierCampaign, now: datetime) -> int:
    msg = (campaign.message.strip() + "\n\n") if campaign.message else ""
    return await _mail_contacts(db, q, p, "invite", now, extra={"message": msg}, link_purpose="INVITE", dedupe=f"sq:{q.id}:invite")


# ── campaigns ───────────────────────────────────────────────────────────────
def matches(p: M.ValueChainPartner, f: dict) -> bool:
    if f.get("partnerCodes"):
        return p.code in f["partnerCodes"]
    flag = f.get("flag") or "FLAGGED"
    if flag == "FLAGGED" and not (p.isTwoPct or p.isTopTen):
        return False
    if flag == "TWO_PCT" and not p.isTwoPct:
        return False
    if flag == "TOP_TEN" and not p.isTopTen:
        return False
    if flag == "MSME" and not p.isMsme:
        return False
    if f.get("category") and p.category != f["category"]:
        return False
    if f.get("side") and p.side != f["side"]:
        return False
    return True


async def targets(db: AsyncSession, partition: str, fy: str, f: dict) -> list[M.ValueChainPartner]:
    rows = (await db.execute(select(M.ValueChainPartner).where(M.ValueChainPartner.partition == partition, M.ValueChainPartner.fyLabel == fy))).scalars()
    return sorted([p for p in rows if matches(p, f)], key=lambda p: (-(p.sharePct or 0), p.code))


async def launch(db: AsyncSession, ctx: EsgCtx, cam: EsgSupplierCampaign, now: datetime) -> dict:
    """One questionnaire per partner that has a contact. A partner that already has this
    year's questionnaire keeps it: it joins the campaign instead of getting a second one.
    A partner whose answers for the year are already accepted is not asked again."""
    partners = await targets(db, ctx.partition, cam.fy, cam.filterJson or {})
    existing = defaultdict(list)
    for q in (await db.execute(select(M.SupplierQuestionnaire).where(M.SupplierQuestionnaire.partnerId.in_([p.id for p in partners] or ["-"])))).scalars():
        existing[q.partnerId].append(q)
    out = {"sent": 0, "joined": 0, "noContact": [], "inOtherCampaign": [], "alreadyAccepted": [], "emails": 0}
    for p in partners:
        if any(q.status == Q_ACCEPTED for q in existing[p.id]):
            out["alreadyAccepted"].append(p.code)
            continue
        cs = await contacts_for(db, ctx.partition, p.code)
        live = [q for q in existing[p.id] if q.status != Q_ACCEPTED and state_label(q) != "EXPIRED"]
        if any(q.campaignId and q.campaignId != cam.id for q in live):
            out["inOtherCampaign"].append(p.code)
            continue
        if not cs:
            out["noContact"].append(p.code)
            continue
        if live:
            q = live[0]
            q.campaignId, q.dueDate = cam.id, cam.dueDate
            out["joined"] += 1
        else:
            # The portal signs people in; the old per-questionnaire link is never handed out.
            q = M.SupplierQuestionnaire(partition=ctx.partition, partnerId=p.id, templateCode=cam.templateCode, templateVersion=cam.templateVersion,
                                        tokenHash=hashlib.sha256(secrets.token_bytes(32)).hexdigest(), tokenPrefix="portal",
                                        status=Q_SENT, sentById=ctx.user.id, dueDate=cam.dueDate, campaignId=cam.id,
                                        expiresAt=datetime.combine(cam.dueDate, datetime.min.time(), UTC) + timedelta(days=120), accessCount=0)
            db.add(q)
            await db.flush()
            out["sent"] += 1
        out["emails"] += await invite(db, q, p, cam, now)
    cam.status, cam.launchedAt = C_ACTIVE, now
    await audit(db, ctx.partition, ctx.user, "CAMPAIGN_LAUNCH", "EsgSupplierCampaign", cam.id, out, after={"status": C_ACTIVE})
    return out


async def board(db: AsyncSession, partition: str, cam: EsgSupplierCampaign) -> list[dict]:
    rows = (await db.execute(select(M.SupplierQuestionnaire, M.ValueChainPartner).join(
        M.ValueChainPartner, M.ValueChainPartner.id == M.SupplierQuestionnaire.partnerId).where(
        M.SupplierQuestionnaire.partition == partition, M.SupplierQuestionnaire.campaignId == cam.id))).all()
    rs_by_q: dict[str, list[M.SupplierResponse]] = defaultdict(list)
    for r in (await db.execute(select(M.SupplierResponse).where(M.SupplierResponse.questionnaireId.in_([q.id for q, _ in rows] or ["-"])))).scalars():
        rs_by_q[r.questionnaireId].append(r)
    defs: dict[tuple, dict] = {}
    contacts: dict[str, list[EsgSupplierContact]] = defaultdict(list)
    for c in (await db.execute(select(EsgSupplierContact).where(EsgSupplierContact.partition == partition))).scalars():
        contacts[c.partnerCode].append(c)
    found = await findings(db, [q.id for q, _ in rows])
    today = now_utc().astimezone(IST).date()
    out = []
    for q, p in rows:
        key = (q.templateCode, q.templateVersion)
        if key not in defs:
            defs[key] = await definition(db, partition, *key)
        ans = {r.questionCode: {"answer": r.answer, "numericValue": r.numericValue, "evidenceId": r.evidenceId} for r in rs_by_q[q.id]}
        done, asked = T.completeness(defs[key], ans)
        cover = T.attribute_coverage(defs[key], ans)
        reachable = any(c.isActive and not c.remindersOff for c in contacts[p.code])
        nxt = next_reminder(cam, q, today) if reachable else None
        out.append({"questionnaireId": q.id, "partnerId": p.id, "partnerCode": p.code, "partnerName": p.name, "category": p.category,
                    "sharePct": p.sharePct, "state": state_label(q), "dueDate": q.dueDate.isoformat() if q.dueDate else None,
                    "openedAt": q.openedAt.isoformat() if q.openedAt else None, "submittedAt": q.submittedAt.isoformat() if q.submittedAt else None,
                    "answered": done, "asked": asked, "returnedFields": sum(1 for r in rs_by_q[q.id] if r.reviewStatus == R_RETURNED),
                    "flags": len(found.get(q.id, [])), "blocking": sum(1 for a in found.get(q.id, []) if a.severity == C.BLOCK),
                    "lastReminderAt": q.lastReminderAt.isoformat() if q.lastReminderAt else None,
                    "nextReminderOn": nxt.isoformat() if nxt else None,
                    "escalatedAt": q.escalatedAt.isoformat() if q.escalatedAt else None,
                    "templateVersion": q.templateVersion,
                    "attributesAsked": cover["asked"], "attributesAnswered": cover["answered"],
                    "contacts": [{"name": c.name, "email": c.email, "locale": c.locale, "remindersOff": c.remindersOff} for c in contacts[p.code]]})
    order = {"RETURNED": 0, "SUBMITTED": 1, "IN_PROGRESS": 2, "NOT_OPENED": 3, "ACCEPTED": 4, "EXPIRED": 5}
    out.sort(key=lambda x: (order.get(x["state"], 9), -(x["sharePct"] or 0)))
    return out


# ── reminders ───────────────────────────────────────────────────────────────
REMINDER_CRON = "30 9 * * *"  # 09:30 India time


def ist_day(t: datetime | None) -> date | None:
    if t is None:
        return None
    return (t if t.tzinfo else t.replace(tzinfo=UTC)).astimezone(IST).date()


def reminder_due(cam: EsgSupplierCampaign, due: date, today: date, last: date | None = None) -> tuple[str, int] | None:
    """What to send today for one questionnaire not yet submitted, given the day it was last
    contacted (the invitation or the last reminder): ("reminder", days left), ("overdue", days
    late) or None. It catches up: a run that missed days still sends what is owed, once.

    Before the due date: when the latest "days before" threshold passed has had no reminder
    since it passed. After it: when nothing was sent in the last ``overdueEveryDays`` days
    (the first day late always counts, since the last contact was before the due date)."""
    left = (due - today).days
    if left >= 0:
        passed = [t for t in (cam.reminderDaysJson or []) if t >= left]
        if not passed:
            return None
        since = due - timedelta(days=min(passed))  # the day the latest threshold passed
        return ("reminder", left) if last is None or last < since else None
    every = max(cam.overdueEveryDays or 7, 1)
    if last is None or last <= due or (today - last).days >= every:
        return "overdue", -left
    return None


def last_contact(cam: EsgSupplierCampaign, q: M.SupplierQuestionnaire) -> date | None:
    """The day the supplier last heard from us: the last reminder, or the invitation."""
    days = [d for d in (ist_day(q.lastReminderAt), ist_day(cam.launchedAt)) if d]
    return max(days) if days else None


def next_reminder(cam: EsgSupplierCampaign, q: M.SupplierQuestionnaire, today: date) -> date | None:
    """The day the next reminder is planned, if nothing changes; None when none is."""
    if cam.status != C_ACTIVE or q.status not in OPEN_STATES:
        return None
    due, last = q.dueDate or cam.dueDate, last_contact(cam, q)
    if due is None:
        return None
    for i in range(0, 400):
        d = today + timedelta(days=i)
        if reminder_due(cam, due, d, last):
            return d
    return None


async def reminder_plan(db: AsyncSession, cam: EsgSupplierCampaign, now: datetime) -> dict:
    """The campaign's reminder schedule in dates, and when the daily job last ran and runs next.
    Counts from the job are not shown: one run covers every company."""
    from .. import jobs
    from ..jobs import scheduler
    from ..models_platform import EsgJobRun

    last = (await db.execute(select(EsgJobRun).where(EsgJobRun.job == "supplier.reminders", EsgJobRun.status == "DONE")
                             .where((EsgJobRun.partition.is_(None)) | (EsgJobRun.partition == cam.partition))
                             .order_by(EsgJobRun.startedAt.desc()).limit(1))).scalar_one_or_none()
    nxt = jobs.next_due(REMINDER_CRON, now)
    return {"time": "09:30", "timezone": "Asia/Kolkata",
            "before": [{"days": t, "on": (cam.dueDate - timedelta(days=t)).isoformat()} for t in sorted(cam.reminderDaysJson or [], reverse=True)],
            "overdueEveryDays": cam.overdueEveryDays,
            "automatic": scheduler.enabled() or jobs.inngest_on(),
            "lastRun": (last.finishedAt or last.startedAt).isoformat() if last else None,
            "nextRun": nxt.isoformat() if nxt and cam.status == C_ACTIVE else None}


def escalation_due(cam: EsgSupplierCampaign, q: M.SupplierQuestionnaire, due: date, today: date) -> bool:
    """Tell the buyer from the first day late, then every ``overdueEveryDays``."""
    if today <= due:
        return False
    last = ist_day(q.escalatedAt)
    return last is None or last <= due or (today - last).days >= max(cam.overdueEveryDays or 7, 1)


async def remind_one(db: AsyncSession, cam: EsgSupplierCampaign, q: M.SupplierQuestionnaire, p: M.ValueChainPartner,
                     now: datetime, *, was_open: bool | None = None) -> dict:
    """Send whatever one open questionnaire is owed at ``now``. Counts by kind. ``was_open``
    replays an earlier day for a questionnaire submitted since (the sample data does)."""
    out = {"reminder": 0, "overdue": 0, "escalated": 0}
    today, due = now.astimezone(IST).date(), q.dueDate or cam.dueDate
    if due is None or not (q.status in OPEN_STATES if was_open is None else was_open):
        return out
    what = reminder_due(cam, due, today, last_contact(cam, q))
    if what is not None:
        kind, days = what
        n = await _mail_contacts(db, q, p, kind, now, extra={"days": days}, link_purpose="REMINDER",
                                 dedupe=f"sq:{q.id}:{kind}:{today.isoformat()}", only_reminders=True)
        if n:
            q.lastReminderAt = now  # queued, whether or not mail can leave yet
            out[kind] += n
    if escalation_due(cam, q, due, today):
        out["escalated"] += await _escalate(db, cam, q, p, (today - due).days, now)
    return out


@job("supplier.reminders", cron=REMINDER_CRON)
async def reminders(db: AsyncSession, now: datetime, payload: dict) -> dict:
    """Daily at 09:30 India time. Reminds contacts who have not submitted, and from the first day
    late tells the buyer or category manager. Safe to run twice a day: each message is sent once."""
    sent = {"reminder": 0, "overdue": 0, "escalated": 0, "questionnaires": 0}
    cams = (await db.execute(select(EsgSupplierCampaign).where(EsgSupplierCampaign.status == C_ACTIVE)
                             .where(*([EsgSupplierCampaign.partition == payload["partition"]] if payload.get("partition") else [])))).scalars().all()
    for cam in cams:
        with tenant(db, cam.partition):
            rows = (await db.execute(select(M.SupplierQuestionnaire, M.ValueChainPartner).join(
                M.ValueChainPartner, M.ValueChainPartner.id == M.SupplierQuestionnaire.partnerId).where(
                M.SupplierQuestionnaire.campaignId == cam.id, M.SupplierQuestionnaire.status.in_(OPEN_STATES)))).all()
            for q, p in rows:
                got = await remind_one(db, cam, q, p, now)
                for k, v in got.items():
                    sent[k] += v
                sent["questionnaires"] += int(any(got.values()))
            await db.flush()
    return sent


async def _escalate(db: AsyncSession, cam: EsgSupplierCampaign, q: M.SupplierQuestionnaire, p: M.ValueChainPartner, days: int, now: datetime) -> int:
    uid = (cam.managersJson or {}).get(p.category)
    people = list((await db.execute(select(User).where(User.id == uid, User.isActive.is_(True)))).scalars()) if uid else []
    people = people or await people_in_role(db, cam.partition, "ESG_SUSTAINABILITY_LEAD") or await people_with(db, cam.partition, "ESG.VALUE_CHAIN")
    title = f"{p.name} is {days} day{'s' if days != 1 else ''} late with the {cam.fy} questionnaire"
    body = f"Due {day(q.dueDate)}. State: {state_label(q).replace('_', ' ').lower()}. Campaign: {cam.name}."
    n = 0
    for u in people:
        if await email(db, cam.partition, u.email, "supplier.escalation", title, body + "\n", ref=("SupplierQuestionnaire", q.id),
                       dedupe=f"sq:{q.id}:esc:{days}:{u.id}", when=now):
            tell(db, cam.partition, [u], "SUPPLIER_OVERDUE", title, body, f"/value-chain/campaigns/{cam.id}")
            n += 1
    if n:
        q.escalatedAt = now
    return n


# ── scorecard ───────────────────────────────────────────────────────────────
async def scorecard(db: AsyncSession, q: M.SupplierQuestionnaire, p: M.ValueChainPartner, defn: dict) -> dict:
    """What the supplier may see about their own data: completeness, data quality and open findings."""
    rs = await responses(db, q.id)
    ans = plain(rs)
    numeric = [r for r in rs.values() if r.numericValue is not None]
    share_ev = (sum(1 for r in rs.values() if r.evidenceId) / len(rs)) if rs else 0.0
    verified = T.answered_yes((rs.get("S1S2_VERIFIED").answer if rs.get("S1S2_VERIFIED") else None)) is True
    d = C.dqi(defn, ans, accepted=q.status == Q_ACCEPTED, verified=verified, evidence_share=share_ev)
    s = p.auditFindingSummary or {}
    audit_items = [{"area": f.get("area"), "result": f.get("result"), "note": f.get("note")}
                   for f in s.get("findings") or [] if str(f.get("result", "")).upper() == "NC"]
    returned = [{"questionCode": c, "comment": r.reviewComment} for c, r in rs.items() if r.reviewStatus == R_RETURNED]
    return {"completenessPct": d["completenessPct"], "dqi": d["score"], "dqiParts": d["parts"], "numericAnswers": len(numeric),
            "evidenceShare": round(share_ev * 100, 1), "auditRef": s.get("auditRef"), "auditFindings": audit_items,
            "returned": returned, "openFindings": len(audit_items) + len(returned)}


def fmt_answer(q: dict, r: M.SupplierResponse | None) -> str:
    if r is None:
        return "—"
    if q["kind"] in ("number", "percent") and r.numericValue is not None:
        unit = q.get("unit") or ""
        return f"{num(r.numericValue, 2)}%" if unit == "%" else f"{num(r.numericValue, 2)} {unit}".strip()
    return r.answer or "—"


async def reviewer_names(db: AsyncSession, ids: set[str | None]) -> dict[str, str]:
    return await user_names(db, ids)
