"""Social and governance (WS6).

1. The demo SafeOps360 instance and the link to it (``mock://``; the key id is
   also the name of the secret, so the portal and the instance find the same
   one, and in the demo neither is set: both use the one made at start-up).
2. Its data, generated from the safety figures already in the ledger so the two
   agree: every lost-time injury, fatality and recordable injury of every
   site-month becomes an incident (generated titles, dates and people groups),
   the hours worked are split into permanent / other employees and workers, and
   near misses, first-aid cases and people trained are generated. Last month and
   this month are generated from the month in review. SafeOps360 has signed off
   every month up to last month, and half of the sites for this month (the sync
   only reads months that have ended). Nothing here is a real safety record.
3. The closed months' figures loaded once, as approved, the way a go-live loads
   history (audited): the new ones (hours by group, injuries by group,
   high-consequence injuries, safety incidents, people trained) for every closed
   month, and from the start of the reporting year the hours and injuries too,
   which replace the old safety return's copies (same values, now from SafeOps360).
4. A late change in SafeOps360: one medical-treatment case in a closed month of
   the reporting year reclassified as a lost-time injury after the month was signed off.
5. The real sync, over this year and the last: the months that have ended are filed for
   review (approved by rule where SafeOps360 signed the figure off), and the
   reclassification becomes a restatement request of that site-month's figures,
   waiting for any restatement approver.
6. The BRSR social forms: FY 2023-24 to 2025-26 loaded as approved from the HR
   workbook (generated, consistent with the headcount already in the ledger);
   FY 2026-27 in progress through the forms themselves (some approved, some
   waiting for review, one returned, some drafts).
7. A policy register of generic policies covering the nine principles (the
   business team replaces it with the company's own register: names, owners,
   board approval dates, web links). The public policy advocacy policy is
   approved during the reporting year, so the year before it has no P7 policy.
   Two policies were assessed by external agencies (fictional names).
   Then the Section B answers kept beside the register: commitments and
   performance per principle (built from the company's objectives where they
   apply), the director's statement, the highest authority and the
   sustainability committee for the reporting year; commitments, authority and
   committee for the current year; why P7 had no policy the year before.
8. A final calculation of every year, so the BRSR shows the tables.

Safe to run again: everything is matched by its natural key, and nothing a
person has since changed is touched.
"""

from __future__ import annotations

import hashlib
import json
import random
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.esg import models as M
from app.esg.access import audit
from app.esg.calc import RestatementRequired, run_calculation
from app.esg.calc_manifest import inputs_of
from app.esg.catalog import METRIC_BY_CODE
from app.esg.common import site_map
from app.esg.formatting import num
from app.esg.models_platform import EsgRunManifest
from app.esg.models_quality import AN_OPEN, AN_OVERRIDDEN, EsgEntryAnomaly
from app.esg.models_social import (POLICY_ACTIVE, EsgPolicy, EsgPolicyGovernance, EsgPolicyPrinciple, EsgSafeOpsLink, MockSafeOps360Hours,
                                   MockSafeOps360Incident, MockSafeOps360Instance)
from app.esg.progress import ProgressBook, fy_totals
from app.esg.safeops360 import mock as SM
from app.esg.safeops360 import sync as SY
from app.esg.social import catalog as C
from app.esg.social import forms as F
from app.esg.social import policies as PM
from app.models.safety import SafetyReturn
from app.models.user import User
from seed import clock
from seed.tenants import Tenant

UTC = timezone.utc
IST_OFFSET = timedelta(hours=5, minutes=30)
CLOSED_FYS = ("FY 2023-24", "FY 2024-25", "FY 2025-26")
OPEN_FY = "FY 2026-27"
# last month and this one: SafeOps360 has them, the old safety return does not
GENERATED = [clock.shift(date(2026, 5, 1)), clock.shift(date(2026, 6, 1))]
BASE = ("MANHOURS_H", "LTI_COUNT", "RECORDABLE_COUNT", "FATALITY_COUNT", "NEAR_MISS_COUNT")

TITLES = {
    "LTI": ["Hand caught in sewing machine needle guard", "Slip on wet floor near the washing bay", "Fall from step ladder in the stores",
            "Back strain lifting a fabric roll", "Forklift reversing struck a worker's foot", "Cut from a cutting-table blade"],
    "FATALITY": ["Fatal fall from a mezzanine (generated example)"],
    "MTC": ["Needle prick on the line", "Minor burn at the steam press", "Eye irritation from lint", "Finger cut on a carton strap",
            "Bruise from a trolley", "Wrist strain at the folding table"],
    "RWC": ["Shoulder strain: light work for a week", "Ankle twist on the stairs: restricted duty", "Knee strain: moved off standing work"],
    "FAC": ["Small cut, first aid given", "Headache in the heat, rested", "Splinter from a pallet", "Minor scrape on a rack edge"],
    "NEAR_MISS": ["Pallet nearly toppled in the stores", "Loose cable across the aisle", "Fire exit partly blocked by cartons",
                  "Forklift near-miss at a blind corner", "Steam hose found leaking", "Guard missing on an overlock machine"],
    "PROPERTY": ["Rack damaged by a pallet truck", "Door frame struck by a forklift"],
}


def _rng(*parts) -> random.Random:
    return random.Random(hashlib.sha256("|".join(str(p) for p in parts).encode()).hexdigest())


def _at(d: date, hour: int = 10) -> datetime:
    return datetime(d.year, d.month, d.day, hour, 0, tzinfo=UTC) - IST_OFFSET


def _by_as_of(at: datetime) -> datetime:
    """No later than the morning of the as-of day: the source system has not done anything after it."""
    return min(at, clock.at(clock.as_of(), 9, 0))


def _next(m: date) -> date:
    return date(m.year + (m.month == 12), m.month % 12 + 1, 1)


async def _user(db: AsyncSession, t: Tenant, local: str) -> User | None:
    return (await db.execute(select(User).where(User.email == t.email(local)))).scalar_one_or_none()


# ── 1–2. the demo SafeOps360 instance ───────────────────────────────────────
async def _instance(db: AsyncSession, t: Tenant) -> EsgSafeOpsLink:
    key = f"so360-{t.slug}-demo"
    inst = (await db.execute(select(MockSafeOps360Instance).where(MockSafeOps360Instance.partition == t.partition))).scalar_one_or_none()
    if inst is None:
        db.add(MockSafeOps360Instance(partition=t.partition, available=True, keyId=key))
    link = await SY.get_link(db, t.partition)
    if link is None:
        link = EsgSafeOpsLink(partition=t.partition, baseUrl="mock://safeops360", webUrl=None, tenantRef=t.partition, keyId=key,
                              credentialsRef=key, enabled=True, autoApprove=True, schedule="30 6 * * *")
        db.add(link)
    await db.flush()
    return link


