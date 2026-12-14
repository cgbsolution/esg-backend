"""Kaveri Threadworks Ltd — synthetic ESG demo tenant generator.

Deterministic (fixed RNG seed), idempotent (--reset), parameterised.

    python -m scripts.setup_db                              # once: tables and catalogues
    python -m seed.esg_demo.generate --reset                # default: 16 sites, 39 months, seed 4242
    python -m seed.esg_demo.generate --reset --sites 8 --months 24 --seed 7

Everything here is FICTIONAL: company, towns, people, suppliers, labs, peers,
figures. Bills use a generic layout with no utility or vendor names/logos.
It only ever writes rows it owns (partition KAVERI, site codes KTW-*, emails
@kaveri.demo / @northgate-assurance.demo).

Injected data-quality defects (each caught by a named rule in app/esg/dq.py):
  1 missing water-meter month              -> DQ.COMPLETENESS
  2 10× kWh spike                           -> DQ.UNIT_SCALE
  3 MWh entered where kWh expected          -> DQ.UNIT_SCALE
  4 duplicate bill uploaded twice           -> DQ.DUPLICATE_EVIDENCE
  5 diesel with zero DG run-hours           -> DQ.DIESEL_DG_HOURS
  6 factor set changed mid-year (1 Oct)     -> DQ.FACTOR_DRIFT
  7 restatement of a locked month           -> DQ.RESTATEMENT
  8 supplier answer contradicts site audit  -> DQ.SUPPLIER_CONTRADICTION
  9 manhours missing for one month          -> DQ.DENOMINATOR_MISSING (LTIFR "cannot be computed")
 10 low-confidence AI-extracted bill field  -> DQ.AI_LOW_CONFIDENCE
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import json
import math
import os
import random
import sys
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4
from urllib.parse import urlparse

from sqlalchemy import delete, select, text

from app.core.config import get_settings
from app.core.db import AsyncSessionLocal
from app.core.security import hash_password
from app.esg import models as M
from app.esg.access import audit, fy_of
from app.esg.calc import run_calculation
from app.esg.catalog import FACTOR_SET_CODE, METRIC_BY_CODE, factor_rows
from app.esg.dq import run_dq
from app.esg.restate import carry_out
from app.esg.rbac import ensure_rbac
from app.esg.sync import sync_safety
from app.models.benefit import EsgBenefit
from app.models.plant import Plant
from app.models.safety import SafetyReturn
from app.models.user import User, UserRole

PARTITION = "KAVERI"
COMPANY = "Kaveri Threadworks Ltd"
CIN = "L14101KA2009PLC099901"  # fictional, DEMO
PASSWORD = "demo123"
UTC = timezone.utc
START = date(2023, 4, 1)

KA_TOWNS = ["Arkavathi Pete", "Tungabhadra Halli", "Malaprabha Nagar", "Sharavathi Kere", "Netravathi Pura",
            "Kabini Halli", "Hemavathi Pete", "Yagachi Nagar", "Suvarna Halli", "Shimsha Pura"]
TN_TOWNS = ["Vaigai Puram", "Amaravathi Nagar", "Bhavani Kottai", "Noyyal Palayam", "Siruvani Nagar", "Kollidam Pettai"]
FIRST = ["Lakshmi", "Suresh", "Meera", "Arvind", "Kavya", "Ravi", "Divya", "Prakash", "Anitha", "Manoj", "Shruthi", "Ganesh",
         "Pooja", "Vinod", "Rekha", "Harish", "Nandita", "Kiran", "Sowmya", "Rajesh", "Bhavana", "Deepa", "Mohan", "Asha",
         "Karthik", "Revathi", "Sanjay", "Usha", "Naveen", "Priya", "Girish", "Latha", "Arun", "Vidya", "Ramesh", "Geetha"]
LAST = ["Narayan", "Gowda", "Iyer", "Rao", "Shetty", "Murthy", "Pillai", "Hegde", "Kumar", "Raman", "Naik", "Menon",
        "Prasad", "Bhat", "Reddy", "Krishnan", "Acharya", "Swamy"]
SYL = ["tar", "vi", "mo", "lan", "ke", "su", "ra", "dhi", "na", "vel", "ko", "rin", "sha", "pu", "ma", "ti", "ga", "lo"]


def first_of(d: date, k: int) -> date:
    y, m = divmod(d.year * 12 + d.month - 1 + k, 12)
    return date(y, m + 1, 1)


class Gen:
    def __init__(self, n_sites: int, n_months: int, seed: int, data_dir: str):
        self.rng = random.Random(seed)
        self.n_sites, self.n_months, self.seed = n_sites, n_months, seed
        self.months = [first_of(START, i) for i in range(n_months)]
        self.data_dir = data_dir
        self.evidence_dir = os.environ.get("ESG_EVIDENCE_DIR") or os.path.join(data_dir, "evidence")
        os.makedirs(self.evidence_dir, exist_ok=True)
        os.makedirs(os.path.join(data_dir, "demo-uploads"), exist_ok=True)
        self.ai_fixtures: dict[str, dict] = {}
        self.now = datetime.now(UTC)

    # ── helpers ──
    def name(self) -> str:
        return f"{self.rng.choice(FIRST)} {self.rng.choice(LAST)}"

    def coname(self, suffix: str) -> str:
        w = "".join(self.rng.choice(SYL) for _ in range(self.rng.choice([2, 3])))
        return f"{w.capitalize()} {suffix}"

    @property
    def last(self) -> date:
        return self.months[-1]

    @property
    def review_month(self) -> date:  # the month in IN_REVIEW with injected defects (Apr 2026 by default)
        return self.months[-3]

    @property
    def entry_month(self) -> date:  # F1 month (May 2026)
        return self.months[-2]


async def reset(db) -> None:
    plant_ids = [p for (p,) in (await db.execute(select(Plant.id).where(Plant.code.like("KTW-%")))).all()]
    user_ids = [u for (u,) in (await db.execute(select(User.id).where(
        (User.email.like("%@kaveri.demo")) | (User.email.like("%@northgate-assurance.demo"))))).all()]
    # child tables without a partition column first (FKs point at their parents)
    P = {"p": PARTITION}
    await db.execute(text('DELETE FROM "EsgEvidenceLink" WHERE "evidenceId" IN (SELECT id FROM "EsgEvidence" WHERE partition = :p)'), P)
    await db.execute(text('DELETE FROM "EsgEvidenceAccess" WHERE "evidenceId" IN (SELECT id FROM "EsgEvidence" WHERE partition = :p)'), P)
    await db.execute(text('DELETE FROM "EmissionFactor" WHERE "setId" IN (SELECT id FROM "EmissionFactorSet" WHERE partition = :p)'), P)
    await db.execute(text('DELETE FROM "EsgCalcResult" WHERE "runId" IN (SELECT id FROM "EsgCalculationRun" WHERE partition = :p)'), P)
    await db.execute(text('DELETE FROM "SupplierResponse" WHERE "questionnaireId" IN (SELECT id FROM "SupplierQuestionnaire" WHERE partition = :p)'), P)
    await db.execute(text('DELETE FROM "StakeholderSurveyResponse" WHERE "assessmentId" IN (SELECT id FROM "MaterialityAssessment" WHERE partition = :p)'), P)
    await db.execute(text('DELETE FROM "PeerMetric" WHERE "peerId" IN (SELECT id FROM "PeerCompany" WHERE partition = :p)'), P)
    await db.execute(text('DELETE FROM "LegacyImportRow" WHERE "batchId" IN (SELECT id FROM "LegacyImportBatch" WHERE partition = :p)'), P)
    order = ["EsgObjective", "EsgMission", "EsgActivityRecord", "EsgReportingPeriod"]
    tables = sorted(M.ESG_TABLES, key=lambda t: order.index(t.__tablename__) if t.__tablename__ in order else -1)
    for t in tables:
        col = getattr(t, "partition", None)
        if col is not None:
            await db.execute(delete(t).where(col == PARTITION))
    await db.execute(delete(M.EsgEvidenceAccess).where(M.EsgEvidenceAccess.userId.in_(user_ids)))
    await db.execute(delete(M.EsgUserSite).where(M.EsgUserSite.userId.in_(user_ids)))
    if plant_ids:
        await db.execute(delete(EsgBenefit).where(EsgBenefit.plantId.in_(plant_ids)))
        await db.execute(delete(SafetyReturn).where(SafetyReturn.plantId.in_(plant_ids)))
    if user_ids:
        await db.execute(delete(UserRole).where(UserRole.userId.in_(user_ids)))
        await db.execute(text('UPDATE "User" SET "plantId" = NULL WHERE id = ANY(:ids)'), {"ids": user_ids})
        await db.execute(delete(User).where(User.id.in_(user_ids)))
    if plant_ids:
        await db.execute(delete(Plant).where(Plant.id.in_(plant_ids)))
    await db.flush()


def bill_pdf(site_code: str, consumer: str, month: date, kwh: float, kva: float, amount: float) -> bytes:
    from fpdf import FPDF

    end = first_of(month, 1) - timedelta(days=1)
    pdf = FPDF(format="A4")
    pdf.set_creation_date(datetime(2026, 7, 1, tzinfo=UTC))
    pdf.add_page()
    pdf.set_font("Helvetica", "B", 15)
    pdf.cell(0, 10, "ELECTRICITY SUPPLY BILL - HT INDUSTRIAL (SYNTHETIC DEMO)", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 10)
    pdf.cell(0, 6, "Generic layout for demonstration only - no utility name or logo.", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(4)
    pdf.set_font("Helvetica", "", 12)
    rows = [
        ("Consumer No", consumer),
        ("Premises", f"Kaveri Threadworks Ltd - site {site_code}"),
        ("Billing period", f"{month:%d-%b-%Y} to {end:%d-%b-%Y}"),
        ("Units consumed (kWh)", f"{kwh:,.0f}"),
        ("Recorded demand (kVA)", f"{kva:,.0f}"),
        ("Amount payable (INR)", f"{amount:,.2f}"),
    ]
    for k, v in rows:
        pdf.cell(70, 9, k + ":", border=1)
        pdf.cell(0, 9, v, border=1, new_x="LMARGIN", new_y="NEXT")
    return bytes(pdf.output())


async def main(args) -> None:
    data_dir = os.environ.get("ESG_DATA_DIR") or os.path.abspath(os.path.join(os.path.dirname(__file__), "out"))
    os.environ.setdefault("ESG_DATA_DIR", data_dir)
    g = Gen(args.sites, args.months, args.seed, data_dir)
    rng = g.rng
    async with AsyncSessionLocal() as db:
        if args.reset:
            await reset(db)
            await db.commit()
        exists = (await db.execute(select(M.EsgTenantSetting).where(M.EsgTenantSetting.partition == PARTITION))).scalar_one_or_none()
        if exists:
            print("Kaveri partition already exists — run with --reset to regenerate.")
            return
        roles = await ensure_rbac(db)
        db.add(M.EsgTenantSetting(partition=PARTITION, companyName=COMPANY, cin=CIN, aiEnabled=True, aiProvider="mock",
                                  defaultLocale="en", settingsJson={"demo": True, "seed": args.seed}))

        # ── sites ──
        sites = []
        towns = (KA_TOWNS + TN_TOWNS)
        for i in range(g.n_sites):
            n = i + 1
            town = towns[i % len(towns)]
            state = "Karnataka" if town in KA_TOWNS else "Tamil Nadu"
            sites.append(dict(code=f"KTW-S{n:02d}", name=f"Kaveri Threadworks — Unit {n:02d} ({town})", town=town, state=state,
                              type="MANUFACTURING", hc=rng.randint(980, 1420),
                              solar=n in (1, 2, 8, 12), ppa=n in (3, 10), fo=n in (4, 11), zld=n == 4,
                              png=n in (4, 6, 9, 13), etp=n in (4, 11, 13)))
        sites.append(dict(code="KTW-CO", name="Kaveri Threadworks — Corporate Office (Arkavathi Pete)", town="Arkavathi Pete",
                          state="Karnataka", type="OFFICE", hc=420, solar=False, ppa=False, fo=False, zld=False, png=False, etp=False))
        sites.append(dict(code="KTW-WH1", name="Kaveri Threadworks — Warehouse (Hosa Halli Logistics Park)", town="Hosa Halli",
                          state="Karnataka", type="WAREHOUSE", hc=160, solar=False, ppa=False, fo=False, zld=False, png=False, etp=False))
        sites.append(dict(code="KTW-WH2", name="Kaveri Threadworks — Warehouse (Kongu Nagar Depot)", town="Kongu Nagar",
                          state="Tamil Nadu", type="WAREHOUSE", hc=140, solar=False, ppa=False, fo=False, zld=False, png=False, etp=False))
        for s in sites:
            p = Plant(code=s["code"], name=s["name"], location=s["town"], state=s["state"], unitType="Garments / Textile")
            db.add(p)
            await db.flush()
            s["id"] = p.id
            db.add(M.EsgSiteProfile(plantId=p.id, partition=PARTITION, siteType=s["type"], town=s["town"], state=s["state"],
                                    latitude=round(rng.uniform(10.5, 15.5), 4), longitude=round(rng.uniform(76.0, 79.5), 4),
                                    hasZld=s["zld"], hasRooftopSolar=s["solar"], hasGreenPpa=s["ppa"], usesFurnaceOil=s["fo"],
                                    headcount=s["hc"]))
        by_code = {s["code"]: s for s in sites}
        mfg = [s for s in sites if s["type"] == "MANUFACTURING"]
        co = by_code["KTW-CO"]

        # ── users ──
        users: dict[str, User] = {}

        async def mk_user(key: str, email: str, name: str, role: str, plant: dict, site_scope: list[dict], designation: str):
            u = User(email=email, name=name, passwordHash=hash_password(PASSWORD), role=role, plantId=plant["id"],
                     designation=designation, department="ESG")
            db.add(u)
            await db.flush()
            db.add(UserRole(userId=u.id, roleId=roles[role].id))
            for s in site_scope:
                db.add(M.EsgUserSite(userId=u.id, plantId=s["id"], esgRole=role))
            users[key] = u
            return u

        await mk_user("admin", "esg.admin@kaveri.demo", "Arvind Rao", "ESG_ADMIN", co, [], "ESG Systems Administrator")
        await mk_user("lead", "sustainability.lead@kaveri.demo", "Meera Iyer", "ESG_SUSTAINABILITY_LEAD", co, [], "Head — Sustainability")
        await mk_user("exec", "cfo@kaveri.demo", "Prakash Menon", "ESG_EXECUTIVE", co, sites, "Chief Financial Officer")
        await mk_user("hr", "hr.owner@kaveri.demo", "Revathi Krishnan", "ESG_FUNCTION_OWNER", co, [co], "HR Data Owner")
        await mk_user("fin", "finance.owner@kaveri.demo", "Girish Bhat", "ESG_FUNCTION_OWNER", co, [co], "Finance Data Owner")
        await mk_user("proc", "procurement.owner@kaveri.demo", "Usha Prasad", "ESG_PROCUREMENT_OWNER", co, [co], "Procurement Data Owner")
        await mk_user("planthead", "planthead.s01@kaveri.demo", "Ganesh Murthy", "ESG_EXECUTIVE", by_code["KTW-S01"], [by_code["KTW-S01"]], "Plant Head — Unit 01")
        await mk_user("assessor", "assessor@northgate-assurance.demo", "Nandita Acharya", "ESG_ASSESSOR", co, [], "Assurance Manager (external)")
        for s in sites:
            sc = s["code"].split("-")[1].lower()
            mname = "Lakshmi Narayan" if sc == "s01" else g.name()
            cname = "Suresh Gowda" if sc == "s01" else g.name()
            await mk_user(f"maker_{sc}", f"contributor.{sc}@kaveri.demo", mname, "ESG_PLANT_CONTRIBUTOR", s, [s], f"ESG Data Contributor — {s['code']}")
            await mk_user(f"checker_{sc}", f"checker.{sc}@kaveri.demo", cname, "ESG_PLANT_CHECKER", s, [s], f"ESG Data Checker — {s['code']}")
        system = users["admin"]

        # ── periods ──
        periods: dict[date, M.EsgReportingPeriod] = {}
        for m in g.months:
            if m < g.review_month:
                st = M.PERIOD_LOCKED
            elif m == g.review_month:
                st = M.PERIOD_IN_REVIEW
            else:
                st = M.PERIOD_OPEN
            p = M.EsgReportingPeriod(partition=PARTITION, fy=fy_of(m), periodMonth=m, status=st,
                                     lockedAt=g.now if st == M.PERIOD_LOCKED else None, lockedById=users["lead"].id if st == M.PERIOD_LOCKED else None)
            db.add(p)
            periods[m] = p
        await db.flush()

        # ── factor sets: v1 from start, v2 from 1 Oct of the last complete FY (defect #6) ──
        fy_last_complete = date(g.review_month.year - 1 if g.review_month.month >= 4 else g.review_month.year - 2, 4, 1)
        switch = date(fy_last_complete.year, 10, 1)
        v1 = M.EmissionFactorSet(partition=PARTITION, code=FACTOR_SET_CODE, version=1, name="India generic set v1", source="Generic demo set",
                                 effectiveFrom=START, effectiveTo=switch, status=M.FACTOR_PUBLISHED, publishedById=users["lead"].id, publishedAt=g.now,
                                 notes="Generic demo values in realistic ranges — verify against current CEA / IPCC publications before filing.")
        v2 = M.EmissionFactorSet(partition=PARTITION, code=FACTOR_SET_CODE, version=2, name="India generic set v2 (grid factor update)",
                                 source="Generic demo set", effectiveFrom=switch, status=M.FACTOR_PUBLISHED, publishedById=users["lead"].id,
                                 publishedAt=g.now, supersedesId=None, notes="Mid-year update of the grid and diesel factors effective 1 Oct.")
        db.add_all([v1, v2])
        await db.flush()
        for fs, ver in ((v1, 1), (v2, 2)):
            for row in factor_rows(ver):
                db.add(M.EmissionFactor(setId=fs.id, **row))
        v2.supersedesId = v1.id

        # ── activity records ──
        records: list[M.EsgActivityRecord] = []
        values: dict[tuple[str, date, str], float] = {}

        def season(m: date, amp: float) -> float:
            return 1 + amp * math.sin((m.month - 4) / 12 * 2 * math.pi)

        def growth(m: date) -> float:
            return 1.03 ** ((m - START).days / 365)

        def plant_metrics(s: dict) -> list[str]:
            if s["type"] == "MANUFACTURING":
                ms = ["PRODUCTION_PIECES", "ELEC_GRID_KWH", "DG_DIESEL_L", "DG_RUN_HOURS", "LPG_KG", "WATER_BOREWELL_KL",
                      "WATER_MUNICIPAL_KL", "WATER_TANKER_KL", "WATER_DISCHARGE_KL", "WASTE_FABRIC_T", "WASTE_PACKAGING_T"]
                if s["solar"]:
                    ms.append("ELEC_SOLAR_KWH")
                if s["ppa"]:
                    ms.append("ELEC_PPA_KWH")
                if s["fo"]:
                    ms.append("FURNACE_OIL_L")
                if s["png"]:
                    ms.append("PNG_SCM")
                if s["zld"]:
                    ms.append("WATER_ZLD_RECOVERED_KL")
                if s["etp"]:
                    ms.append("WASTE_ETP_SLUDGE_T")
                return ms
            if s["type"] == "OFFICE":
                return ["ELEC_GRID_KWH", "DG_DIESEL_L", "DG_RUN_HOURS", "WATER_MUNICIPAL_KL", "WATER_DISCHARGE_KL"]
            return ["ELEC_GRID_KWH", "DG_DIESEL_L", "DG_RUN_HOURS", "WATER_MUNICIPAL_KL", "WATER_DISCHARGE_KL", "WASTE_PACKAGING_T"]

        shadow: dict[tuple[str, date, str], float] = {}

        def dep(s: dict, m: date, metric: str) -> float:
            """Value a derived metric depends on: the recorded one, else a consistent synthetic one."""
            key = (s["id"], m, metric)
            if key in values:
                return values[key]
            if key not in shadow:
                shadow[key] = synth(s, m, metric)
            return shadow[key]

        def synth(s: dict, m: date, metric: str) -> float:
            hc, r = s["hc"], rng.uniform(0.94, 1.06)
            monsoon = m.month in (6, 7, 8, 9)
            summer = m.month in (3, 4, 5)
            k = {"MANUFACTURING": 1.0, "OFFICE": 0.18, "WAREHOUSE": 0.12}[s["type"]]
            if metric == "ELEC_GRID_KWH":
                base = hc * 300 * k * season(m, 0.07) * growth(m)
                if s["ppa"]:
                    base *= 0.55
                if s["solar"]:
                    base *= 0.88
                return round(base * r)
            if metric == "ELEC_SOLAR_KWH":
                return round(48000 * season(m, -0.18) * r)
            if metric == "ELEC_PPA_KWH":
                return round(hc * 300 * 0.45 * growth(m) * r)
            if metric == "DG_DIESEL_L":
                return round((3200 if s["type"] == "MANUFACTURING" else 420) * (1.35 if monsoon else 1.0) * r)
            if metric == "DG_RUN_HOURS":
                return round(dep(s, m, "DG_DIESEL_L") / rng.uniform(16, 20), 1)
            if metric == "LPG_KG":
                return round(hc * 1.05 * r)
            if metric == "PNG_SCM":
                return round(15500 * r * growth(m))
            if metric == "FURNACE_OIL_L":
                return round(8200 * r)
            if metric == "WATER_BOREWELL_KL":
                return round(hc * 1.25 * (0.8 if monsoon else 1.0) * r)
            if metric == "WATER_MUNICIPAL_KL":
                return round(hc * 0.55 * k / max(k, 0.0001) ** 0 * (1 if s["type"] == "MANUFACTURING" else 0.35) * r)
            if metric == "WATER_TANKER_KL":
                return round(hc * (0.35 if summer else 0.04) * r)
            if metric == "WATER_RAINWATER_KL":
                return round(hc * 0.3 * r) if monsoon else 0.0
            if metric == "WATER_DISCHARGE_KL":
                if s["zld"]:
                    return 0.0
                wd = sum(values.get((s["id"], m, x), 0) for x in ("WATER_BOREWELL_KL", "WATER_MUNICIPAL_KL", "WATER_TANKER_KL", "WATER_RAINWATER_KL"))
                return round(wd * rng.uniform(0.70, 0.80))
            if metric == "WATER_ZLD_RECOVERED_KL":
                wd = sum(values.get((s["id"], m, x), 0) for x in ("WATER_BOREWELL_KL", "WATER_MUNICIPAL_KL", "WATER_TANKER_KL"))
                return round(wd * 0.62)
            if metric == "PRODUCTION_PIECES":
                return round(hc * 440 * season(m, 0.05) * growth(m) * r)
            if metric == "WASTE_FABRIC_T":
                return round(dep(s, m, "PRODUCTION_PIECES") * 0.000018 * r, 2)
            if metric == "WASTE_PACKAGING_T":
                return round((2.6 if s["type"] == "MANUFACTURING" else 1.1) * r, 2)
            if metric == "WASTE_ETP_SLUDGE_T":
                return round(4.2 * r, 2)
            if metric == "WASTE_EWASTE_T":
                return round(0.12 * r, 3)
            if metric == "WASTE_HAZARDOUS_T":
                return round(0.55 * r, 2)
            raise KeyError(metric)

        def add_rec(s, m, metric, value, *, status=M.REC_APPROVED, source="METER", maker=None, checker=None, unit=None,
                    ai=None, comment=None, task=None):
            meta = METRIC_BY_CODE[metric]
            canon = meta["unit"]
            u = unit or canon
            norm = value
            note = None
            if u != canon:
                from app.esg.units import to_canonical

                c = to_canonical(value, u, canon)
                norm, note = c.value, c.note
            sc = s["code"].split("-")[1].lower()
            mk = maker or users.get(f"maker_{sc}", system)
            ck = checker if checker is not None else (users.get(f"checker_{sc}", users["lead"]) if status == M.REC_APPROVED else None)
            r = M.EsgActivityRecord(
                id=uuid4().hex,  # assigned now: tasks point at it before the flush
                partition=PARTITION, plantId=s["id"], periodId=periods[m].id, periodMonth=m, metricCode=metric, value=value,
                unit=u, normalisedValue=norm, normalisedUnit=canon, conversionNote=note, sourceType=source,
                sourceRef=None, makerId=mk.id, checkerId=ck.id if ck else None, status=status,
                aiAssisted=ai is not None, aiFieldsJson=ai, comment=comment, taskId=task, isCurrent=True,
                createdAt=g.now, submittedAt=g.now, reviewedAt=g.now if status == M.REC_APPROVED else None,
            )
            db.add(r)
            records.append(r)
            values[(s["id"], m, metric)] = norm
            return r

        def source_of(metric: str) -> str:
            if metric in ("ELEC_GRID_KWH", "ELEC_PPA_KWH", "WATER_MUNICIPAL_KL", "WATER_TANKER_KL", "LPG_KG", "PNG_SCM", "FURNACE_OIL_L", "DG_DIESEL_L"):
                return "BILL"
            if metric.startswith("WASTE_") and metric not in ("WASTE_FABRIC_T", "WASTE_PACKAGING_T"):
                return "IMPORT"
            return "METER"

        hist_months = [m for m in g.months if m < g.review_month]
        for s in sites:
            for m in hist_months:
                for metric in plant_metrics(s):
                    add_rec(s, m, metric, synth(s, m, metric), source=source_of(metric))
                if s["type"] == "MANUFACTURING":
                    if m.month in (6, 7, 8, 9) and int(s["code"][-2:]) % 3 == 0:
                        add_rec(s, m, "WATER_RAINWATER_KL", synth(s, m, "WATER_RAINWATER_KL"))
                    for metric in ("WASTE_HAZARDOUS_T",):
                        add_rec(s, m, metric, synth(s, m, metric), source="IMPORT")
                    if m.month in (6, 12):
                        add_rec(s, m, "WASTE_EWASTE_T", synth(s, m, "WASTE_EWASTE_T"), source="IMPORT")
                    gen_t = sum(values.get((s["id"], m, x), 0) for x in ("WASTE_FABRIC_T", "WASTE_PACKAGING_T", "WASTE_ETP_SLUDGE_T", "WASTE_HAZARDOUS_T", "WASTE_EWASTE_T"))
                    add_rec(s, m, "WASTE_RECYCLED_T", round((values[(s["id"], m, "WASTE_FABRIC_T")] + values[(s["id"], m, "WASTE_PACKAGING_T")]) * 0.86, 2), source="IMPORT")
                    if s["etp"]:
                        add_rec(s, m, "WASTE_COPROCESSED_T", values[(s["id"], m, "WASTE_ETP_SLUDGE_T")], source="IMPORT")
                    add_rec(s, m, "WASTE_LANDFILL_T", round(gen_t * 0.06, 2), source="IMPORT")
                    add_rec(s, m, "WASTE_INCINERATED_T", round(values[(s["id"], m, "WASTE_HAZARDOUS_T")] * 0.4, 2), source="IMPORT")
                    if m.month in (5, 11) and int(s["code"][-2:]) % 4 == 1:
                        add_rec(s, m, "REFRIGERANT_KG", round(rng.uniform(4, 14), 1), source="MANUAL")
                    add_rec(s, m, "TRAINING_HOURS_H", round(s["hc"] * rng.uniform(0.9, 1.4)), source="MANUAL", maker=users["hr"])
                    add_rec(s, m, "PERM_DISABILITY_COUNT", 1.0 if (s["code"] == "KTW-S07" and m == date(2024, 9, 1)) else 0.0, source="MANUAL")
                    add_rec(s, m, "NEAR_MISS_COUNT", float(rng.randint(6, 22)), source="MANUAL")
            # EPR plastic at the corporate office
        for m in hist_months:
            add_rec(co, m, "EPR_PLASTIC_T", round(11.5 * season(m, 0.05) * rng.uniform(0.95, 1.05), 2), source="IMPORT", maker=users["proc"])

        # corporate finance / HR / scope 3 — quarterly revenue and annual (March) data
        fys = sorted({fy_of(m) for m in g.months})
        for m in g.months:
            if m.month in (6, 9, 12, 3) and m < g.entry_month:
                y = int(fy_of(m).split()[1][:4]) - 2023
                add_rec(co, m, "REVENUE_INR", round(1.21e10 * (1.08 ** y) * season(m, 0.06) * rng.uniform(0.97, 1.03), -5),
                        source="IMPORT", maker=users["fin"], checker=users["lead"])
        for m in g.months:
            if m.month != 3 or m >= g.review_month:
                continue
            y = int(fy_of(m).split()[1][:4]) - 2023
            gr = 1.05 ** y
            total_hc = sum(s["hc"] for s in sites)
            hcv = {
                "HC_EMP_PERM_M": round(total_hc * 0.055), "HC_EMP_PERM_F": round(total_hc * 0.035),
                "HC_WRK_PERM_M": round(total_hc * 0.095), "HC_WRK_PERM_F": round(total_hc * 0.555),
                "HC_WRK_CONTRACT_M": round(total_hc * 0.040), "HC_WRK_CONTRACT_F": round(total_hc * 0.220),
            }
            tot = sum(hcv.values())
            annual = dict(hcv)
            annual.update({
                "HC_AGE_U30": round(tot * 0.46), "HC_AGE_30_50": round(tot * 0.44), "HC_AGE_O50": tot - round(tot * 0.46) - round(tot * 0.44),
                "WAGES_TOTAL_INR": round(5.2e9 * gr, -5), "WAGES_FEMALE_INR": round(5.2e9 * gr * 0.67, -5),
                "WAGES_SMALL_TOWN_INR": round(5.2e9 * gr * 0.72, -5), "WELLBEING_SPEND_INR": round(1.7e8 * gr, -5),
                "LEAVERS_PERM": round(tot * 0.19), "POSH_COMPLAINTS": float(6 + y), "POSH_UPHELD": float(2 + (y % 2)),
                "GRIEVANCES_FILED": float(140 + 6 * y), "GRIEVANCES_RESOLVED": float(132 + 6 * y),
                "PURCHASES_TOTAL_INR": round(2.6e10 * gr, -5), "PURCHASES_MSME_INR": round(2.6e10 * gr * (0.33 + 0.01 * y), -5),
                "PURCHASES_INDIA_INR": round(2.6e10 * gr * 0.88, -5), "PURCHASES_TRADING_INR": round(2.6e10 * gr * 0.12, -5),
                "PURCHASES_TOP10_TRADING_INR": round(2.6e10 * gr * 0.12 * 0.61, -5), "TRADING_HOUSES_COUNT": float(46 + y),
                "SALES_DEALERS_INR": round(4.9e10 * gr * 0.70, -5), "SALES_TOP10_DEALERS_INR": round(4.9e10 * gr * 0.70 * 0.22, -5),
                "DEALERS_COUNT": float(1420 + 40 * y), "RPT_PURCHASES_INR": round(2.6e10 * gr * 0.03, -5),
                "RPT_SALES_INR": round(4.9e10 * gr * 0.015, -5), "ACCOUNTS_PAYABLE_INR": round(3.8e9 * gr, -5),
                "COGS_PROCURED_INR": round(2.5e10 * gr, -5), "DATA_BREACHES_COUNT": 0.0,
                "S3_C1_FABRIC_INR": round(1.1e10 * gr, -5), "S3_C1_YARN_INR": round(5.2e9 * gr, -5),
                "S3_C1_ELASTIC_INR": round(2.6e9 * gr, -5), "S3_C1_PACKAGING_INR": round(1.8e9 * gr, -5),
                "S3_C4_TKM": round(9.5e7 * gr), "S3_C6_AIR_PKM": round(2.4e6 * gr), "S3_C6_RAIL_PKM": round(1.1e6 * gr),
                "S3_C7_COMMUTE_PKM": round(4.5e7 * gr), "S3_C9_TKM": round(6.0e7 * gr), "S3_C12_PRODUCT_T": round(9000 * gr),
            })
            for metric, v in annual.items():
                owner = {"HR": users["hr"], "FINANCE": users["fin"], "PROCUREMENT": users["proc"]}.get(METRIC_BY_CODE[metric]["ownerFunction"], users["fin"])
                add_rec(co, m, metric, float(v), source="IMPORT", maker=owner, checker=users["lead"])
        await db.flush()

        # ── open months: tasks + records + defects ──
        open_months = [m for m in g.months if m >= g.review_month]
        task_rows: dict[tuple[str, date, str], M.EsgDataTask] = {}
        for s in sites:
            sc = s["code"].split("-")[1].lower()
            for m in open_months:
                for metric in plant_metrics(s):
                    t = M.EsgDataTask(partition=PARTITION, plantId=s["id"], periodId=periods[m].id, periodMonth=m, metricCode=metric,
                                      assigneeId=users[f"maker_{sc}"].id, checkerId=users[f"checker_{sc}"].id,
                                      dueDate=first_of(m, 1) + timedelta(days=6), status=M.TASK_OPEN)
                    db.add(t)
                    task_rows[(s["id"], m, metric)] = t
        await db.flush()

        rm = g.review_month
        s01, s02, s03, s05, s06, s07, s09 = (by_code.get(f"KTW-S{n:02d}") for n in (1, 2, 3, 5, 6, 7, 9))

        def complete(s, m, metric, value=None, *, status=M.REC_APPROVED, unit=None, ai=None, comment=None):
            t = task_rows[(s["id"], m, metric)]
            v = synth(s, m, metric) if value is None else value
            r = add_rec(s, m, metric, v, status=status, source=source_of(metric), unit=unit, ai=ai, comment=comment, task=t.id)
            t.status = M.TASK_APPROVED if status == M.REC_APPROVED else M.TASK_SUBMITTED
            t.currentRecordId = r.id
            return r

        evidence_rows: list[M.EsgEvidence] = []

        def store_evidence(content: bytes, name: str, plant: dict, by: User, method: str = "UPLOAD", ai=None) -> M.EsgEvidence:
            sha = hashlib.sha256(content).hexdigest()
            key = f"{PARTITION}/{sha[:2]}/{sha}.pdf"
            path = os.path.join(g.evidence_dir, key)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as fh:
                fh.write(content)
            e = M.EsgEvidence(partition=PARTITION, plantId=plant["id"], storageKey=key, sha256=sha, sizeBytes=len(content),
                              mimeType="application/pdf", originalName=name, captureMethod=method, capturedById=by.id,
                              capturedAt=g.now, aiExtractionJson=ai, aiAssisted=ai is not None)
            db.add(e)
            evidence_rows.append(e)
            return e

        # review month (Apr): everything approved except the injected defects
        for s in sites:
            for metric in plant_metrics(s):
                if s is s03 and metric == "WATER_BOREWELL_KL":
                    continue  # defect 1: missing water-meter month
                if s is s05 and metric == "ELEC_GRID_KWH":
                    v = synth(s, rm, metric) * 10  # defect 2: 10× spike
                    complete(s, rm, metric, round(v), status=M.REC_SUBMITTED, comment="Meter reading from the main panel.")
                    continue
                if s is s07 and metric == "ELEC_GRID_KWH":
                    v = round(synth(s, rm, metric) / 1000, 1)  # defect 3: MWh value keyed as kWh
                    complete(s, rm, metric, v, status=M.REC_SUBMITTED, comment="From the HT bill summary page.")
                    continue
                if s is s09 and metric == "DG_RUN_HOURS":
                    complete(s, rm, metric, 0.0, status=M.REC_SUBMITTED)  # defect 5: diesel with zero DG hours
                    continue
                complete(s, rm, metric)
            if s["type"] == "MANUFACTURING":
                for metric in ("WASTE_RECYCLED_T", "WASTE_LANDFILL_T", "WASTE_HAZARDOUS_T"):
                    base = values[(s["id"], rm, "WASTE_FABRIC_T")] + values[(s["id"], rm, "WASTE_PACKAGING_T")]
                    v = {"WASTE_RECYCLED_T": round(base * 0.86, 2), "WASTE_LANDFILL_T": round(base * 0.07, 2), "WASTE_HAZARDOUS_T": synth(s, rm, "WASTE_HAZARDOUS_T")}[metric]
                    add_rec(s, rm, metric, v, source="IMPORT")
                add_rec(s, rm, "PERM_DISABILITY_COUNT", 0.0, source="MANUAL")
                add_rec(s, rm, "TRAINING_HOURS_H", round(s["hc"] * rng.uniform(0.9, 1.4)), source="MANUAL", maker=users["hr"])
        add_rec(co, rm, "EPR_PLASTIC_T", 11.8, source="IMPORT", maker=users["proc"])

        # bills: 3 sites × 12 months of history (evidence linked to grid records) + Apr bills
        bill_sites = [s01, s02, s03]
        consumer = {s["id"]: f"HT-{rng.randint(100000, 999999)}" for s in bill_sites}
        hist12 = [m for m in hist_months][-12:]
        for s in bill_sites:
            for m in hist12 + [rm]:
                kwh = values.get((s["id"], m, "ELEC_GRID_KWH"))
                if kwh is None:
                    continue
                content = bill_pdf(s["code"], consumer[s["id"]], m, kwh, round(kwh / 260), kwh * 8.65)
                ai = None
                if s is s01 and m == rm:
                    ai = {"provider": "mock", "fields": {
                        "consumerNo": {"value": consumer[s["id"]], "confidence": 0.94},
                        "billingPeriod": {"value": f"{m:%d-%b-%Y} to {first_of(m, 1) - timedelta(days=1):%d-%b-%Y}", "confidence": 0.58, "corrected": False},
                        "unitsKwh": {"value": kwh, "confidence": 0.91},
                        "amountInr": {"value": round(kwh * 8.65, 2), "confidence": 0.95}}}
                e = store_evidence(content, f"electricity-bill-{s['code']}-{m:%Y-%m}.pdf", s, users[f"maker_{s['code'][-3:].lower()}"], ai=ai)
                rec = next(r for r in reversed(records) if r.plantId == s["id"] and r.periodMonth == m and r.metricCode == "ELEC_GRID_KWH")
                await db.flush()
                rec.evidenceIds = [e.id]
                rec.sourceRef = f"Bill {consumer[s['id']]} {m:%b %Y}"
                if ai:
                    rec.aiAssisted, rec.aiFieldsJson = True, ai  # defect 10: low-confidence field never corrected
                db.add(M.EsgEvidenceLink(evidenceId=e.id, recordId=rec.id))
                if s is s02 and m == rm:
                    # defect 4: the same bill uploaded a second time against the municipal-water submission
                    e2 = store_evidence(content, f"electricity-bill-{s['code']}-{m:%Y-%m} (1).pdf", s, users["maker_s02"])
                    await db.flush()
                    e2.duplicateOfId = e.id
                    wr = next(r for r in reversed(records) if r.plantId == s["id"] and r.periodMonth == m and r.metricCode == "WATER_MUNICIPAL_KL")
                    wr.evidenceIds = [e2.id]
                    db.add(M.EsgEvidenceLink(evidenceId=e2.id, recordId=wr.id))
        await db.flush()

        # entry month (May): S01 has 3 of 12 done; other sites ~70% done
        em = g.entry_month
        for s in sites:
            ms = plant_metrics(s)
            if s is s01:
                complete(s, em, "ELEC_SOLAR_KWH", status=M.REC_SUBMITTED)
                complete(s, em, "LPG_KG")
                complete(s, em, "PRODUCTION_PIECES")
                continue
            for i, metric in enumerate(ms):
                if (i + int(s["code"][-1:] if s["code"][-1:].isdigit() else 0)) % 10 < 7 and metric not in ("WATER_DISCHARGE_KL",):
                    complete(s, em, metric, status=M.REC_APPROVED if i % 3 else M.REC_SUBMITTED)
        # the May bill for the F1 walkthrough (not uploaded yet)
        may_kwh = round(synth(s01, em, "ELEC_GRID_KWH"))
        content = bill_pdf(s01["code"], consumer[s01["id"]], em, may_kwh, round(may_kwh / 260), may_kwh * 8.65)
        demo_path = os.path.join(g.data_dir, "demo-uploads", f"electricity-bill-KTW-S01-{em:%Y-%m}.pdf")
        with open(demo_path, "wb") as fh:
            fh.write(content)
        sha = hashlib.sha256(content).hexdigest()
        g.ai_fixtures[sha] = {
            "consumerNo": {"value": consumer[s01["id"]], "confidence": 0.95},
            "billingPeriod": {"value": f"{em:%d-%b-%Y} to {first_of(em, 1) - timedelta(days=1):%d-%b-%Y}", "confidence": 0.55},
            "unitsKwh": {"value": float(may_kwh), "confidence": 0.92},
            "demandKva": {"value": float(round(may_kwh / 260)), "confidence": 0.88},
            "amountInr": {"value": round(may_kwh * 8.65, 2), "confidence": 0.96},
        }
        await db.flush()

        # ── safety: monthly returns (missing for S06 in the review month — defect 9) ──
        for s in mfg:
            for m in g.months:
                if m > g.review_month:
                    continue
                if s is s06 and m == rm:
                    continue
                emp = round(s["hc"] * 0.72 * 208 * rng.uniform(0.97, 1.03))
                con = round(s["hc"] * 0.28 * 208 * rng.uniform(0.95, 1.05))
                lti = 1 if rng.random() < 0.09 else 0
                mtc, rwc, lost = rng.choice([0, 0, 1, 1, 2]), rng.choice([0, 0, 0, 1]), lti * rng.randint(3, 18)
                db.add(SafetyReturn(plantId=s["id"], year=m.year, month=m.month, headcount=s["hc"], employeeHours=emp, contractorHours=con,
                                ltiCount=lti, mtcCount=mtc, rwcCount=rwc, facCount=rng.randint(2, 7), fatalityCount=0, lostDays=lost,
                                locked=m < rm))
        await db.flush()
        await sync_safety(db, PARTITION, system.id)

        # ── defect 7: a restated locked month ──
        rmonth = date(fy_last_complete.year, 8, 1)
        s04 = by_code["KTW-S04"]
        old = next(r for r in records if r.plantId == s04["id"] and r.periodMonth == rmonth and r.metricCode == "DG_DIESEL_L")
        new_v = round(old.normalisedValue * 1.18)
        restat = M.EsgRestatement(partition=PARTITION, periodId=old.periodId, periodMonth=rmonth, plantId=old.plantId, metricCode=old.metricCode,
                                  oldRecordId=old.id, newValue=new_v, newUnit="L",
                                  reason="A second diesel delivery invoice for the DG set was found after the month was locked.",
                                  requestedById=users["lead"].id, approverId=users["admin"].id, status="REQUESTED")
        db.add(restat)  # approved further down, once there is a calculation to restate
        await db.flush()
        restat_id, restat_approver = restat.id, users["admin"].id

        # ── value chain: 120 partners ──
        cats = [("FABRIC_MILL", "Fabric Mills Pvt Ltd", 35, "S3_C1_FABRIC_INR"), ("YARN", "Spinners Pvt Ltd", 20, "S3_C1_YARN_INR"),
                ("ELASTIC_TRIMS", "Elastics & Trims Pvt Ltd", 20, "S3_C1_ELASTIC_INR"), ("PACKAGING", "Packaging Pvt Ltd", 20, "S3_C1_PACKAGING_INR"),
                ("LOGISTICS", "Logistics Pvt Ltd", 25, None)]
        main_fy = fy_of(first_of(rm, -1))
        cat_total = {"S3_C1_FABRIC_INR": 1.1e10 * 1.05 ** 2, "S3_C1_YARN_INR": 5.2e9 * 1.05 ** 2, "S3_C1_ELASTIC_INR": 2.6e9 * 1.05 ** 2,
                     "S3_C1_PACKAGING_INR": 1.8e9 * 1.05 ** 2, None: 1.3e9}
        purchases = sum(cat_total.values())
        partners = []
        for cat, suffix, n, metric in cats:
            w = [1 / (k + 1) ** 1.15 for k in range(n)]
            ws = sum(w)
            for k in range(n):
                spend = round(cat_total[metric] * w[k] / ws, -3)
                partners.append(M.ValueChainPartner(
                    partition=PARTITION, code=f"VCP-{len(partners) + 1:03d}", name=g.coname(suffix), side="UPSTREAM", category=cat,
                    state=rng.choice(["Karnataka", "Tamil Nadu", "Maharashtra", "Gujarat", "Punjab"]), isMsme=rng.random() < 0.45,
                    fyLabel=main_fy, spendInr=spend, sharePct=round(spend * 100 / purchases, 3),
                    contactEmail=f"esg.contact{len(partners) + 1:03d}@supplier.demo"))
        partners.sort(key=lambda p: -p.spendInr)
        for i, p in enumerate(partners):
            p.isTwoPct = p.sharePct >= 2.0
            p.isTopTen = i < 10
            if i < 25:
                nc = i in (2, 7, 15)
                p.auditFindingSummary = {"auditRef": f"SA-{100 + i}", "auditDate": f"{date(2025, 11, 1 + i % 27):%d-%b-%Y}",
                                        "findings": ([{"area": "Wastewater", "result": "NC", "note": "ETP outlet COD above the consent limit in 2 of 4 samples."}] if nc else [])
                                        + [{"area": "Chemical storage", "result": "CONFORMS", "note": "Segregated, labelled, bunded."}]}
        db.add_all(partners)
        await db.flush()
        # questionnaires to the 2% / top-10 partners; 8 respond; partner #3 contradicts its audit (defect 8)
        flagged = [p for p in partners if p.isTwoPct or p.isTopTen]
        for i, p in enumerate(flagged):
            tok = f"demo-supplier-token-{i + 1:02d}"
            q = M.SupplierQuestionnaire(partition=PARTITION, partnerId=p.id, tokenHash=hashlib.sha256(tok.encode()).hexdigest(),
                                        tokenPrefix=tok[:16], sentById=users["proc"].id, dueDate=date(2026, 7, 31),
                                        expiresAt=g.now + timedelta(days=120),
                                        status="RESPONDED" if i < 8 else "SENT", respondedAt=g.now if i < 8 else None)
            db.add(q)
            await db.flush()
            if i < 8:
                contra = i == 2
                ans = {
                    "S1S2_TCO2E": (None, round(p.spendInr * 0.0062 / 1000, 1)),
                    "RENEWABLE_PCT": (None, float(rng.randint(5, 40))),
                    "WATER_KL": (None, float(rng.randint(40000, 180000))),
                    # only defect #8 contradicts its audit; other audited-NC suppliers answer consistently
                    "WASTEWATER_COMPLIANT": ("Yes — all samples within consent limits." if contra else
                                             ("No — one COD exceedance; corrective action under way." if any(f.get("result") == "NC" and f.get("area") == "Wastewater"
                                                 for f in (p.auditFindingSummary or {}).get("findings", [])) else "Yes"), None),
                    "MRSL_CONFORMANCE": ("Yes — current MRSL conformance declaration on file.", None),
                    "LTIFR": (None, round(rng.uniform(0.2, 1.4), 2)),
                    "WOMEN_PCT": (None, float(rng.randint(30, 82))),
                }
                for code, (a, num) in ans.items():
                    db.add(M.SupplierResponse(questionnaireId=q.id, questionCode=code, answer=a, numericValue=num,
                                              contradictsAudit=(contra and code == "WASTEWATER_COMPLIANT"),
                                              contradictionNote=("Site audit " + (p.auditFindingSummary or {}).get("auditRef", "")
                                                                 + " recorded an NC: ETP outlet COD above consent limit.") if (contra and code == "WASTEWATER_COMPLIANT") else None))
                if i in (0, 1, 4):
                    p.scope3EmissionsTco2e = round(p.spendInr * 0.0071 / 1000, 1)  # supplier-specific data replaces spend-based
                if p.isTopTen:
                    p.greenCreditNote = rng.choice(["Registered tree-plantation project under the Green Credit Programme (demo).",
                                                    "Water conservation activity registered for green credits (demo)."])

        # ── chemistry ──
        rsl = [("50-00-0", "Formaldehyde", "Aldehydes", 75, "mg/kg"), ("9016-45-9", "Nonylphenol ethoxylates (NPEO)", "Alkylphenol ethoxylates", 100, "mg/kg"),
               ("335-67-1", "Perfluorooctanoic acid (PFOA)", "PFAS", 0.025, "mg/kg"), ("92-87-5", "Benzidine", "Arylamines (azo dyes)", 20, "mg/kg"),
               ("95-53-4", "o-Toluidine", "Arylamines (azo dyes)", 20, "mg/kg"), ("101-77-9", "4,4'-Methylenedianiline", "Arylamines (azo dyes)", 20, "mg/kg"),
               ("79-01-6", "Trichloroethylene", "Chlorinated solvents", 5, "mg/kg"), ("127-18-4", "Tetrachloroethylene", "Chlorinated solvents", 5, "mg/kg"),
               ("71-43-2", "Benzene", "Solvents", 5, "mg/kg"), ("108-88-3", "Toluene", "Solvents", 10, "mg/kg"),
               ("117-81-7", "DEHP", "Phthalates", 1000, "mg/kg"), ("84-74-2", "Dibutyl phthalate", "Phthalates", 1000, "mg/kg"),
               ("7440-43-9", "Cadmium", "Heavy metals", 40, "mg/kg"), ("7439-92-1", "Lead", "Heavy metals", 90, "mg/kg"),
               ("18540-29-9", "Chromium (VI)", "Heavy metals", 3, "mg/kg"), ("7439-97-6", "Mercury", "Heavy metals", 0.5, "mg/kg"),
               ("87-86-5", "Pentachlorophenol", "Chlorophenols", 0.5, "mg/kg"), ("1763-23-1", "PFOS", "PFAS", 1, "µg/m²"),
               ("25154-52-3", "Nonylphenol", "Alkylphenols", 100, "mg/kg"), ("140-66-9", "4-tert-Octylphenol", "Alkylphenols", 10, "mg/kg"),
               ("56-35-9", "Tributyltin oxide", "Organotins", 0.5, "mg/kg"), ("95-50-1", "1,2-Dichlorobenzene", "Chlorobenzenes", 1, "mg/kg"),
               ("120-82-1", "1,2,4-Trichlorobenzene", "Chlorobenzenes", 1, "mg/kg"), ("91-20-3", "Naphthalene", "PAHs", 1, "mg/kg"),
               ("50-32-8", "Benzo[a]pyrene", "PAHs", 1, "mg/kg"), ("68-12-2", "Dimethylformamide", "Solvents", 500, "mg/kg"),
               ("127-19-5", "Dimethylacetamide", "Solvents", 500, "mg/kg"), ("872-50-4", "N-Methylpyrrolidone", "Solvents", 500, "mg/kg"),
               ("106-46-7", "1,4-Dichlorobenzene", "Chlorobenzenes", 1, "mg/kg"), ("60-09-3", "4-Aminoazobenzene", "Arylamines (azo dyes)", 20, "mg/kg"),
               ("2602-46-2", "Direct Blue 6", "Carcinogenic dyes", 50, "mg/kg"), ("1937-37-7", "Direct Black 38", "Carcinogenic dyes", 50, "mg/kg"),
               ("569-61-9", "Basic Red 9", "Carcinogenic dyes", 50, "mg/kg"), ("3761-53-3", "Acid Red 26", "Carcinogenic dyes", 50, "mg/kg"),
               ("1694-09-3", "Acid Violet 49", "Carcinogenic dyes", 50, "mg/kg"), ("75-01-4", "Vinyl chloride", "Monomers", 1, "mg/kg"),
               ("80-05-7", "Bisphenol A", "Bisphenols", 1, "mg/kg"), ("3864-99-1", "UV-327", "UV absorbers", 1000, "mg/kg"),
               ("85535-84-8", "Short-chain chlorinated paraffins", "Chlorinated paraffins", 1000, "mg/kg"), ("1309-64-4", "Antimony trioxide", "Heavy metals", 30, "mg/kg")]
        subs = {}
        for cas, nm, grp, lim, unit in rsl:
            lst = "MRSL" if grp in ("Chlorinated solvents", "Solvents", "Alkylphenol ethoxylates", "Alkylphenols", "PFAS", "Chlorobenzenes") else "RSL"
            r = M.EsgRestrictedSubstance(partition=PARTITION, listCode=lst, listVersion="Kaveri RSL/MRSL v3.1 (demo)", casNumber=cas,
                                         substance=nm, substanceGroup=grp, limitValue=lim, limitUnit=unit)
            db.add(r)
            subs[cas] = r
        safe_cas = ["7732-18-5", "1310-73-2", "7647-14-5", "144-55-8", "64-19-7", "7722-84-1", "57-13-6", "7757-82-6", "497-19-8", "56-81-5",
                    "107-21-1", "9004-65-3", "9005-25-8", "7775-27-1", "10043-52-4", "1332-58-7", "13463-67-7", "112-53-8", "9002-89-5", "1344-09-8"]
        failing = {"KTW-S04": "9016-45-9", "KTW-S11": "335-67-1", "KTW-S13": "50-00-0"}
        usage = ["DYEING", "PRINTING", "FINISHING", "CLEANING", "ETP", "MAINTENANCE"]
        for s in mfg:
            for k in range(60):
                cas = rng.choice(safe_cas) if rng.random() < 0.85 else None
                db.add(M.EsgSiteChemical(partition=PARTITION, plantId=s["id"], productName=f"KTX {rng.choice(['Softener', 'Binder', 'Levelling agent', 'Wetting agent', 'Fixer', 'Detergent', 'Pigment paste', 'Sequestrant', 'Defoamer', 'Lubricant'])} {k + 1:02d}",
                                         supplierName=g.coname("Chemicals (demo)"), casNumber=cas, usage=rng.choice(usage),
                                         quantityKg=round(rng.uniform(20, 1800), 1)))
            if s["code"] in failing:
                cas = failing[s["code"]]
                db.add(M.EsgSiteChemical(partition=PARTITION, plantId=s["id"], productName=f"KTX Finishing auxiliary X-{s['code'][-2:]}",
                                         supplierName=g.coname("Chemicals (demo)"), casNumber=cas, usage="FINISHING", quantityKg=340.0))
            # wastewater tests (ZDHC-style conventional parameters), quarterly
            for q in range(4):
                sd = date(2025, 5 + 3 * q if 5 + 3 * q <= 12 else (5 + 3 * q) - 12, 15) if q < 3 else date(2026, 2, 15)
                for par, unit, lim, mu in (("pH", "pH", 9.0, 7.4), ("COD", "mg/L", 150, 92), ("BOD5", "mg/L", 30, 18), ("TSS", "mg/L", 50, 24),
                                           ("Colour (436 nm)", "m⁻¹", 7, 3.1), ("Total chromium", "mg/L", 0.2, 0.04)):
                    v = round(mu * (rng.uniform(0.94, 1.12) if par == "pH" else rng.uniform(0.75, 1.25)), 2)  # pH stays within 6.9–8.3
                    if s["code"] == "KTW-S11" and par == "COD" and q == 2:
                        v = 171.0
                    db.add(M.EsgWastewaterTest(partition=PARTITION, plantId=s["id"], sampleDate=sd, labName="Coastline Analytical Labs (demo)",
                                               parameter=par, value=v, unit=unit, limitValue=lim, passed=v <= lim))
        for i, p in enumerate(partners[:30]):
            for ct in ("Organic fibre content certificate", "Recycled content certificate", "Chemical conformity certificate")[: 1 + i % 3]:
                vu = date(2026, 6, 1) + timedelta(days=rng.randint(-40, 420))
                db.add(M.EsgInputCertificate(partition=PARTITION, partnerId=p.id, holderName=p.name, certType=ct,
                                             certNumber=f"CERT-{rng.randint(10000, 99999)}", scope=p.category.replace("_", " ").title(),
                                             validFrom=vu - timedelta(days=365), validUntil=vu))

        # ── missions (9 / 28) ──
        missions = [
            ("M1", "Net-zero operations", "ENV", [("Scope 1+2 emissions", "GHG_S12_LB_TCO2E", "tCO2e", 0.58, "kWh"), ("Renewable electricity share", "ENERGY_RENEWABLE_PCT", "%", 1.6, None), ("Coal-free thermal energy", None, "%", 1.0, None), ("Refrigerant leak reduction", None, "kg", 0.5, None)]),
            ("M2", "Water stewardship", "ENV", [("Water consumption", "WATER_CONSUMPTION_KL", "kL", 0.7, "kL"), ("ZLD at all wet-processing units", None, "sites", 3.0, None), ("Rainwater harvesting capacity", None, "kL", 1.5, None)]),
            ("M3", "Zero waste to landfill", "ENV", [("Waste to landfill", "WASTE_DISPOSED_T", "t", 0.2, "kg"), ("Fabric cuttings recycled", None, "%", 1.15, None), ("Plastic-free packaging", None, "%", 1.4, None)]),
            ("M4", "Safe chemistry", "ENV", [("MRSL-conformant formulations", None, "%", 1.05, None), ("Wastewater test compliance", None, "%", 1.03, None), ("Chemical inventory screened", None, "%", 1.0, None)]),
            ("M5", "Energy efficiency", "ENV", [("Total energy", "ENERGY_TOTAL_GJ", "GJ", 0.8, "kWh"), ("Energy per piece", None, "MJ/pc", 0.75, "kWh"), ("Efficient motors and drives", None, "%", 1.5, None)]),
            ("M6", "Women at work", "SOCIAL", [("Women in workforce", "WOMEN_PCT", "%", 1.02, None), ("Women in supervisory roles", None, "%", 1.3, None), ("Female wage share", "WAGES_FEMALE_PCT", "%", 1.05, None)]),
            ("M7", "Zero harm", "SOCIAL", [("LTIFR", "LTIFR", "per mn h", 0.5, None), ("Near-miss reporting culture", None, "per 100", 1.5, None), ("Safety training hours", None, "h", 1.3, None)]),
            ("M8", "Responsible sourcing", "GOV", [("MSME sourcing", "MSME_SOURCING_PCT", "%", 1.15, None), ("Critical suppliers assessed", None, "%", 1.5, None), ("Certified input materials", None, "%", 1.4, None)]),
            ("M9", "Inclusive communities", "SOCIAL", [("Wages in smaller towns", "WAGES_SMALL_TOWN_PCT", "%", 1.03, None), ("Skilling programme graduates", None, "people", 1.6, None), ("CSR beneficiaries", None, "people", 1.4, None)]),
        ]
        objectives = []
        o_count = 0
        for mi, (code, name, pillar, objs) in enumerate(missions):
            ms_ = M.EsgMission(partition=PARTITION, code=code, name=name, pillar=pillar, ownerName=g.name(), sortOrder=mi,
                               description=f"{name} — 2030 mission (fictional, apparel-realistic).")
            db.add(ms_)
            await db.flush()
            for oi, (oname, rcode, unit, mult, red_unit) in enumerate(objs):
                o_count += 1
                # realistic baselines per unit (objectives with a metricCode are re-based on calculated data later)
                base = {"%": rng.uniform(40, 90), "sites": 1.0, "kg": rng.uniform(300, 900), "kL": rng.uniform(4000, 12000),
                        "people": float(rng.randint(150, 600)), "projects": 2.0, "h": rng.uniform(1.2e5, 2.4e5),
                        "MJ/pc": rng.uniform(1.8, 3.2), "per 100": rng.uniform(8, 20)}.get(unit, rng.uniform(1e3, 1e5))
                o = M.EsgObjective(partition=PARTITION, missionId=ms_.id, code=f"{code}.{oi + 1}", name=oname, metricCode=rcode,
                                   direction="DECREASE" if mult < 1 else "INCREASE", unit=unit, baselineYear="FY 2023-24", baselineValue=round(base, 2),
                                   targetYear="FY 2029-30", targetValue=round(min(base * mult, 100) if unit == "%" else base * mult, 2),
                                   ownerName=g.name(), reductionUnit=red_unit)
                db.add(o)
                objectives.append(o)
        # objectives tied to calculated results take their baseline from the data later (after calc)
        while o_count < 28:
            o_count += 1
            ms_last = (await db.execute(select(M.EsgMission).where(M.EsgMission.partition == PARTITION).order_by(M.EsgMission.sortOrder.desc()))).scalars().first()
            o = M.EsgObjective(partition=PARTITION, missionId=ms_last.id, code=f"M9.{o_count}", name="Community water projects", unit="projects",
                               direction="INCREASE", baselineYear="FY 2023-24", baselineValue=2, targetYear="FY 2029-30", targetValue=8)
            db.add(o)
            objectives.append(o)
        await db.flush()

        # ── improvement projects: 25 with claimed vs validated benefits; 4 rejected ──
        kz_titles = [("Compressed-air leak programme", "kWh", 42000), ("LED retrofit in cutting hall", "kWh", 61000), ("VFDs on ETP blowers", "kWh", 38000),
                     ("Condensate recovery on dyeing boiler", "kL", 2600), ("Low-liquor-ratio dyeing", "kL", 5200), ("Rainwater pond desilting", "kL", 3100),
                     ("Fabric marker efficiency", "kg", 14000), ("Cone and tube re-use", "kg", 2800), ("Poly-bag gauge reduction", "kg", 4300),
                     ("Steam trap survey", "kWh", 27000), ("Sewing motor upgrade", "kWh", 54000), ("Cooling tower blowdown control", "kL", 1900),
                     ("Cutting waste to recycled yarn", "kg", 22000), ("Carton right-sizing", "kg", 6100), ("Solar water heating for canteen", "kWh", 15000),
                     ("Chiller setpoint optimisation", "kWh", 33000), ("RO reject reuse in toilets", "kL", 2400), ("Thread cone recycling", "kg", 1500),
                     ("Idle machine auto-off", "kWh", 19000), ("Air-handling unit scheduling", "kWh", 24000), ("Washing machine load optimiser", "kL", 1700),
                     ("Pallet return scheme", "kg", 3900), ("Insulation of hot lines", "kWh", 21000), ("Water meter sub-metering", "kL", 1200), ("Trim offcut reuse", "kg", 2100)]
        obj_by_unit = {"kWh": [o for o in objectives if o.reductionUnit == "kWh"], "kL": [o for o in objectives if o.reductionUnit == "kL"],
                       "kg": [o for o in objectives if o.reductionUnit == "kg"]}
        rejected = {3, 9, 14, 20}
        pending = {5, 11, 22}
        for i, (title, unit, claim) in enumerate(kz_titles):
            s = mfg[i % len(mfg)]
            maker = users[f"maker_{s['code'][-3:].lower()}"]
            if i in rejected:
                st, realized, note, vby = "REJECTED", None, rng.choice([
                    "Rejected — the claimed saving overlaps with the plant-wide LED retrofit already counted.",
                    "Rejected — meter data after implementation does not show the claimed reduction.",
                    "Rejected — baseline period included a shutdown month, overstating the saving.",
                    "Rejected — evidence is an estimate; no post-implementation readings were provided."]), users["lead"].id
            elif i in pending:
                st, realized, note, vby = "PENDING_VALIDATION", round(claim * rng.uniform(0.8, 0.95)), None, None
            else:
                st, realized, note, vby = "VALIDATED", round(claim * rng.uniform(0.7, 1.0)), "Validated against sub-meter readings.", users["lead"].id
            b = EsgBenefit(partition=PARTITION, projectNo=f"PRJ-{i + 1:03d}", title=title, plantId=s["id"], siteName=s["name"], unit=unit,
                           projectedValue=float(claim), realizedValue=float(realized) if realized is not None else None,
                           implementedAt=g.now - timedelta(days=60 + i), status=st, validationNote=note, createdById=maker.id,
                           validatedById=vby, validatedAt=g.now if vby else None)
            db.add(b)
            await db.flush()
            tgt = obj_by_unit[unit][i % len(obj_by_unit[unit])]
            db.add(M.EsgBenefitLink(partition=PARTITION, objectiveId=tgt.id, benefitId=b.id, quantity=float(claim), unit=unit))

        # ── materiality ──
        topics = [("GHG", "Climate change & GHG emissions", "ENV"), ("ENERGY", "Energy management", "ENV"), ("WATER", "Water stewardship", "ENV"),
                  ("CHEM", "Chemicals management (RSL / MRSL)", "ENV"), ("WASTE", "Waste & circularity", "ENV"), ("MATERIALS", "Sustainable raw materials", "ENV"),
                  ("OHS", "Occupational health & safety", "SOCIAL"), ("WOMEN", "Women's empowerment & gender equity", "SOCIAL"), ("WAGES", "Fair wages & working hours", "SOCIAL"),
                  ("HRDD", "Human rights in the supply chain", "SOCIAL"), ("SKILLS", "Skilling & career growth", "SOCIAL"), ("COMMUNITY", "Community development", "SOCIAL"),
                  ("PRODUCT", "Product quality & safety", "GOV"), ("DATA", "Data privacy & cyber security", "GOV"), ("ETHICS", "Business ethics & anti-corruption", "GOV"),
                  ("SUPPLIER", "Supplier engagement & traceability", "GOV")]
        for code, nm, pillar in topics:
            db.add(M.MaterialityTopic(partition=PARTITION, code=code, name=nm, pillar=pillar, narrativeSlot="NARR.P4"))
        ma = M.MaterialityAssessment(partition=PARTITION, fy=main_fy, name=f"Double materiality assessment {main_fy}", status="SCORING",
                                     internalTokenHash=hashlib.sha256(b"demo-survey-internal").hexdigest(),
                                     externalTokenHash=hashlib.sha256(b"demo-survey-external").hexdigest())
        db.add(ma)
        await db.flush()
        bias = {c: rng.uniform(2.0, 4.7) for c, _, _ in topics}
        for i in range(64):
            aud = "INTERNAL" if i < 30 else "EXTERNAL"
            grp = rng.choice(["Employees", "Management"] if aud == "INTERNAL" else ["Investors", "Customers", "Suppliers", "Communities", "NGOs"])
            db.add(M.StakeholderSurveyResponse(assessmentId=ma.id, audience=aud, stakeholderGroup=grp,
                                               ratingsJson={c: max(1, min(5, round(bias[c] + rng.uniform(-1, 1)))) for c, _, _ in topics}))

        # ── climate risk + targets ──
        for s in sites:
            for hz in ("FLOOD", "HEAT", "WATER_STRESS"):
                for sc in ("SSP2-4.5", "SSP5-8.5"):
                    base = {"FLOOD": 2.2, "HEAT": 3.1, "WATER_STRESS": 3.4}[hz] + (0.4 if sc == "SSP5-8.5" else 0) + (0.5 if s["state"] == "Tamil Nadu" and hz != "FLOOD" else 0)
                    db.add(M.ClimateRiskSite(partition=PARTITION, plantId=s["id"], hazard=hz, scenario=sc, horizon="2030",
                                             exposureScore=round(min(5, max(1, base + rng.uniform(-0.8, 0.8))), 1),
                                             vulnerabilityScore=round(min(5, max(1, 2.6 + rng.uniform(-1, 1))), 1),
                                             note="Static fictional hazard dataset for demonstration."))

        # ── peers (synthetic, DEMO DATA) ──
        for i in range(6):
            pc = M.PeerCompany(partition=PARTITION, name=g.coname("Apparel Ltd (DEMO)") if i % 2 == 0 else g.coname("Textiles Ltd (DEMO)"),
                               segment="Innerwear & athleisure" if i % 2 == 0 else "Textiles & garments", isDemoData=True, source="SYNTHETIC")
            db.add(pc)
            await db.flush()
            for fy in fys[:-1]:
                for mc, lo_, hi_, unit in (("GHG_INTENSITY_REV", 3.0, 12.0, "tCO2e/₹ crore"), ("WATER_INTENSITY_REV", 40, 220, "kL/₹ crore"),
                                           ("WOMEN_PCT", 28, 82, "%"), ("LTIFR", 0.1, 1.6, "per mn h"), ("ENERGY_RENEWABLE_PCT", 5, 45, "%")):
                    db.add(M.PeerMetric(peerId=pc.id, fy=fy, metricCode=mc, value=round(rng.uniform(lo_, hi_), 2), unit=unit))

        # ── assurance: one engagement for the main FY ──
        db.add(M.AssessorEngagement(partition=PARTITION, name=f"BRSR Core reasonable assurance {main_fy}", firmName="Northgate Assurance Partners (demo)",
                                    assuranceLevel="REASONABLE", fy=main_fy, assessorUserIds=[users["assessor"].id], createdById=users["lead"].id))

        # ── narratives for the prior FY (approved) ──
        prev_fy = fys[-3] if len(fys) >= 3 else fys[0]
        for slot in ("NARR.A.PRODUCTS", "NARR.B.POLICY", "NARR.B.GOVERNANCE", "NARR.P1", "NARR.P3", "NARR.P5", "NARR.P8"):
            db.add(M.EsgNarrative(partition=PARTITION, fy=prev_fy, slotKey=slot, status="APPROVED", authorId=users["lead"].id,
                                  approvedById=users["admin"].id, approvedAt=g.now,
                                  text=f"{COMPANY} reports on this disclosure for {prev_fy} under its board-approved ESG policy framework (demo text)."))
        db.add(M.EsgNarrative(partition=PARTITION, fy=main_fy, slotKey="NARR.A.PRODUCTS", status="APPROVED", authorId=users["lead"].id,
                              approvedById=users["admin"].id, approvedAt=g.now,
                              text=f"{COMPANY} designs and manufactures innerwear and athleisure garments across {len(mfg)} units in Karnataka and Tamil Nadu (fictional)."))

        # ── previously filed BRSR (synthetic) + legacy export fixture ──
        await db.flush()
        await db.commit()

    # ── calculate, then DQ ──
    async with AsyncSessionLocal() as db:
        run, results, ih, oh = await run_calculation(db, PARTITION, fys, system.id, note="Initial calculation after demo seed")
        totals = {(r.fy, r.code): r.value for r in results if r.plant is None and r.month is None}
        for p in (await db.execute(select(M.EsgReportingPeriod).where(M.EsgReportingPeriod.partition == PARTITION,
                                                                       M.EsgReportingPeriod.status.in_([M.PERIOD_LOCKED, M.PERIOD_RESTATED])))).scalars():
            p.lockRunId = run.id
        # the lead's request is approved the way it would be on screen
        restat = await db.get(M.EsgRestatement, restat_id)
        requester = await db.get(User, restat.requestedById)
        await audit(db, PARTITION, requester, "RESTATEMENT_REQUEST", "EsgRestatement", restat_id, {"newValue": restat.newValue, "newUnit": restat.newUnit})
        await db.flush()
        await carry_out(db, PARTITION, restat, await db.get(User, restat_approver), "Invoice verified against the fuel register.")
        # objectives tied to results: baseline = first FY value
        objs = (await db.execute(select(M.EsgObjective).where(M.EsgObjective.partition == PARTITION, M.EsgObjective.metricCode.is_not(None)))).scalars().all()
        for o in objs:
            bv = totals.get((fys[0], o.metricCode))
            if bv:
                mult = o.targetValue / o.baselineValue if o.baselineValue else 1
                o.baselineValue = round(bv, 3)
                o.targetValue = round(min(bv * mult, 100) if o.unit == "%" else bv * mult, 3)
        # target + levers from FY base
        base = totals.get((fys[0], "GHG_S12_LB_TCO2E")) or 0
        tgt = M.EsgTarget(partition=PARTITION, code="T1", name="Scope 1 + 2 absolute reduction", baseYear=fys[0], baseValue=round(base, 1),
                          nearTermYear="FY 2029-30", nearTermReductionPct=42.0, netZeroYear=2045)
        db.add(tgt)
        await db.flush()
        for code, nm, sy, fyy, ab, capex in (("SOLAR", "Rooftop solar expansion (all units)", 2026, 2028, base * 0.09, 6.5e8),
                                             ("PPA", "Green-power PPA (8 more units)", 2026, 2029, base * 0.22, None),
                                             ("BOILER", "Boiler fuel switch: furnace oil → biomass briquettes", 2027, 2028, base * 0.05, 1.8e8),
                                             ("EFFICIENCY", "Motors, compressed air, HVAC efficiency", 2025, 2030, base * 0.08, 2.2e8)):
            db.add(M.EsgDecarbLever(partition=PARTITION, targetId=tgt.id, code=code, name=nm, startYear=sy, fullYear=fyy,
                                    annualAbatementTco2e=round(ab, 1), capexInr=capex))
        # previously filed values for the earliest FY (two deliberate mismatches)
        for code in ("GHG_S1_TCO2E", "GHG_S2_LB_TCO2E", "ENERGY_TOTAL_GJ", "WATER_WITHDRAWAL_KL", "WASTE_TOTAL_T", "LTIFR", "WOMEN_PCT"):
            v = totals.get((fys[0], code))
            if v is None:
                continue
            if code == "WATER_WITHDRAWAL_KL":
                v = v * 1.034
            if code == "GHG_S1_TCO2E":
                v = v * 0.97
            db.add(M.FiledDisclosureValue(partition=PARTITION, fy=fys[0], resultCode=code, value=round(v, 3),
                                          unit={"LTIFR": "per mn h", "WOMEN_PCT": "%"}.get(code, "")))
        # previously filed BRSR for FY 2022-23 — the year the legacy export covers (F18).
        for code, v, unit in legacy_filed_values(sites):
            db.add(M.FiledDisclosureValue(partition=PARTITION, fy="FY 2022-23", resultCode=code, value=v, unit=unit))
        dq_months = [m for m in g.months if m >= first_of(g.review_month, -12)]
        site_names = {s["id"]: s["name"] for s in sites}
        dq = await run_dq(db, PARTITION, dq_months, site_names)
        await db.commit()

    # fixtures for the mock AI provider + legacy export + peer XBRL
    with open(os.path.join(data_dir, "ai_fixtures.json"), "w", encoding="utf-8") as fh:
        json.dump(g.ai_fixtures, fh, indent=2)
    write_legacy_fixture(os.path.join(data_dir, "demo-uploads", "legacy-esg-export-FY2022-23.csv"), sites, g.rng)
    write_peer_xbrl(os.path.join(data_dir, "demo-uploads", "peer-brsr-sample.xml"))
    print(json.dumps({"partition": PARTITION, "sites": len(sites), "months": len(g.months), "records": len(records),
                      "calcRun": run.id, "inputsHash": ih[:16], "outputsHash": oh[:16], "dq": dq, "dataDir": data_dir}, indent=2))


LEGACY_METRICS = [("Grid Electricity", "kWh", "ELEC_GRID_KWH", 300), ("Diesel - DG", "Litre", "DG_DIESEL_L", 3.0),
                  ("Water Withdrawal - Groundwater", "KL", "WATER_BOREWELL_KL", 1.25), ("Fabric Waste", "MT", "WASTE_FABRIC_T", 0.009)]


def legacy_rows(sites: list[dict]) -> list[list]:
    """Rows of the synthetic legacy export (FY 2022-23, manufacturing sites).

    Own RNG so the fixture file and the 'previously filed' FY 2022-23 figures
    derived from it always agree. ``sites`` needs code / type / hc."""
    rng = random.Random(20220401)
    rows = []
    for s in sorted(sites, key=lambda x: x["code"]):
        if s["type"] != "MANUFACTURING":
            continue
        for k in range(12):
            m = first_of(date(2022, 4, 1), k)
            for label, uom, _code, per_hc in LEGACY_METRICS:
                rows.append([s["code"], m.strftime("%b-%Y"), label, round(s["hc"] * per_hc * rng.uniform(0.92, 1.05), 2), uom,
                             f"{s['code']}_{m:%Y%m}_{label.split()[0].lower()}.pdf"])
    return rows


def legacy_filed_values(sites: list[dict]) -> list[tuple[str, float, str]]:
    """'Previously filed' BRSR figures for FY 2022-23 as the old tool reported them.

    Water withdrawal matches the export exactly. Two deliberate mismatches:
    water consumption (the old tool netted off a discharge it never exported,
    -8%) and total waste (+5.2%, a stream outside the export). Scope 1 / 2 and
    energy were filed too, but no factor set in the library covers FY 2022-23,
    so reconciliation reports them as not recomputable (MISSING)."""
    tot: dict[str, float] = {}
    for _site, _p, label, value, _u, _ev in legacy_rows(sites):
        code = next(c for lb, _uu, c, _h in LEGACY_METRICS if lb == label)
        tot[code] = tot.get(code, 0.0) + value
    kwh, diesel = tot.get("ELEC_GRID_KWH", 0.0), tot.get("DG_DIESEL_L", 0.0)
    water, fabric = tot.get("WATER_BOREWELL_KL", 0.0), tot.get("WASTE_FABRIC_T", 0.0)
    return [
        ("GHG_S1_TCO2E", round(diesel * 2.68 / 1000, 3), "tCO2e"),
        ("GHG_S2_LB_TCO2E", round(kwh * 0.716 / 1000, 3), "tCO2e"),
        ("ENERGY_TOTAL_GJ", round(kwh * 0.0036 + diesel * 0.0359, 3), "GJ"),
        ("WATER_WITHDRAWAL_KL", round(water, 3), "kL"),
        ("WATER_CONSUMPTION_KL", round(water * 0.92, 3), "kL"),
        ("WASTE_TOTAL_T", round(fabric * 1.052, 3), "t"),
    ]


def write_legacy_fixture(path: str, sites: list[dict], rng: random.Random | None = None) -> None:
    """A CSV shaped like a typical cloud ESG-tool export (generic column names).
    ``rng`` is unused (kept for the call signature): the rows come from legacy_rows."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["Location Name", "Reporting Period", "Parameter", "Value", "UoM", "Evidence File Name"])
        w.writerows(legacy_rows(sites))


