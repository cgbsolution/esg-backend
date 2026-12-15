"""Supplier portal (WS7).

1. Both built-in questionnaire versions, published: version 1 (the one answered
   before the portal) and version 2 (apparel: units to choose from, share of
   output, chemicals and wastewater for wet processors, labour practices).
2. Hindi, Kannada and Tamil drafts of version 2, made through the AI wrapper
   (offline stand-in) and left as MACHINE_DRAFT for a person to check.
3. A contact for each of the ten flagged partners: fictional names, the demo
   addresses already on the partner, fictional mobile numbers, and a mix of
   languages.
4. Last year (FY 2024-25) for those ten partners: a partner row with no Scope 3
   figure (so no calculation changes) and an accepted questionnaire, which is
   what the portal offers as last year's answers and what the checks compare with.
5. The FY 2025-26 request as a running campaign over the questionnaires already
   sent. Four of the eight answered questionnaires are accepted; the other four
   wait in the review queue with their checks run. Accepting here does not touch
   the partners' Scope 3 figures, because FY 2025-26 results are issued: accepting
   in the portal applies the figure and asks for a restatement.

Safe to run again: everything is matched by its natural key and states that a
person has since changed are left alone.
"""

from __future__ import annotations

import hashlib
import random
from datetime import date, datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.esg import models as M
from app.esg.models_supplier import (C_ACTIVE, Q_ACCEPTED, Q_SUBMITTED, R_ACCEPTED, EsgSupplierAnomaly, EsgSupplierCampaign,
                                     EsgSupplierContact)
from app.esg.suppliers import checks as C
from app.esg.suppliers import service as S
from app.esg.suppliers import templates as T
from app.esg.suppliers import translate as TR
from app.models.user import User
from seed.tenants import Tenant

FY, LAST_FY = "FY 2025-26", "FY 2024-25"
CAMPAIGN = "FY 2025-26 value-chain data request"
ACCEPT = (3, 5, 6, 7)  # of the eight answered, by rank among flagged partners
NAMES = ["Kavya Hegde", "Arjun Menon", "Lakshmi Sundaram", "Rohit Sharma", "Meera Pillai", "Prakash Gowda", "Anita Desai",
         "Senthil Kumar", "Neha Verma", "Ravi Shetty"]
ROLES = ["Sustainability Manager", "EHS Head", "Compliance Officer", "Plant Manager"]
LOCALES = ["kn", "en", "ta", "hi", "en", "kn", "en", "ta", "hi", "kn"]
UTC = timezone.utc


def _at(d: date) -> datetime:
    return datetime(d.year, d.month, d.day, 6, 0, tzinfo=UTC)


async def _user(db: AsyncSession, t: Tenant, local: str) -> User | None:
    return (await db.execute(select(User).where(User.email == t.email(local)))).scalar_one_or_none()