def _split(total: float, own: float, con: float, office: bool, rng: random.Random) -> dict[str, float]:
    """Hours of the month by group: own payroll into employees and permanent workers, contract labour into other workers."""
    if own + con <= 0:
        own, con = 0.65, 0.35
    own_h = round(total * own / (own + con))
    con_h = total - own_h
    if office:
        ep = round(own_h * 0.9)
        return {"EMP_PERM": float(ep), "EMP_OTHER": float(own_h - ep), "WRK_PERM": 0.0, "WRK_OTHER": float(con_h)}
    ep = round(own_h * rng.uniform(0.14, 0.2))
    eo = round(own_h * 0.02)
    return {"EMP_PERM": float(ep), "EMP_OTHER": float(eo), "WRK_PERM": float(own_h - ep - eo), "WRK_OTHER": float(con_h)}


def _incidents(t: Tenant, site: str, month: date, counts: dict[str, int], hours: dict[str, float], hc_high: bool) -> list[dict]:
    rng = _rng(t.seed, "so360", site, month)
    total = sum(hours.values()) or 1.0
    emp_share = (hours["EMP_PERM"] + hours["EMP_OTHER"]) / total
    out, n = [], 0
    for cat in ("FATALITY", "LTI", "MTC", "RWC", "FAC", "NEAR_MISS", "PROPERTY"):
        for _ in range(counts.get(cat, 0)):
            n += 1
            g = "EMP" if rng.random() < emp_share else "WRK"
            perm, other = (hours["EMP_PERM"], hours["EMP_OTHER"]) if g == "EMP" else (hours["WRK_PERM"], hours["WRK_OTHER"])
            emp = "PERM" if rng.random() < (perm / (perm + other) if perm + other else 1) else "OTHER"
            hci = cat == "LTI" and hc_high and rng.random() < 0.12 or cat in ("MTC", "RWC") and rng.random() < 0.02
            # nothing has happened yet after the as-of day
            last = min(28, clock.as_of().day) if (month.year, month.month) == (clock.as_of().year, clock.as_of().month) else 28
            out.append({"ref": f"INC-{site}-{month:%y%m}-{n:03d}", "siteCode": site, "occurredOn": month.replace(day=rng.randint(1, last)),
                        "category": cat, "personGroup": g, "employment": emp, "highConsequence": hci,
                        "title": rng.choice(TITLES[cat]) + (" — fracture" if hci and cat == "LTI" else ""), "status": "CLOSED"})
    return out


async def _feed_data(db: AsyncSession, t: Tenant, sites: dict[str, dict]) -> dict:
    """Generate the instance's incidents, hours and sign-offs from the ledger. Skipped when already there."""
    have = (await db.execute(select(func.count()).select_from(MockSafeOps360Hours).where(MockSafeOps360Hours.partition == t.partition))).scalar_one()
    if have:
        return {"generated": 0}
    led = (await db.execute(select(M.EsgActivityRecord).where(
        M.EsgActivityRecord.partition == t.partition, M.EsgActivityRecord.isCurrent.is_(True), M.EsgActivityRecord.status == M.REC_APPROVED,
        M.EsgActivityRecord.metricCode.in_(BASE)))).scalars().all()
    by: dict[tuple[str, date], dict[str, float]] = defaultdict(dict)
    for r in led:
        by[(r.plantId, r.periodMonth)][r.metricCode] = r.normalisedValue
    srs = {(s.plantId, date(s.year, s.month, 1)): s for s in (await db.execute(select(SafetyReturn).where(
        SafetyReturn.plantId.in_(list(sites))))).scalars()}
    # last month and this month, from the month in review
    for (plant, m), v in list(by.items()):
        if m != clock.review_month() or "MANHOURS_H" not in v:
            continue
        for gm in GENERATED:
            rng = _rng(t.seed, "so360-gen", plant, gm)
            lti = 1 if rng.random() < 0.22 else 0
            by[(plant, gm)] = {"MANHOURS_H": float(round(v["MANHOURS_H"] * rng.uniform(0.96, 1.04))), "LTI_COUNT": float(lti),
                               "RECORDABLE_COUNT": float(lti + rng.randint(0, 2)), "FATALITY_COUNT": 0.0, "NEAR_MISS_COUNT": float(rng.randint(3, 12))}
    n_inc = n_hours = 0
    for (plant, m), v in sorted(by.items(), key=lambda kv: (kv[0][1], sites[kv[0][0]]["code"])):
        if "MANHOURS_H" not in v:
            continue
        site = sites[plant]
        rng = _rng(t.seed, "so360-hours", plant, m)
        sr = srs.get((plant, m))
        hours = _split(v["MANHOURS_H"], float(sr.employeeHours) if sr else 0.0, float(sr.contractorHours) if sr else 0.0,
                       site["siteType"] == "OFFICE", rng)
        lti, fat = int(v.get("LTI_COUNT", 0)), int(v.get("FATALITY_COUNT", 0))
        other_rec = max(0, int(v.get("RECORDABLE_COUNT", 0)) - lti - fat)
        mtc_share = (sr.mtcCount / (sr.mtcCount + sr.rwcCount)) if sr and (sr.mtcCount + sr.rwcCount) else 0.75
        mtc = round(other_rec * mtc_share)
        counts = {"FATALITY": fat, "LTI": lti, "MTC": mtc, "RWC": other_rec - mtc,
                  "FAC": int(sr.facCount) if sr else rng.randint(0, 3),
                  "NEAR_MISS": int(v["NEAR_MISS_COUNT"]) if "NEAR_MISS_COUNT" in v else rng.randint(2, 10),
                  "PROPERTY": 1 if rng.random() < 0.15 else 0}
        for i in _incidents(t, site["code"], m, counts, hours, hc_high=True):
            db.add(MockSafeOps360Incident(partition=t.partition, version=1, updatedAt=_by_as_of(_at(_next(m) + timedelta(days=2))), **i))
            n_inc += 1
        head = site.get("headcount") or max(20, int(v["MANHOURS_H"] / 200))
        for bucket, val in {**hours, "HS_TRAINED": float(round(head * rng.uniform(0.04, 0.12)))}.items():
            db.add(MockSafeOps360Hours(partition=t.partition, siteCode=site["code"], periodMonth=m, bucket=bucket, value=val))
            n_hours += 1
    await db.flush()
    # SafeOps360 signs each month off a few days after it ends: every site up to last month, half of them for this month
    n_off = 0
    codes = sorted({sites[p]["code"] for (p, _m) in by})
    for (plant, m) in sorted(by, key=lambda k: (k[1], sites[k[0]]["code"])):
        code = sites[plant]["code"]
        if m > GENERATED[-1] or (m == GENERATED[-1] and codes.index(code) % 2):
            continue
        await SM.sign_off(db, t.partition, code, m, f"EHS lead, {code}", _by_as_of(_at(_next(m) + timedelta(days=4))))
        n_off += 1
    await db.flush()
    return {"generated": n_inc, "hours": n_hours, "signoffs": n_off}