def write_peer_xbrl(path: str) -> None:
    from app.esg.xbrl import build_instance

    facts = [{"resultCode": c, "fy": "FY 2024-25", "value": v, "unit": u} for c, v, u in (
        ("GHG_INTENSITY_REV", 7.42, "tCO2e"), ("WATER_INTENSITY_REV", 118.0, "kL"), ("WOMEN_PCT", 61.5, "%"), ("LTIFR", 0.48, "per mn h"))]
    xml, _xsd, _v = build_instance(cin="L00000ZZ0000PLC000000", company="Synthetic Peer Apparel Ltd (DEMO)", fys=["FY 2024-25"], facts=facts)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(xml)


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--reset", action="store_true")
    ap.add_argument("--sites", type=int, default=16)
    ap.add_argument("--months", type=int, default=39)
    ap.add_argument("--seed", type=int, default=4242)
    args = ap.parse_args()
    # Sample people with a shared password must never reach a real installation, so there is no override.
    host = urlparse(get_settings().async_database_url.replace("+asyncpg", "")).hostname
    if host not in ("127.0.0.1", "localhost", "::1") or not get_settings().is_local:
        sys.exit(f"Refusing to load demo data: ESG_ENV is '{get_settings().env}' and the database is on {host}. Demo data is for this machine only.")
    asyncio.run(main(args))