async def seed(db: AsyncSession, t: Tenant) -> str:
    now = datetime.now(UTC)
    admin, proc = await _user(db, t, "esg.admin"), await _user(db, t, "procurement.owner")
    if admin is None or proc is None:
        return "skipped: demo users not found"
    rng = random.Random(t.seed + 707)
    out: dict[str, int | str] = {}

    out["versions"] = await S.publish_built_ins(db, t.partition, admin.id)
    tr = await TR.draft(db, t.partition, T.CODE, T.V2, ["hi", "kn", "ta"], user_id=admin.id, now=now, provider="mock")
    out["drafted"] = sum(v.get("drafted", 0) for v in tr.values())

    partners = (await db.execute(select(M.ValueChainPartner).where(M.ValueChainPartner.partition == t.partition,
                                                                   M.ValueChainPartner.fyLabel == FY))).scalars().all()
    flagged = sorted([p for p in partners if p.isTwoPct or p.isTopTen], key=lambda p: -p.spendInr)
    if not flagged:
        return "skipped: no value-chain partners"

    # 3. contacts
    added = 0
    for i, p in enumerate(flagged):
        email = (p.contactEmail or f"esg.contact{i + 1:03d}@supplier.demo").lower()
        have = (await db.execute(select(EsgSupplierContact).where(EsgSupplierContact.partition == t.partition,
                                                                  EsgSupplierContact.partnerCode == p.code,
                                                                  EsgSupplierContact.email == email))).scalar_one_or_none()
        if have is None:
            db.add(EsgSupplierContact(partition=t.partition, partnerCode=p.code, name=NAMES[i % len(NAMES)], email=email,
                                      mobile=f"+9190000{i + 1:05d}", designation=ROLES[i % len(ROLES)], locale=LOCALES[i % len(LOCALES)],
                                      createdById=proc.id))
            added += 1
    out["contacts"] = added
    await db.flush()

    # current questionnaires, in rank order among flagged partners
    qs = {q.partnerId: q for q in (await db.execute(select(M.SupplierQuestionnaire).where(
        M.SupplierQuestionnaire.partnerId.in_([p.id for p in flagged])).order_by(M.SupplierQuestionnaire.createdAt))).scalars()}

    # 4. last year
    made = 0
    for i, p in enumerate(flagged):
        ly = (await db.execute(select(M.ValueChainPartner).where(M.ValueChainPartner.partition == t.partition, M.ValueChainPartner.code == p.code,
                                                                 M.ValueChainPartner.fyLabel == LAST_FY))).scalar_one_or_none()
        if ly is None:
            ly = M.ValueChainPartner(partition=t.partition, code=p.code, name=p.name, side=p.side, category=p.category, state=p.state,
                                     country=p.country, isMsme=p.isMsme, fyLabel=LAST_FY, spendInr=round(p.spendInr / 1.05, -3),
                                     salesInr=0, sharePct=p.sharePct, isTwoPct=p.isTwoPct, isTopTen=p.isTopTen, contactEmail=p.contactEmail)
            db.add(ly)
            await db.flush()
        if (await db.execute(select(M.SupplierQuestionnaire.id).where(M.SupplierQuestionnaire.partnerId == ly.id))).first():
            continue
        cur = await S.responses(db, qs[p.id].id) if p.id in qs else {}
        base_s12 = cur["S1S2_TCO2E"].numericValue if "S1S2_TCO2E" in cur else round(ly.spendInr * 0.0064 / 1000, 1)
        water = cur["WATER_KL"].numericValue if "WATER_KL" in cur else float(rng.randint(40000, 180000))
        if i == 1:
            water = round(water / 14, 0)  # last year's figure is far lower: this year's answer gets an order-of-magnitude flag
        ren = cur["RENEWABLE_PCT"].numericValue if "RENEWABLE_PCT" in cur else float(rng.randint(5, 40))
        ltifr = cur["LTIFR"].numericValue if "LTIFR" in cur else round(rng.uniform(0.3, 1.4), 2)
        women = cur["WOMEN_PCT"].numericValue if "WOMEN_PCT" in cur else float(rng.randint(30, 80))
        ans = {"S1S2_TCO2E": round(base_s12 * rng.uniform(1.02, 1.08), 1), "RENEWABLE_PCT": max(round(ren * rng.uniform(0.8, 0.95), 0), 1.0),
               "WATER_KL": round(water * rng.uniform(0.97, 1.06), 0), "LTIFR": round(ltifr * rng.uniform(1.0, 1.2), 2),
               "WOMEN_PCT": round(min(women * rng.uniform(0.95, 1.0), 100), 0)}
        sub, rev = _at(date(2025, 7, 10 + i)), _at(date(2025, 8, 4 + i))
        q = M.SupplierQuestionnaire(partition=t.partition, partnerId=ly.id, templateCode=T.CODE, templateVersion=1,
                                    tokenHash=hashlib.sha256(f"{t.slug}:ly:{p.code}".encode()).hexdigest(), tokenPrefix="ly-portal",
                                    status=Q_ACCEPTED, sentById=proc.id, dueDate=date(2025, 7, 31), respondedAt=sub, submittedAt=sub,
                                    submitCount=1, openedAt=sub, startedAt=sub, expiresAt=_at(date(2025, 10, 31)), accessCount=1,
                                    reviewedById=proc.id, reviewedAt=rev)
        db.add(q)
        await db.flush()
        for code, v in ans.items():
            unit = T.by_code(T.V1)[code].get("unit")
            db.add(M.SupplierResponse(questionnaireId=q.id, questionCode=code, numericValue=v, enteredValue=v, enteredUnit=unit,
                                      answeredAt=sub, updatedAt=sub, isDraft=False, reviewStatus=R_ACCEPTED, reviewedById=proc.id, reviewedAt=rev))
        for code in ("WASTEWATER_COMPLIANT", "MRSL_CONFORMANCE"):
            db.add(M.SupplierResponse(questionnaireId=q.id, questionCode=code, answer="Yes", answeredAt=sub, updatedAt=sub, isDraft=False,
                                      reviewStatus=R_ACCEPTED, reviewedById=proc.id, reviewedAt=rev))
        made += 1
    out["lastYear"] = made
    await db.flush()

    # 5. the running campaign over this year's questionnaires
    cam = (await db.execute(select(EsgSupplierCampaign).where(EsgSupplierCampaign.partition == t.partition,
                                                              EsgSupplierCampaign.name == CAMPAIGN))).scalar_one_or_none()
    if cam is None:
        cam = EsgSupplierCampaign(partition=t.partition, name=CAMPAIGN, fy=FY, templateCode=T.CODE, templateVersion=1, dueDate=date(2026, 7, 31),
                                  filterJson={"flag": "FLAGGED"}, reminderDaysJson=[14, 7, 2], overdueEveryDays=7,
                                  managersJson={"FABRIC_MILL": proc.id, "YARN": proc.id}, shareScorecard=True, status=C_ACTIVE,
                                  createdById=proc.id, launchedAt=_at(date(2026, 6, 15)),
                                  message="These answers feed our BRSR Core value-chain disclosure for FY 2025-26.")
        db.add(cam)
        await db.flush()
    contacts = {c.partnerCode: c for c in (await db.execute(select(EsgSupplierContact).where(EsgSupplierContact.partition == t.partition))).scalars()}
    accepted = waiting = 0
    defn = await S.definition(db, t.partition, T.CODE, 1)
    for i, p in enumerate(flagged):
        q = qs.get(p.id)
        if q is None:
            continue
        if q.campaignId is None:
            q.campaignId = cam.id
        if q.status != Q_SUBMITTED:
            continue
        q.openedAt = q.openedAt or q.respondedAt
        q.submittedAt = q.submittedAt or q.respondedAt
        q.contactId = q.contactId or (contacts[p.code].id if p.code in contacts else None)
        found = await S.score(db, q, p, defn, now)
        if i in ACCEPT and q.reviewedAt is None and not any(f.severity == C.BLOCK for f in found):
            for r in (await S.responses(db, q.id)).values():
                r.reviewStatus, r.reviewedById, r.reviewedAt = R_ACCEPTED, proc.id, q.respondedAt
            for a in (await db.execute(select(EsgSupplierAnomaly).where(EsgSupplierAnomaly.questionnaireId == q.id,
                                                                        EsgSupplierAnomaly.status == "OPEN"))).scalars():
                a.status, a.resolvedById, a.resolvedAt = "OVERRIDDEN", proc.id, q.respondedAt
            q.status, q.reviewedById, q.reviewedAt, q.reviewNote = Q_ACCEPTED, proc.id, q.respondedAt, "Accepted."
            accepted += 1
        else:
            waiting += 1
    out["accepted"], out["awaitingReview"] = accepted, waiting
    await db.flush()
    return ", ".join(f"{k} {v}" for k, v in out.items())