# ── 3. closed months' history, loaded once ──────────────────────────────────
async def _pin_runs(db: AsyncSession, partition: str) -> int:
    """Pin the inputs of every run before history is loaded, so each can still be replayed exactly."""
    runs = (await db.execute(select(M.EsgCalculationRun).outerjoin(EsgRunManifest, EsgRunManifest.runId == M.EsgCalculationRun.id).where(
        M.EsgCalculationRun.partition == partition, EsgRunManifest.runId.is_(None)))).scalars().all()
    for r in runs:
        await inputs_of(db, r)
    await db.flush()
    return len(runs)


async def _backfill(db: AsyncSession, t: Tenant, link: EsgSafeOpsLink, sites: dict[str, dict], admin: User) -> int:
    by_code = {v["code"]: k for k, v in sites.items()}
    periods = {p.periodMonth: p for p in (await db.execute(select(M.EsgReportingPeriod).where(
        M.EsgReportingPeriod.partition == t.partition, M.EsgReportingPeriod.status.in_([M.PERIOD_LOCKED, M.PERIOD_RESTATED])))).scalars()}
    if not periods:
        return 0
    current = {(r.plantId, r.periodMonth, r.metricCode): r for r in (await db.execute(select(M.EsgActivityRecord).where(
        M.EsgActivityRecord.partition == t.partition, M.EsgActivityRecord.isCurrent.is_(True),
        M.EsgActivityRecord.metricCode.in_(C.FEED_CODES)))).scalars()}
    # From the start of the reporting year SafeOps360 is the source of the hours and injuries as well: the old
    # safety return's copies are replaced by the same figures from the feed, so the year's LTIFR is the feed's.
    go_live = date(clock.fy_start(clock.as_of()).year - 1, 4, 1)
    have = {k for k, r in current.items() if r.origin == "safeops360" or k[1] < go_live or k[2] not in BASE}
    data = await SM.feed(t.partition, min(periods), max(periods))
    now = datetime.now(UTC)
    n = 0
    per_month: dict[str, int] = defaultdict(int)
    for mm in data["months"]:
        month = date.fromisoformat(mm["month"] + "-01")
        period = periods.get(month)
        if period is None:
            continue
        for s in mm["sites"]:
            plant = by_code.get(s["siteCode"])
            if plant is None:
                continue
            ph = hashlib.sha256(json.dumps(s, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            for code in C.FEED_CODES:
                if (plant, month, code) in have:
                    continue
                v = float(s["figures"].get(code, 0.0))
                unit = METRIC_BY_CODE[code]["unit"]
                detail = SY._detail(link, s["siteCode"], month, s, code, "go-live")
                old = current.get((plant, month, code))
                if old is not None:
                    old.isCurrent = False
                db.add(M.EsgActivityRecord(
                    partition=t.partition, plantId=plant, periodId=period.id, periodMonth=month, metricCode=code, value=v, unit=unit,
                    normalisedValue=v, normalisedUnit=unit, sourceType="SAFEOPS360", sourceRef=f"safeops360:{link.tenantRef}:{s['siteCode']}:{mm['month']}",
                    makerId=SY.MAKER, checkerId=admin.id, status=M.REC_APPROVED, aiAssisted=False, evidenceIds=[],
                    comment="History of a closed month, loaded from SafeOps360 at go-live.", version=(old.version + 1) if old else 1,
                    supersedesId=old.id if old else None, isCurrent=True,
                    createdAt=now, submittedAt=now, reviewedAt=now, origin="safeops360", ingestedById=SY.MAKER, ingestedAt=now,
                    rawPayloadHash=ph, sourceDetailJson=detail, approvalJustification="Go-live load of closed months from SafeOps360."))
                n += 1
                per_month[mm["month"]] += 1
    await db.flush()
    for m, k in sorted(per_month.items()):
        await audit(db, t.partition, admin, "SAFEOPS360_HISTORY_LOAD", "EsgReportingPeriod", periods[date.fromisoformat(m + "-01")].id,
                    {"month": m, "entries": k, "note": "Closed month: loaded once at go-live (new figures, and the hours and injuries from the start of the reporting year)"},
                    reason="Go-live load of the SafeOps360 history for closed months")
    return n


async def _checked_before_review(db: AsyncSession, t: Tenant) -> int:
    """Feed figures of months before the one in review that the sync sent for review (flags to look at) were
    checked by the site's checker back then: approved, with the check on the audit trail."""
    rm = clock.review_month()
    sites = await site_map(db, t.partition)
    waiting = (await db.execute(select(M.EsgActivityRecord).where(
        M.EsgActivityRecord.partition == t.partition, M.EsgActivityRecord.origin == "safeops360",
        M.EsgActivityRecord.isCurrent.is_(True), M.EsgActivityRecord.status == M.REC_SUBMITTED,
        M.EsgActivityRecord.periodMonth < rm))).scalars().all()
    n = 0
    for r in waiting:
        code = sites.get(r.plantId, {}).get("code", "")
        checker = await _user(db, t, f"checker.{code.split('-')[-1].lower()}") if code else None
        if checker is None:
            continue
        when = clock.at(date(r.periodMonth.year + (r.periodMonth.month == 12), r.periodMonth.month % 12 + 1, 1) + timedelta(days=24), 15, 0)
        r.status, r.checkerId, r.reviewedAt = M.REC_APPROVED, checker.id, min(when, datetime.now(UTC))
        r.approvalJustification = "Checked against the site's safety register: the hours are right."
        task = await db.get(M.EsgDataTask, r.taskId) if r.taskId else None
        if task is not None:
            task.status, task.currentRecordId = M.TASK_APPROVED, r.id
        for a in (await db.execute(select(EsgEntryAnomaly).where(EsgEntryAnomaly.recordId == r.id, EsgEntryAnomaly.status == AN_OPEN))).scalars():
            a.status, a.resolvedById, a.resolvedAt = AN_OVERRIDDEN, checker.id, r.reviewedAt
            a.reasonCode, a.justification = "VERIFIED_WITH_SITE", r.approvalJustification
        await audit(db, t.partition, checker, "RECORD_APPROVE", "EsgActivityRecord", r.id,
                    {"taskId": r.taskId, "comment": r.approvalJustification, "origin": "safeops360"})
        n += 1
    await db.flush()
    return n


# ── 4. a late change in SafeOps360 ──────────────────────────────────────────
async def _late_change(db: AsyncSession, t: Tenant) -> str | None:
    """Reclassify one medical-treatment case of January of the reporting year as a lost-time injury, after SafeOps360 signed the month off."""
    jan = date(clock.fy_start(clock.as_of()).year, 1, 1)
    cands = (await db.execute(select(MockSafeOps360Incident).where(
        MockSafeOps360Incident.partition == t.partition, MockSafeOps360Incident.category == "MTC",
        MockSafeOps360Incident.occurredOn >= jan, MockSafeOps360Incident.occurredOn < _next(jan)).order_by(MockSafeOps360Incident.ref))).scalars().all()
    if not cands:
        return None
    done = (await db.execute(select(func.count()).select_from(MockSafeOps360Incident).where(
        MockSafeOps360Incident.partition == t.partition, MockSafeOps360Incident.version > 1))).scalar_one()
    if done:
        return None
    i = cands[0]
    i.category, i.version, i.updatedAt = "LTI", 2, _at(clock.as_of() - timedelta(days=9))
    i.title = i.title + " — reclassified: three days off on the doctor's advice"
    await db.flush()
    return i.ref


# ── 6. the BRSR social forms ────────────────────────────────────────────────
def _hc(values: dict[str, float], grp: str, g: str) -> float:
    if grp in ("EMP", "WRK"):
        parts = ("EP", "EO") if grp == "EMP" else ("WP", "WO")
        gs = ("M", "F") if g == "T" else (g,)
        return sum(values.get(C.hc(p, x), 0.0) for p in parts for x in gs)
    gs = ("M", "F") if g == "T" else (g,)
    return sum(values.get(C.hc(grp, x), 0.0) for x in gs)


def generate_year(t: Tenant, fy: str, base: dict[str, float]) -> dict[str, float]:
    """Every figure the forms ask for, for one year, consistent with the headcount the ledger has. Generated."""
    rng = _rng(t.seed, "social", fy)
    v: dict[str, float] = dict(base)
    yr = int(fy[3:7]) - 2023
    for g in ("M", "F"):
        v.setdefault(f"HC_EMP_OTHER_{g}", float(round(v.get(f"HC_EMP_PERM_{g}", 400) * rng.uniform(0.03, 0.06))))
    for grp in ("EP", "EO", "WP", "WO"):
        for g in ("M", "F"):
            v[f"S_A18B_{grp}_{g}"] = float(round(v.get(C.hc(grp, g), 0) * rng.uniform(0.004, 0.012)))
    v.update({"S_A19_BOD_TOTAL_A": 9.0, "S_A19_BOD_FEMALES_B": 2.0 + (yr >= 2), "S_A19_KMP_TOTAL_A": 4.0, "S_A19_KMP_FEMALES_B": 1.0})
    for grp in ("EP", "WP"):
        for g in ("M", "F"):
            v[f"S_A20_{grp}_L{g}"] = float(round(v.get(C.hc(grp, g), 0) * rng.uniform(0.07, 0.16 if grp == "WP" else 0.12)))
    for r, prog, cov in (("BOD", 3, 100), ("KMP", 3, 100), ("EMP_OTHER", 6, 92), ("WRK", 8, 85)):
        v[f"S_P1E1_{r}_PROGRAMMES"] = float(prog + rng.randint(0, 2))
        v[f"S_P1E1_{r}_COVERED"] = float(min(100, cov + rng.randint(0, 6)))
        v[f"S_P1E1_{r}_ANTI_CORR"] = float(min(100, cov - 5 + rng.randint(0, 8)))
    v["S_P1E4_AC_POLICY_YN"] = 1.0
    for r in ("DIR", "KMP", "EMP", "WRK"):
        v[f"S_P1E5_{r}_DISCIPLINARY"] = float(rng.randint(0, 3) if r in ("EMP", "WRK") else 0)
    v["S_P1E6_DIR_COI"] = v["S_P1E6_KMP_COI"] = 0.0
    for key, groups in (("P3E1A", ("EP", "EO")), ("P3E1B", ("WP", "WO"))):
        for grp in groups:
            for g in ("M", "F"):
                n = v.get(C.hc(grp, g), 0)
                cov = 1.0 if grp in ("EP", "WP") else 0.9
                shares = {"HEALTH": 1.0, "ACCIDENT": 1.0, "MATERNITY": 1.0 if g == "F" else 0.0, "PATERNITY": 0.6 if g == "M" else 0.0,
                          "DAYCARE": 0.85 if g == "F" else 0.35}
                for m_, share in shares.items():
                    v[f"S_{key}_{grp}_{g}_{m_}"] = float(round(n * share * cov))
    for r, e, w in (("PF", 100, 100), ("GRATUITY", 100, 100), ("ESI", 18, 96), ("OTHERS", 0, 0)):
        v[f"S_P3E2_{r}_EMP_COVERED"], v[f"S_P3E2_{r}_WRK_COVERED"] = float(e), float(w)
        v[f"S_P3E2_{r}_DEPOSITED"] = 1.0 if e or w else 0.0
    v["S_P3E3_ACCESSIBLE_YN"] = v["S_P3E4_EO_POLICY_YN"] = v["S_P3E10_HSMS_YN"] = 1.0
    for grp in ("EP", "WP"):
        for g in ("M", "F"):
            took = round(v.get(C.hc(grp, g), 0) * (0.02 if g == "M" else 0.03) * rng.uniform(0.8, 1.2))
            ret = round(took * rng.uniform(0.85, 0.98))
            v[f"S_P3E5_{g}_{grp}_TOOK"], v[f"S_P3E5_{g}_{grp}_RET"] = float(took), float(ret)
            v[f"S_P3E5_{g}_{grp}_KEPT"] = float(round(ret * rng.uniform(0.75, 0.95)))
    for r in ("WP", "WO", "EP", "EO"):
        v[f"S_P3E6_{r}_GRIEVANCE"] = 1.0
    for grp in ("EMP", "WRK"):
        for g in ("M", "F"):
            n = _hc(v, grp, g)
            v[f"S_P3E8_{grp}_{g}_HS"] = float(round(n * rng.uniform(0.82, 0.97)))
            v[f"S_P3E8_{grp}_{g}_SKILL"] = float(round(n * rng.uniform(0.35, 0.6)))
            v[f"S_P3E9_{grp}_{g}_REVIEWED"] = float(round(n * (rng.uniform(0.9, 1.0) if grp == "EMP" else rng.uniform(0.25, 0.4))))
    for r in ("WC", "HSC"):
        filed = rng.randint(2, 9)
        resolved = filed - rng.randint(0, 1)
        v[f"S_P3E13_{r}_FILED"], v[f"S_P3E13_{r}_RESOLVED"], v[f"S_P3E13_{r}_PENDING"] = float(filed), float(resolved), float(filed - resolved)
    for grp in ("EP", "EO", "WP", "WO"):
        for g in ("M", "F"):
            n = v.get(C.hc(grp, g), 0)
            eq = round(n * (0.0 if grp.startswith("E") else rng.uniform(0.35, 0.55)))
            v[f"S_P5E2_{grp}_{g}_EQ_MIN"], v[f"S_P5E2_{grp}_{g}_MORE_MIN"] = float(eq), float(n - eq)
    grow = 1.06 ** yr
    v.update({"S_P5E3A_BOD_M_N": 9.0 - v["S_A19_BOD_FEMALES_B"], "S_P5E3A_BOD_F_N": v["S_A19_BOD_FEMALES_B"],
              "S_P5E3A_BOD_M_MED": round(1_600_000 * grow, -3), "S_P5E3A_BOD_F_MED": round(1_550_000 * grow, -3),
              "S_P5E3A_KMP_M_N": 3.0, "S_P5E3A_KMP_F_N": 1.0, "S_P5E3A_KMP_M_MED": round(24_000_000 * grow, -4),
              "S_P5E3A_KMP_F_MED": round(19_500_000 * grow, -4)})
    emp_m, emp_f = _hc(v, "EMP", "M"), _hc(v, "EMP", "F")
    wrk_m, wrk_f = _hc(v, "WRK", "M"), _hc(v, "WRK", "F")
    v.update({"S_P5E3A_EMP_OTHER_M_N": emp_m, "S_P5E3A_EMP_OTHER_F_N": emp_f, "S_P5E3A_EMP_OTHER_M_MED": round(720_000 * grow, -3),
              "S_P5E3A_EMP_OTHER_F_MED": round(690_000 * grow, -3), "S_P5E3A_WRK_M_N": wrk_m, "S_P5E3A_WRK_F_N": wrk_f,
              "S_P5E3A_WRK_M_MED": round(204_000 * grow, -3), "S_P5E3A_WRK_F_MED": round(198_000 * grow, -3)})
    posh = v.get("POSH_COMPLAINTS", 6.0)
    sh_res = posh - (1 if rng.random() < 0.5 else 0)
    v["S_P5E6_SH_RESOLVED"], v["S_P5E6_SH_PENDING"] = float(sh_res), float(posh - sh_res)
    for r in ("DISC", "CHILD", "FORCED", "WAGES", "OTHER_HR"):
        filed = 0 if r in ("CHILD", "FORCED") else rng.randint(0, 4)
        v[f"S_P5E6_{r}_FILED"], v[f"S_P5E6_{r}_RESOLVED"], v[f"S_P5E6_{r}_PENDING"] = float(filed), float(filed), 0.0
    v["S_P7E1_ASSOC_VALUE"], v["S_P7E1_POLCON_VALUE"] = float(4 + (yr >= 1)), 0.0
    v.update({"S_P8L6_CSR_SPEND_VALUE": round(98_000_000 * grow, -5), "S_P8L6_CSR_ASP_VALUE": round(14_000_000 * grow, -5),
              "S_P8L6_BENEFITTED_VALUE": float(rng.randint(28_000, 42_000)), "S_P8L6_VULNERABLE_VALUE": 0.0})
    v["S_P8L6_VULNERABLE_VALUE"] = float(round(v["S_P8L6_BENEFITTED_VALUE"] * rng.uniform(0.62, 0.78)))
    for r, hi in (("DP", 3), ("ADV", 2), ("CYBER", 1), ("ESSENTIAL", 0), ("RTP", 1), ("UTP", 2), ("OTHER", 380)):
        got = rng.randint(hi // 2, hi) if hi else 0
        v[f"S_P9E3_{r}_RECEIVED"], v[f"S_P9E3_{r}_PENDING"] = float(got), float(rng.randint(0, max(0, got // 20)))
    v["S_P9E5_CYBER_POLICY_YN"] = 1.0
    v["S_P9E7_BREACH_PII_VALUE"] = 0.0
    return v


OWNER_USER = {"HR": "hr.owner", "SAFETY": "hr.owner", "LEGAL": "sustainability.lead", "CUSTOMER": "sustainability.lead",
              "CSR": "finance.owner", "FINANCE": "finance.owner"}


async def _closed_years(db: AsyncSession, t: Tenant, users: dict[str, User], admin: User, checker: User) -> dict[str, int]:
    plant = await F.corporate_site(db, t.partition)
    out = {}
    for fy in CLOSED_FYS:
        period = await F.period_for(db, t.partition, fy, create=False)
        if period is None:
            continue
        m = period.periodMonth
        cur = {r.metricCode: r for r in (await db.execute(select(M.EsgActivityRecord).where(
            M.EsgActivityRecord.partition == t.partition, M.EsgActivityRecord.plantId == plant, M.EsgActivityRecord.periodMonth == m,
            M.EsgActivityRecord.isCurrent.is_(True)))).scalars()}
        tasks = {x.metricCode: x for x in (await db.execute(select(M.EsgDataTask).where(
            M.EsgDataTask.partition == t.partition, M.EsgDataTask.plantId == plant, M.EsgDataTask.periodMonth == m))).scalars()}
        base = {k: r.normalisedValue for k, r in cur.items()}
        vals = generate_year(t, fy, base)
        at = _at(date(m.year, 4, 20))
        n = 0
        for tab in C.TABLES:
            maker = users.get(OWNER_USER.get(tab.owner, "hr.owner")) or admin
            for cell in F.entered(tab):
                if cell.code in cur or cell.code not in vals:
                    continue
                v, unit = vals[cell.code], METRIC_BY_CODE[cell.code]["unit"]
                task = tasks.get(cell.code)
                if task is None:
                    task = M.EsgDataTask(partition=t.partition, plantId=plant, periodId=period.id, periodMonth=m, metricCode=cell.code,
                                         assigneeId=maker.id, checkerId=checker.id, dueDate=m + timedelta(days=60), status=M.TASK_APPROVED)
                    db.add(task)
                    await db.flush()
                    tasks[cell.code] = task
                rec = M.EsgActivityRecord(
                    partition=t.partition, plantId=plant, periodId=period.id, periodMonth=m, metricCode=cell.code, value=v, unit=unit,
                    normalisedValue=v, normalisedUnit=unit, sourceType="IMPORT", sourceRef=f"hr-workbook:{fy}:{tab.brsr}", makerId=maker.id,
                    checkerId=checker.id, status=M.REC_APPROVED, aiAssisted=False, evidenceIds=[], taskId=task.id, version=1, isCurrent=True,
                    createdAt=at, submittedAt=at, reviewedAt=at + timedelta(days=3), origin="legacy_import", ingestedById=admin.id,
                    ingestedAt=datetime.now(UTC), comment=f"{fy} workbook, BRSR {tab.brsr} (generated sample figure)")
                db.add(rec)
                await db.flush()
                task.status, task.currentRecordId, task.draftValue, task.draftUnit = M.TASK_APPROVED, rec.id, v, unit
                n += 1
        if n:
            await audit(db, t.partition, admin, "LEGACY_IMPORT", "EsgReportingPeriod", period.id,
                        {"fy": fy, "entries": n, "source": "HR workbook — BRSR social and governance tables (generated sample figures)"},
                        reason="Closed year loaded from the workbook it was reported from")
        out[fy] = n
    return out


# FY 2026-27, through the forms: (table, how far it got)
OPEN_PLAN = [("P1E4", "approve"), ("P3E3", "approve"), ("P3E4", "approve"), ("P3E10", "approve"), ("P9E5", "approve"),
             ("P3E6", "submit"), ("P1E6", "submit"), ("P5E6", "return"), ("A19", "draft"), ("P7E1", "draft")]


async def _open_year(db: AsyncSession, t: Tenant, users: dict[str, User], checker: User) -> dict[str, str]:
    period = await F.period_for(db, t.partition, OPEN_FY, create=True)
    if period.status in (M.PERIOD_LOCKED, M.PERIOD_RESTATED):
        return {}
    last = await F.year_values(db, t.partition, CLOSED_FYS[-1], approved_only=True)
    vals = generate_year(t, OPEN_FY, {k: v for k, v in last[0].items() if v is not None and (k.startswith("HC_") or k == "POSH_COMPLAINTS")})
    out = {}
    for key, step in OPEN_PLAN:
        tab = C.TABLE_BY_KEY[key]
        s = await F.load(db, t.partition, OPEN_FY, tab)
        if s.status() != F.EMPTY:
            out[key] = f"left as {s.status().lower()}"
            continue
        maker = users.get(OWNER_USER.get(tab.owner, "hr.owner"))
        values = {c.code: vals.get(c.code) for c in F.entered(tab) if vals.get(c.code) is not None}
        if key == "P5E6":
            values["S_P5E6_SH_RESOLVED"] = values.get("S_P5E6_SH_RESOLVED", 0) + 1  # one more than the ICC register: returned below
        await F.save_draft(db, t.partition, maker, OPEN_FY, tab, values)
        if step != "draft":
            await F.submit(db, t.partition, maker, OPEN_FY, tab, None, "Year to date, from the HR system (generated sample figures).")
        if step == "approve":
            await F.review(db, t.partition, checker, OPEN_FY, tab, "approve", "Checked against the policy register.")
        elif step == "return":
            await F.review(db, t.partition, checker, OPEN_FY, tab, "return",
                           "Sexual harassment resolved does not match the ICC register: one case is still open. Please recheck.")
        out[key] = step
    return out


# ── 7. the policy register ──────────────────────────────────────────────────
# name, principles, owner, board approved (None: in August of the reporting year), reviewed by, frequency, procedures,
# value chain, standards, assessed by (fictional agencies)
POLICIES = [
    ("Code of Conduct", ["P1"], "sustainability.lead", date(2021, 5, 14), "BOARD_COMMITTEE", "ANNUALLY", True, True, None, None),
    ("Anti-bribery and Anti-corruption Policy", ["P1"], "sustainability.lead", date(2021, 5, 14), "BOARD_COMMITTEE", "ANNUALLY", True, True,
     None, None),
    ("Whistle-blower and Vigil Mechanism Policy", ["P1", "P5"], "sustainability.lead", date(2020, 8, 7), "BOARD_COMMITTEE", "ANNUALLY", True,
     False, None, None),
    ("Supplier Code of Conduct", ["P2", "P5"], "procurement.owner", date(2022, 2, 11), "OTHER_COMMITTEE", "ANNUALLY", True, True,
     "SA8000; ZDHC Manufacturing Restricted Substances List", "Seshadri Varma Social Compliance LLP"),
    ("Health and Safety Policy", ["P3"], "hr.owner", date(2021, 11, 12), "DIRECTOR", "HALF_YEARLY", True, True, "ISO 45001", None),
    ("Prevention of Sexual Harassment (POSH) Policy", ["P3", "P5"], "hr.owner", date(2019, 7, 26), "BOARD_COMMITTEE", "ANNUALLY", True,
     False, None, None),
    ("Employee Welfare and Equal Opportunity Policy", ["P3", "P5"], "hr.owner", date(2022, 5, 20), "BOARD_COMMITTEE", "ANNUALLY", True,
     False, None, None),
    ("Human Rights Policy", ["P5"], "hr.owner", date(2022, 5, 20), "BOARD_COMMITTEE", "ANNUALLY", True, True, "UN Guiding Principles", None),
    ("Stakeholder Engagement Policy", ["P4"], "sustainability.lead", date(2022, 8, 12), "BOARD_COMMITTEE", "ANNUALLY", True, False, None, None),
    ("Environment Policy", ["P2", "P6"], "sustainability.lead", date(2021, 11, 12), "BOARD_COMMITTEE", "ANNUALLY", True, True,
     "ISO 14001; Higg Facility Environmental Module", "Ponnagiri Environmental Verification Services Pvt Ltd"),
    ("Public Policy Advocacy Policy", ["P7"], "sustainability.lead", None, "BOARD_COMMITTEE", "ANNUALLY", True, False, None, None),
    ("Corporate Social Responsibility Policy", ["P8"], "finance.owner", date(2021, 5, 14), "BOARD_COMMITTEE", "ANNUALLY", True, False,
     None, None),
    ("Customer Grievance and Data Privacy Policy", ["P9"], "sustainability.lead", date(2022, 2, 11), "BOARD_COMMITTEE", "ANNUALLY", True,
     False, "ISO 27001 (information security)", None),
]


def _approved_on(approved: date | None) -> date:
    return approved or date(clock.fy_start(clock.as_of()).year - 1, 8, 8)


def _last_review(approved: date) -> date:
    """The last review: an anniversary of the approval in the past year and a half, so some reviews are due."""
    today = clock.as_of()
    m, d = approved.month, min(approved.day, 28)
    last = date(today.year, m, d) if m < 6 else date(today.year - 1, m, d)
    if last > today:
        last = date(last.year - 1, m, d)
    return max(last, approved)


async def _policies(db: AsyncSession, t: Tenant, admin: User) -> int:
    have = {p.name: p for p in (await db.execute(select(EsgPolicy).where(EsgPolicy.partition == t.partition))).scalars()}
    n = 0
    for name, prin, owner, approved, rev, freq, proc, vc, std, assessor in POLICIES:
        old = have.get(name)
        if old is not None:
            # a register loaded before the agencies were named, and not changed by a person since
            if assessor and old.version == 1 and "TODO" in (old.assessor or ""):
                before = old.assessor
                old.assessor, old.version = assessor, 2
                await audit(db, t.partition, admin, "POLICY_UPDATE", "EsgPolicy", old.id, {"name": name},
                            before={"assessor": before, "version": 1}, after={"assessor": assessor, "version": 2},
                            reason="The external agency that assessed the policy is named")
            continue
        approved = _approved_on(approved)
        u = await _user(db, t, owner)
        last = _last_review(approved)
        p = EsgPolicy(partition=t.partition, name=name, principles=prin, ownerId=u.id if u else None, ownerFunction=owner.split(".")[0].upper(),
                      boardApprovedOn=approved, lastReviewedOn=last, nextReviewOn=date(last.year + 1, last.month, last.day),
                      reviewedBy=rev, reviewFrequency=freq, webLink=None, translatedToProcedures=proc, extendsToValueChain=vc,
                      standards=std, independentAssessment=bool(assessor), assessor=assessor, status=POLICY_ACTIVE, version=1,
                      createdById=admin.id)
        db.add(p)
        await db.flush()
        await audit(db, t.partition, admin, "POLICY_CREATE", "EsgPolicy", p.id, {"name": name, "note": "Policy register loaded at set-up"},
                    after={"name": name, "principles": prin, "boardApprovedOn": approved.isoformat()})
        n += 1
    return n


# ── 7b. the Section B answers kept beside the register ──────────────────────
# Highest authority (question 8) and the board committee (question 9). Fictional people.
AUTHORITY = ("Meera Raghunath", "Whole-time Director and Chief Sustainability Officer", "07316425")
COMMITTEE = ("Risk Management and Sustainability Committee of the Board: three directors, two of them independent, chaired by an "
             "independent director. It meets every quarter, reviews ESG risks and progress against the climate, water, safety and "
             "people targets, and recommends this report to the Board.")

# Question 5 and 6 in the sustainability team's words; the company's objectives add their figures (see PM.suggestions).
PRINCIPLE_TEXT = {
    "P1": ("Every director, key managerial person, employee and worker completes code of conduct and anti-bribery training every year. "
           "Every whistle-blower complaint is investigated and closed within 90 days.",
           "All directors and key managerial personnel completed the training. Coverage of workers fell short of everyone, mainly among "
           "contract workers who joined during the year; plant HR teams now hold induction and refresher sessions every month. "
           "Whistle-blower complaints were closed within 90 days."),
    "P2": ("Every chemical formulation used in wet processing conforms to the ZDHC Manufacturing Restricted Substances List, and every "
           "critical fabric and trims supplier is assessed against the Supplier Code of Conduct, by {by}.",
           "Conformant formulations and assessed suppliers both rose during the year. Dye-house suppliers whose wastewater tests failed "
           "are on corrective action plans and are tested again every quarter."),
    "P3": ("Zero fatalities every year, and every plant certified to ISO 45001 by {by}.",
           "There was no fatality. Every lost-time injury was investigated by the plant safety committee, and machine guarding and "
           "forklift routes were the main corrective actions."),
    "P4": ("Consult workers, the communities around each unit, buyers and suppliers every year, and review material topics with "
           "them every two years.",
           "Workers' committees at every unit, buyers and key suppliers took part in the materiality review; community meetings were "
           "held near each unit."),
    "P5": ("No child labour or forced labour in our operations or tier 1 suppliers, equal pay for equal work, and every complaint "
           "under the POSH policy resolved within 90 days.",
           "Tier 1 supplier audits found no child labour or forced labour. The internal committees handled every POSH complaint "
           "within the time the law allows."),
    "P6": (None, None),
    "P7": ("Take public policy positions only through industry associations, on positions the Board has approved, and disclose "
           "them every year.",
           "Positions on textile effluent standards and on open access to renewable power were taken through two industry "
           "associations. No political contribution was made."),
    "P8": ("Spend the full CSR obligation every year, at least two thirds of it on skilling and health in the districts where our "
           "units are.",
           "The CSR obligation was spent in full, most of it on the skilling centres and health camps near our units."),
    "P9": ("Resolve every consumer complaint within 30 days, with no data privacy breach.",
           "Most complaints were resolved within 30 days; the few open at year end concern product returns. No data privacy breach "
           "occurred."),
}
# Why an objective is behind plan (question 6 asks for the reasons), by the figure it tracks.
BEHIND = {
    "GHG_S12_LB_TCO2E": "Emissions are behind plan: output rose, and the conversion of two coal-fired boilers to biomass slipped to "
                        "next year.",
    "ENERGY_RENEWABLE_PCT": "The renewable share is behind plan while the open-access solar contract waits for approval from the "
                            "state electricity regulator.",
    "WATER_CONSUMPTION_KL": "Water use is behind plan because the second wastewater recycling plant was commissioned late in the year.",
    "WASTE_DISPOSED_T": "Landfill waste is behind plan until the new fabric-waste recycling partner takes all cuttings.",
    "ENERGY_TOTAL_GJ": "Energy use is behind plan because of the extra shift run to meet export orders.",
    "WOMEN_PCT": "Women's share of the workforce has not risen as planned, because the new units hired mostly for machine maintenance.",
    "WAGES_FEMALE_PCT": "Wages paid to women lag while more men hold supervisory grades; a promotion programme for women started "
                        "this year.",
    "LTIFR": "The injury rate is behind plan; most injuries were hand injuries at sewing and cutting machines, where guards have "
             "since been fitted.",
    "MSME_SOURCING_PCT": "MSME sourcing is behind plan because two large fabric contracts went to mills that are not MSMEs.",
    "WAGES_SMALL_TOWN_PCT": "The share of wages in smaller towns is behind plan while the new units near the cities ramp up.",
}


def _join(*parts: str | None) -> str | None:
    text = " ".join(p.strip() for p in parts if p and p.strip())
    return text or None


async def _statement(db: AsyncSession, t: Tenant, fy: str) -> str:
    """The director's statement (question 7) for ``fy``, with the year's figures where they have been calculated."""
    objs = (await db.execute(select(M.EsgObjective).where(M.EsgObjective.partition == t.partition,
                                                         M.EsgObjective.metricCode.is_not(None)))).scalars().all()
    book = ProgressBook(db, t.partition, as_of=fy)
    await book.load(list(objs))
    by = {o.metricCode: o for o in objs}

    def fig(*codes: str):
        o = next((by[c] for c in codes if c in by), None)
        act = book.latest_actual(o) if o else None
        return (o, act.value) if act is not None and act.fy == fy else (None, None)

    plants = [s for s in t.sites if s.get("type") == "MANUFACTURING"]
    states = sorted({s["state"] for s in plants})
    where = " and ".join(states) if states else "India"
    lines = [f"{fy} was a year of steady growth for {t.shortName}, and it showed us how much work remains on our environmental "
             f"goals. Our {len(plants)} manufacturing units in {where} ran close to full capacity for most of the year."]
    o, v = fig("GHG_S12_LB_TCO2E", "GHG_S12_MB_TCO2E", "GHG_S12_TCO2E")
    if o and o.baselineValue:
        change = (v - o.baselineValue) / o.baselineValue * 100
        cut = round((o.baselineValue - o.targetValue) / o.baselineValue * 100)
        if change > 0:
            lines.append(f"Our Scope 1 and 2 emissions were {num(change, 1)}% above the {o.baselineYear} base year, against our "
                         f"commitment to cut them by {cut}% by {o.targetYear}. Higher output and two coal-fired boilers still waiting "
                         f"for conversion were the main causes; the biomass conversions and an open-access solar contract for our "
                         f"{states[-1] + ' ' if len(states) > 1 else ''}units are now planned for the coming year.")
        else:
            lines.append(f"Our Scope 1 and 2 emissions were {num(-change, 1)}% below the {o.baselineYear} base year, on the way to "
                         f"our commitment to cut them by {cut}% by {o.targetYear}.")
    o, v = fig("ENERGY_RENEWABLE_PCT")
    if o:
        lines.append(f"Our {o.name.lower()} was {PM.amount(v, '%')}, against a target of {PM.amount(o.targetValue, '%')} by {o.targetYear}.")
    o, v = fig("WATER_CONSUMPTION_KL")
    if o:
        lines.append(f"Water remains the most material local issue for our wet-processing units: we used {PM.amount(v, o.unit)}, against "
                     f"{PM.amount(o.baselineValue, o.unit)} in {o.baselineYear}, and we have committed to {PM.amount(o.targetValue, o.unit)} "
                     f"by {o.targetYear}.")
    o, v = fig("WOMEN_PCT")
    if o:
        lines.append(f"Women make up {PM.amount(v, '%')} of our workforce; our next step is to bring more of them into supervisory roles.")
    o, v = fig("LTIFR")
    if o:
        lines.append(f"Our lost-time injury frequency rate was {num(v, 2)} per million hours worked, against a target of "
                     f"{num(o.targetValue, 2)} by {o.targetYear}, and every lost-time injury was investigated by the plant safety committee.")
    lines.append("The Board's Risk Management and Sustainability Committee reviews these targets every quarter. We will keep reporting "
                 "our progress openly, including where we fall short.")
    return " ".join(lines) + f"\n\n{AUTHORITY[0]}\n{AUTHORITY[1]}"


async def _policy_answers(db: AsyncSession, t: Tenant, author: User) -> int:
    """Section B questions 5 to 9 and 12 for the reporting year and (question 12) the year before. The current
    year's answers are written during the year, on the Section B screen. A year or principle that already has
    answers is left as it is."""
    have_fys = {f for (f,) in (await db.execute(select(M.EsgReportingPeriod.fy).where(M.EsgReportingPeriod.partition == t.partition))).all()}
    reporting = clock.last_complete_fy()
    before_fy = clock.fy_of_start_year(clock.fy_start(clock.as_of()).year - 2)
    n = 0

    async def keep(model, fy: str, principle: str | None, vals: dict) -> None:
        nonlocal n
        q = select(model).where(model.partition == t.partition, model.fy == fy)
        if principle:
            q = q.where(model.principle == principle)
        if not any(v not in (None, []) for v in vals.values()) or (await db.execute(q)).scalar_one_or_none() is not None:
            return
        row = model(partition=t.partition, fy=fy, **({"principle": principle} if principle else {}), **vals, version=1, updatedById=author.id)
        db.add(row)
        await db.flush()
        detail = {"fy": fy, **({"principle": principle} if principle else {}), "note": "Section B answers loaded at set-up"}
        entity = "POLICY_ANSWER" if principle else "POLICY_GOVERNANCE"
        await audit(db, t.partition, author, f"{entity}_CREATE", model.__name__, row.id, detail,
                    after={**{k: v for k, v in vals.items() if v not in (None, [])}, "version": 1})
        n += 1

    horizon = max((o.targetYear for o in (await db.execute(select(M.EsgObjective).where(
        M.EsgObjective.partition == t.partition))).scalars()), default=None)
    _run, tot = await fy_totals(db, t.partition, {"FATALITIES"})
    fat = tot.get((reporting, "FATALITIES"))
    deaths = int(fat.value) if fat is not None and fat.computable and fat.value else 0
    no_fatality = "There was no fatality."
    fatality = (f"We deeply regret that {deaths} fatal incident{'s' if deaths > 1 else ''} occurred during the year; the Board's committee "
                f"reviewed each investigation, and the corrective actions are tracked to closure at every unit.")

    def timed(text: str | None) -> str | None:
        if not text:
            return None
        return text.replace("{by}", horizon) if horizon else text.replace(", by {by}", "").replace(" by {by}", "")

    for fy in (reporting,):
        if fy not in have_fys:
            continue
        sug = await PM.suggestions(db, t.partition, fy)
        for p in PM.PRINCIPLES:
            mine, s = PRINCIPLE_TEXT.get(p, (None, None)), sug.get(p, {})
            vals = {"commitments": _join(timed(mine[0]), s.get("commitments"))}
            if fy == reporting:  # the current year's performance is reported once it ends
                said = mine[1].replace(no_fatality, fatality) if mine[1] and deaths else mine[1]
                vals["performance"] = _join(said, s.get("performance"), *[BEHIND.get(c) for c in s.get("behind", [])])
            await keep(EsgPolicyPrinciple, fy, p, vals)
        gov = {"authorityName": AUTHORITY[0], "authorityDesignation": AUTHORITY[1], "authorityDin": AUTHORITY[2],
               "hasCommittee": True, "committeeDetails": COMMITTEE}
        if fy == reporting:
            gov["directorStatement"] = await _statement(db, t, fy)
        await keep(EsgPolicyGovernance, fy, None, gov)
    if before_fy in have_fys:
        _pol, by_p = await PM.register(db, t.partition, before_fy)
        for p in PM.PRINCIPLES:
            if not by_p[p]:
                await keep(EsgPolicyPrinciple, before_fy, p, {"notCoveredReasons": ["PLANNED_NEXT_FY"]})
    return n


async def seed(db: AsyncSession, t: Tenant) -> str:
    admin, checker = await _user(db, t, "esg.admin"), await _user(db, t, "checker.co")
    if admin is None or checker is None:
        return "skipped: demo users not found"
    users = {k: u for k in set(OWNER_USER.values()) | {"procurement.owner"} if (u := await _user(db, t, k))}
    sites = await site_map(db, t.partition)
    out: dict[str, object] = {}

    link = await _instance(db, t)
    out.update(await _feed_data(db, t, sites))
    await db.commit()
    out["pinned"] = await _pin_runs(db, t.partition)
    out["history"] = await _backfill(db, t, link, sites, admin)
    out["late"] = await _late_change(db, t)
    await db.commit()

    s = await SY.sync(db, t.partition, trigger="SEED", user=None)
    out["sync"] = {k: v for k, v in (s.countsJson or {}).items() if k != "months"}
    out["checked"] = await _checked_before_review(db, t)
    await db.commit()

    out["closed"] = sum((await _closed_years(db, t, users, admin, checker)).values())
    await db.commit()
    out["open"] = len(await _open_year(db, t, users, checker))
    out["policies"] = await _policies(db, t, admin)
    await db.commit()
    out["section B answers"] = await _policy_answers(db, t, users.get("sustainability.lead") or admin)
    await db.commit()

    fys = sorted({f for (f,) in (await db.execute(select(M.EsgReportingPeriod.fy).where(M.EsgReportingPeriod.partition == t.partition))).all()})
    try:
        run, _r, _ih, _oh = await run_calculation(db, t.partition, fys, admin.id, title="All years, with the BRSR social tables")
        out["run"] = f"engine {run.engineVersion}"
    except RestatementRequired as e:
        out["run"] = f"skipped: restatement required for {', '.join(e.fys)}"
    return ", ".join(f"{k} {v}" for k, v in out.items())
