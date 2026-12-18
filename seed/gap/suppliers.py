"""Supplier portal (WS7).

1. The built-in questionnaire versions, published: version 1 (the one answered before the
   portal), version 2 (apparel: units to choose from, share of output, chemicals and
   wastewater for wet processors, labour practices) and version 3 (all nine BRSR Core
   attributes, with totals, intensities and shares worked out from the figures given).
   New campaigns ask version 3.
2. Hindi, Kannada and Tamil drafts of versions 2 and 3, made through the AI wrapper
   (offline stand-in) and left as MACHINE_DRAFT for a person to check.
3. A contact for each flagged partner: fictional names, the demo addresses already on the
   partner, fictional mobile numbers, and a mix of languages.
4. Last year for those partners: a partner row with no Scope 3 figure (so no calculation
   changes), an accepted version-1 questionnaire, which is what the portal offers as last
   year's answers and what the checks compare with, and the closed campaign that asked for
   them a year before this one.
5. This year's request as a running campaign on version 3, launched 45 days before the
   seed's today and due 15 days after it, over the questionnaires already sent. Their
   answers are completed to version 3: the generator's figures are kept (Scope 1 and
   Scope 2 add up to its Scope 1 + 2 total), and the other attributes are added. Eight are
   answered: four accepted, four waiting in the review queue with their checks run (two of
   them contradict a site audit). Of the other two, one is in progress and one not opened.
   Accepting here does not touch the partners' Scope 3 figures, because that year's results
   are issued: accepting in the portal applies the figure and asks for a restatement.
6. Reminders: the daily reminder job replayed for each day from the launch to today, so
   the board shows the reminders that went out (held in the outbox until mail is set up),
   when each supplier last heard from us and when the next reminder is due.

Dates follow the seed's clock (seed/clock.py). Safe to run again: everything is matched by
its natural key, answers are only added where missing, states that a person has since
changed are left alone, and replayed reminders are sent once.
"""

from __future__ import annotations

import hashlib
import random
from datetime import date, datetime, time, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.esg import models as M
from app.esg.formatting import IST
from app.esg.models_platform import EsgJobRun
from app.esg.models_supplier import (C_ACTIVE, C_CLOSED, Q_ACCEPTED, Q_IN_PROGRESS, Q_RETURNED, Q_SENT, Q_SUBMITTED, R_ACCEPTED,
                                     R_PENDING, EsgSupplierAnomaly, EsgSupplierCampaign, EsgSupplierContact)
from app.esg.suppliers import checks as C
from app.esg.suppliers import service as S
from app.esg.suppliers import templates as T
from app.esg.suppliers import translate as TR
from app.models._base import gen_id
from app.models.user import User
from seed import clock
from seed.tenants import Tenant

ACCEPT = (3, 5, 6, 7)  # of the eight answered, by rank among flagged partners
NAMES = ["Kavya Hegde", "Arjun Menon", "Lakshmi Sundaram", "Rohit Sharma", "Meera Pillai", "Prakash Gowda", "Anita Desai",
         "Senthil Kumar", "Neha Verma", "Ravi Shetty"]
ROLES = ["Sustainability Manager", "EHS Head", "Compliance Officer", "Plant Manager"]
LOCALES = ["kn", "en", "ta", "hi", "en", "kn", "en", "ta", "hi", "kn"]
UTC = timezone.utc

LAUNCHED_DAYS_AGO, DUE_IN_DAYS = 45, 15
REMINDER_DAYS = [30, 21, 14, 7, 2]  # before the due date; then every 7 days when late
SUBMITTED_AFTER = [12, 18, 24, 29, 33, 37, 40, 43]  # days after the launch, for the answered ones in rank order
OPENED_DAYS_AGO = 20  # the one in progress
DRAFTED = ("REVENUE_CR", "SHARE_OUTPUT_PCT", "SCOPE1_TCO2E", "SCOPE2_TCO2E", "WATER_KL", "WATER_DISCHARGE_KL", "ENERGY_GJ",
           "RENEWABLE_ENERGY_GJ", "LTIFR")


async def _user(db: AsyncSession, t: Tenant, local: str) -> User | None:
    return (await db.execute(select(User).where(User.email == t.email(local)))).scalar_one_or_none()


def _fy_before(label: str) -> str:
    return clock.fy_of_start_year(int(label.split()[1][:4]) - 1)


async def _year(db: AsyncSession, t: Tenant) -> str | None:
    """The reporting year the partners are listed for: the last year that has ended, else the latest there is."""
    labels = {x for (x,) in (await db.execute(select(M.ValueChainPartner.fyLabel).where(
        M.ValueChainPartner.partition == t.partition).distinct())).all() if x}
    want = clock.last_complete_fy()
    return want if want in labels else (max(labels) if labels else None)


def _ist_day(t: datetime) -> date:
    return (t if t.tzinfo else t.replace(tzinfo=UTC)).astimezone(IST).date()


def _answers(p: M.ValueChainPartner, have: dict[str, M.SupplierResponse], rng: random.Random) -> dict[str, float | str]:
    """A full set of version-3 answers that agrees with the figures the partner already gave."""
    def got(code: str):
        r = have.get(code)
        return r.numericValue if r is not None else None

    s12 = got("S1S2_TCO2E") or round(p.spendInr * 0.0062 / 1000, 1)
    share = float(rng.randint(25, 70))
    revenue = round(p.spendInr / (share / 100) / 1e7, 1)  # ₹ crore
    s1 = round(s12 * rng.uniform(0.25, 0.45), 1)
    water = got("WATER_KL") or float(rng.randint(40000, 180000))
    energy = round(s12 / rng.uniform(0.12, 0.18), 0)
    ren = got("RENEWABLE_PCT") or float(rng.randint(5, 40))
    women = got("WOMEN_PCT") or float(rng.randint(30, 80))
    waste = round(revenue * rng.uniform(0.08, 0.3), 1)
    recovered = round(waste * rng.uniform(0.4, 0.8), 1)
    breaches = 1.0 if rng.random() < 0.2 else 0.0
    out: dict[str, float | str] = {
        "REVENUE_CR": revenue, "SHARE_OUTPUT_PCT": share, "SCOPE1_TCO2E": s1, "SCOPE2_TCO2E": round(s12 - s1, 1),
        "S1S2_VERIFIED": "No",
        "WATER_KL": water, "WATER_DISCHARGE_KL": round(water * rng.uniform(0.55, 0.8), 0),
        "WATER_STRESS": "Yes — the block is in a semi-critical groundwater category." if rng.random() < 0.3 else "No",
        "ENERGY_GJ": energy, "RENEWABLE_ENERGY_GJ": round(energy * ren / 100 * rng.uniform(0.55, 0.75), 0), "RENEWABLE_PCT": ren,
        "WASTE_T": waste, "WASTE_RECOVERED_T": recovered, "WASTE_DISPOSED_T": round(waste - recovered, 1),
        "WELLBEING_SPEND_PCT": round(rng.uniform(0.4, 2.2), 2), "LTIFR": got("LTIFR") or round(rng.uniform(0.2, 1.4), 2),
        "FATALITIES": 0.0, "PERM_DISABILITY": 1.0 if rng.random() < 0.1 else 0.0,
        "FEMALE_WAGES_PCT": round(women * rng.uniform(0.78, 0.95), 1), "POSH_COMPLAINTS": float(rng.choice([0, 0, 0, 1, 2])),
        "WOMEN_PCT": women,
        "MSME_INPUT_PCT": float(rng.randint(18, 62)), "INDIA_INPUT_PCT": float(rng.randint(72, 98)),
        "SMALL_TOWN_WAGES_PCT": float(rng.randint(35, 85)),
        "DATA_BREACHES": breaches, "CUSTOMER_COMPLAINTS": float(rng.randint(0, 12)), "PAYABLE_DAYS": float(rng.randint(30, 75)),
        "PURCHASES_TRADING_PCT": float(rng.randint(2, 18)), "SALES_DEALERS_PCT": float(rng.randint(0, 10)),
        "RPT_PURCHASES_PCT": float(rng.randint(0, 12)), "RPT_SALES_PCT": float(rng.randint(0, 8)),
        "MIN_WAGE_ALL": "Yes", "CHILD_FORCED_POLICY": "Yes",
        "GRIEVANCE": "Yes — a works committee meets every month and there is a helpline.",
        "SOCIAL_AUDIT": rng.choice(["SMETA", "WRAP", "SA8000", "amfori BSCI"]),
    }
    if breaches:
        out["CUSTOMER_DATA_BREACHES"] = 0.0
    # the wastewater answer the generator gave stays visible: these facilities discharge process water
    wet = "WASTEWATER_COMPLIANT" in have or p.category in ("FABRIC_MILL", "YARN")
    out["HAS_ETP"] = "Yes" if wet else "No"
    if wet:
        out["WASTEWATER_COMPLIANT"] = "Yes"
    out["MRSL_CONFORMANCE"] = "Yes"
    return out


async def _complete(db: AsyncSession, q: M.SupplierQuestionnaire, p: M.ValueChainPartner, defn: dict, t: Tenant, *,
                    when: datetime, draft: bool, accepted_by: str | None, only: tuple[str, ...] | None = None) -> int:
    """Add the version-3 answers a questionnaire lacks, and work out its totals and intensities."""
    qs = T.by_code(defn)
    rs = await S.responses(db, q.id)
    rng = random.Random(f"{t.seed}:{p.code}:v3")
    added = 0
    for code, v in _answers(p, rs, rng).items():
        if code in rs or code not in qs or T.is_derived(qs[code]) or (only and code not in only):
            continue
        x = qs[code]
        r = M.SupplierResponse(questionnaireId=q.id, questionCode=code, answeredAt=when, updatedAt=when, isDraft=draft)
        if x["kind"] in ("number", "percent"):
            r.numericValue = r.enteredValue = float(v)
            r.enteredUnit = x.get("unit")
        else:
            r.answer = str(v)
        db.add(r)
        added += 1
    await db.flush()
    rs = await S.responses(db, q.id)
    await S.apply_derived(db, q, defn, rs, when)
    for r in rs.values():
        r.isDraft, r.answeredAt, r.updatedAt = draft, when, when
        if accepted_by:
            r.reviewStatus, r.reviewedById, r.reviewedAt = R_ACCEPTED, accepted_by, q.reviewedAt or when
        elif not draft and r.reviewStatus is None:
            r.reviewStatus = R_PENDING
    await db.flush()
    return added


async def seed(db: AsyncSession, t: Tenant) -> str:
    now = datetime.now(UTC)
    today = clock.as_of()
    admin, proc = await _user(db, t, "esg.admin"), await _user(db, t, "procurement.owner")
    if admin is None or proc is None:
        return "skipped: demo users not found"
    rng = random.Random(t.seed + 707)
    out: dict[str, int | str] = {}

    # 1-2. versions and their translations
    out["versions"] = await S.publish_built_ins(db, t.partition, admin.id)
    drafted = 0
    for defn in (T.V2, T.V3):
        tr = await TR.draft(db, t.partition, T.CODE, defn, ["hi", "kn", "ta"], user_id=admin.id, now=now, provider="mock")
        drafted += sum(v.get("drafted", 0) for v in tr.values())
    out["drafted"] = drafted

    fy = await _year(db, t)
    if fy is None:
        return "skipped: no value-chain partners"
    last_fy = _fy_before(fy)
    partners = (await db.execute(select(M.ValueChainPartner).where(M.ValueChainPartner.partition == t.partition,
                                                                   M.ValueChainPartner.fyLabel == fy))).scalars().all()
    flagged = sorted([p for p in partners if p.isTwoPct or p.isTopTen], key=lambda p: -p.spendInr)
    if not flagged:
        return "skipped: no value-chain partners"
    managers = {"FABRIC_MILL": proc.id, "YARN": proc.id}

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
    contacts = {c.partnerCode: c for c in (await db.execute(select(EsgSupplierContact).where(
        EsgSupplierContact.partition == t.partition, EsgSupplierContact.isActive.is_(True)))).scalars()}

    # current questionnaires, in rank order among flagged partners
    qs = {q.partnerId: q for q in (await db.execute(select(M.SupplierQuestionnaire).where(
        M.SupplierQuestionnaire.partnerId.in_([p.id for p in flagged])).order_by(M.SupplierQuestionnaire.createdAt))).scalars()}

    # the running campaign; dates are kept once made, so a second run changes nothing
    name = f"{fy} value-chain data request"
    cam = (await db.execute(select(EsgSupplierCampaign).where(EsgSupplierCampaign.partition == t.partition,
                                                              EsgSupplierCampaign.name == name))).scalar_one_or_none()
    launch_day, due_day = today - timedelta(days=LAUNCHED_DAYS_AGO), today + timedelta(days=DUE_IN_DAYS)
    if cam is None:
        cam = EsgSupplierCampaign(partition=t.partition, name=name, fy=fy, templateCode=T.CODE, templateVersion=T.LATEST, dueDate=due_day,
                                  filterJson={"flag": "FLAGGED"}, reminderDaysJson=REMINDER_DAYS, overdueEveryDays=7, managersJson=managers,
                                  shareScorecard=True, status=C_ACTIVE, createdById=proc.id, launchedAt=clock.at(launch_day, 10, 0),
                                  message=f"These answers feed our BRSR Core value-chain disclosure for {fy}.")
        db.add(cam)
        await db.flush()
    elif cam.status == C_ACTIVE and cam.templateVersion < T.LATEST:  # made by an earlier version of this seed
        cam.templateVersion, cam.dueDate, cam.launchedAt, cam.reminderDaysJson = T.LATEST, due_day, clock.at(launch_day, 10, 0), REMINDER_DAYS
    launch_day, due_day = _ist_day(cam.launchedAt), cam.dueDate

    # 4. last year, and the closed campaign that asked for it
    ly_launch, ly_due = launch_day - timedelta(days=365), due_day - timedelta(days=365)
    ly_name = f"{last_fy} value-chain data request"
    ly_cam = (await db.execute(select(EsgSupplierCampaign).where(EsgSupplierCampaign.partition == t.partition,
                                                                 EsgSupplierCampaign.name == ly_name))).scalar_one_or_none()
    if ly_cam is None:
        ly_cam = EsgSupplierCampaign(partition=t.partition, name=ly_name, fy=last_fy, templateCode=T.CODE, templateVersion=1, dueDate=ly_due,
                                     filterJson={"flag": "FLAGGED"}, reminderDaysJson=[14, 7, 2], overdueEveryDays=7, managersJson=managers,
                                     shareScorecard=True, status=C_CLOSED, createdById=proc.id, launchedAt=clock.at(ly_launch, 10, 0),
                                     closedAt=clock.at(ly_due + timedelta(days=30), 17, 0),
                                     message=f"These answers feed our BRSR Core value-chain disclosure for {last_fy}.")
        db.add(ly_cam)
        await db.flush()
    made = 0
    for i, p in enumerate(flagged):
        ly = (await db.execute(select(M.ValueChainPartner).where(M.ValueChainPartner.partition == t.partition, M.ValueChainPartner.code == p.code,
                                                                 M.ValueChainPartner.fyLabel == last_fy))).scalar_one_or_none()
        if ly is None:
            ly = M.ValueChainPartner(partition=t.partition, code=p.code, name=p.name, side=p.side, category=p.category, state=p.state,
                                     country=p.country, isMsme=p.isMsme, fyLabel=last_fy, spendInr=round(p.spendInr / 1.05, -3),
                                     salesInr=0, sharePct=p.sharePct, isTwoPct=p.isTwoPct, isTopTen=p.isTopTen, contactEmail=p.contactEmail)
            db.add(ly)
            await db.flush()
        old = (await db.execute(select(M.SupplierQuestionnaire).where(M.SupplierQuestionnaire.partnerId == ly.id))).scalars().first()
        if old is not None:
            old.campaignId = old.campaignId or ly_cam.id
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
        sub = clock.at(ly_launch + timedelta(days=12 + 2 * i), 15, 0)
        rev = sub + timedelta(days=9 + i % 4)
        q = M.SupplierQuestionnaire(partition=t.partition, partnerId=ly.id, templateCode=T.CODE, templateVersion=1, campaignId=ly_cam.id,
                                    tokenHash=hashlib.sha256(f"{t.slug}:ly:{p.code}".encode()).hexdigest(), tokenPrefix="ly-portal",
                                    status=Q_ACCEPTED, sentById=proc.id, dueDate=ly_due, respondedAt=sub, submittedAt=sub,
                                    submitCount=1, openedAt=sub, startedAt=sub, expiresAt=clock.at(ly_due + timedelta(days=120)), accessCount=1,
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

    # 5. this year's questionnaires join the campaign and are completed to its version
    defn = await S.definition(db, t.partition, T.CODE, cam.templateVersion)
    accepted = waiting = converted = 0
    answered_rank = 0
    in_progress_made = False
    for i, p in enumerate(flagged):
        q = qs.get(p.id)
        if q is None:
            continue
        if q.campaignId is None:
            q.campaignId = cam.id
        if q.campaignId != cam.id:
            continue
        answered = q.status in (Q_SUBMITTED, Q_ACCEPTED, Q_RETURNED)
        if q.templateVersion < cam.templateVersion:  # as the generator made it
            q.templateVersion, q.dueDate = cam.templateVersion, cam.dueDate
            q.expiresAt = clock.at(cam.dueDate + timedelta(days=120))
            q.createdAt = cam.launchedAt
            c = contacts.get(p.code)
            if answered:
                sub = clock.at(launch_day + timedelta(days=SUBMITTED_AFTER[answered_rank % len(SUBMITTED_AFTER)]), 15, 0)
                sub = min(sub, clock.at(today - timedelta(days=1), 15, 0))
                q.respondedAt = q.submittedAt = sub
                q.openedAt, q.startedAt = sub - timedelta(days=3), sub - timedelta(days=2)
                q.submitCount, q.accessCount = max(q.submitCount or 0, 1), max(q.accessCount or 0, 3)
                if c is not None and not q.attestedAt:
                    q.attestName, q.attestDesignation, q.attestedAt, q.contactId = c.name, c.designation, sub, c.id
                await _complete(db, q, p, defn, t, when=sub, draft=False, accepted_by=q.reviewedById if q.status == Q_ACCEPTED else None)
            elif not in_progress_made:
                opened = clock.at(today - timedelta(days=OPENED_DAYS_AGO), 16, 0)
                q.status, q.openedAt, q.startedAt, q.accessCount = Q_IN_PROGRESS, opened, opened, 3
                await _complete(db, q, p, defn, t, when=opened + timedelta(minutes=25), draft=True, accepted_by=None, only=DRAFTED)
                in_progress_made = True
            else:
                q.status, q.openedAt, q.accessCount = Q_SENT, None, 0
            converted += 1
        if answered:
            answered_rank += 1
        if q.status == Q_IN_PROGRESS:
            in_progress_made = True
        if q.status != Q_SUBMITTED:
            continue
        q.openedAt = q.openedAt or q.respondedAt
        q.submittedAt = q.submittedAt or q.respondedAt
        q.contactId = q.contactId or (contacts[p.code].id if p.code in contacts else None)
        found = await S.score(db, q, p, defn, now)
        if i in ACCEPT and q.reviewedAt is None and not any(f.severity == C.BLOCK for f in found):
            rev = min(q.submittedAt + timedelta(days=2), clock.at(today - timedelta(days=1), 17, 0))
            for r in (await S.responses(db, q.id)).values():
                r.reviewStatus, r.reviewedById, r.reviewedAt = R_ACCEPTED, proc.id, rev
            for a in (await db.execute(select(EsgSupplierAnomaly).where(EsgSupplierAnomaly.questionnaireId == q.id,
                                                                        EsgSupplierAnomaly.status == "OPEN"))).scalars():
                a.status, a.resolvedById, a.resolvedAt = "OVERRIDDEN", proc.id, rev
            q.status, q.reviewedById, q.reviewedAt, q.reviewNote = Q_ACCEPTED, proc.id, rev, "Accepted."
            accepted += 1
        else:
            waiting += 1
    out["completedToV3"], out["accepted"], out["awaitingReview"] = converted, accepted, waiting
    await db.flush()

    # 6. the daily reminder job, replayed from the launch to today
    out["reminders"] = await _replay_reminders(db, t, cam, today)
    return ", ".join(f"{k} {v}" for k, v in out.items())


async def _replay_reminders(db: AsyncSession, t: Tenant, cam: EsgSupplierCampaign, today: date) -> int:
    """Run the reminder rules at 09:30 on every day since the launch, as the scheduled job would
    have, for the questionnaires that were open that day. Each day leaves a job run."""
    if cam.status != C_ACTIVE or cam.launchedAt is None:
        return 0
    rows = (await db.execute(select(M.SupplierQuestionnaire, M.ValueChainPartner).join(
        M.ValueChainPartner, M.ValueChainPartner.id == M.SupplierQuestionnaire.partnerId).where(
        M.SupplierQuestionnaire.campaignId == cam.id))).all()
    start, total, now = _ist_day(cam.launchedAt), 0, datetime.now(UTC)
    for n in range(1, (today - start).days + 1):
        d = start + timedelta(days=n)
        slot = datetime.combine(d, time(9, 30), IST).astimezone(UTC)
        if d == today and slot > now:
            break  # today's run has not happened yet; the schedule will make it
        day = {"reminder": 0, "overdue": 0, "escalated": 0, "questionnaires": 0}
        for q, p in rows:
            sub = q.submittedAt and (q.submittedAt if q.submittedAt.tzinfo else q.submittedAt.replace(tzinfo=UTC))
            was_open = q.status in S.OPEN_STATES or (sub is not None and sub > slot)
            got = await S.remind_one(db, cam, q, p, slot, was_open=was_open)
            for k, v in got.items():
                day[k] += v
            day["questionnaires"] += int(any(got.values()))
        total += day["reminder"] + day["overdue"]
        await db.execute(pg_insert(EsgJobRun).values(
            id=gen_id(), job="supplier.reminders", partition=t.partition, idempotencyKey=f"seed:supplier.reminders:{t.partition}:{d.isoformat()}",
            payloadJson={"partition": t.partition}, status="DONE", attempt=1, resultJson=day, dueAt=slot, startedAt=slot,
            finishedAt=slot + timedelta(seconds=3)).on_conflict_do_nothing(index_elements=["idempotencyKey"]))
    await db.flush()
    return total
