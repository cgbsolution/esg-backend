"""Framework disclosure catalogue + mapping engine.

One metric store, many framework views. Every disclosure maps to calculated
result codes (``catalog.RESULTS``) or to a narrative slot. A figure changed
once (a correction, a restatement, a factor change) changes every framework
view on the next calculation run, because every view reads the same results.

BRSR codes follow the SEBI BRSR format structure (Section A / B / C,
Principle, Essential / Leadership indicator number). Core attributes follow
the BRSR Core annexure (9 attributes). XBRL element names are recorded per
disclosure for the instance writer (xbrl.py).
"""

from __future__ import annotations

import re
from collections import defaultdict

from sqlalchemy import bindparam, delete, select, text
from sqlalchemy.orm import defer
from sqlalchemy.ext.asyncio import AsyncSession

from .catalog import CORE_ATTRIBUTES, RESULTS
from .models import DisclosureMapping, EsgActivityRecord, EsgCalcResult, EsgCalculationRun, EsgNarrative, FrameworkDisclosure

# (framework, code, title, section, principle, class, coreAttr, kind, [(resultCode, coverage)], xbrlElement)
_BASE = [
    # ── BRSR Section A ──
    ("BRSR", "A.IV.18", "Employees and workers (including differently abled)", "A", None, "ESSENTIAL", None, "METRIC", [("HEADCOUNT_TOTAL", "FULL")], "TotalEmployeesAndWorkers"),
    ("BRSR", "A.IV.19", "Participation / inclusion / representation of women", "A", None, "ESSENTIAL", None, "METRIC", [("WOMEN_PCT", "FULL")], "PercentageOfWomenEmployeesAndWorkers"),
    ("BRSR", "A.IV.20", "Turnover rate for permanent employees and workers", "A", None, "ESSENTIAL", None, "METRIC", [("TURNOVER_RATE_PCT", "FULL")], "TurnoverRateForPermanentEmployees"),
    ("BRSR", "A.II.NARRATIVE", "Products / services and markets served", "A", None, "ESSENTIAL", None, "NARRATIVE", [("NARR.A.PRODUCTS", "FULL")], None),
    # ── BRSR Section B ──
    ("BRSR", "B.POLICY", "Policy and management processes (P1–P9)", "B", None, "ESSENTIAL", None, "NARRATIVE", [("NARR.B.POLICY", "FULL")], None),
    ("BRSR", "B.GOVERNANCE", "Governance, leadership and oversight", "B", None, "ESSENTIAL", None, "NARRATIVE", [("NARR.B.GOVERNANCE", "FULL")], None),
    # ── P1 ──
    ("BRSR", "C.P1.E8", "Number of days of accounts payable", "C", "P1", "ESSENTIAL", 8, "METRIC", [("DAYS_PAYABLE", "FULL")], "NumberOfDaysOfAccountsPayables"),
    ("BRSR", "C.P1.E9", "Open-ness of business — concentration of purchases and sales, related-party share", "C", "P1", "ESSENTIAL", 9, "METRIC",
     [("PURCHASE_TRADING_PCT", "FULL"), ("TRADING_HOUSES", "FULL"), ("PURCHASE_TOP10_TRADING_PCT", "FULL"), ("SALES_DEALERS_PCT", "FULL"),
      ("DEALERS", "FULL"), ("SALES_TOP10_DEALERS_PCT", "FULL"), ("RPT_PURCHASES_PCT", "FULL"), ("RPT_SALES_PCT", "FULL")], "OpennessOfBusiness"),
    ("BRSR", "C.P1.NARRATIVE", "Principle 1 — ethics, transparency and accountability", "C", "P1", "ESSENTIAL", None, "NARRATIVE", [("NARR.P1", "FULL")], None),
    # ── P2 ──
    ("BRSR", "C.P2.E4", "Extended Producer Responsibility — plastic packaging", "C", "P2", "ESSENTIAL", None, "NARRATIVE", [("NARR.P2.EPR", "FULL")], None),
    ("BRSR", "C.P2.NARRATIVE", "Principle 2 — sustainable and safe goods", "C", "P2", "ESSENTIAL", None, "NARRATIVE", [("NARR.P2", "FULL")], None),
    # ── P3 ──
    ("BRSR", "C.P3.E1c", "Spending on measures towards well-being of employees and workers (% of revenue)", "C", "P3", "ESSENTIAL", 5, "METRIC", [("WELLBEING_SPEND_PCT_REV", "FULL")], "SpendingOnMeasuresTowardsWellBeingOfEmployeesAndWorkersAsPercentageOfTotalRevenue"),
    ("BRSR", "C.P3.E11", "Safety incidents — LTIFR, fatalities, permanent disabilities", "C", "P3", "ESSENTIAL", 5, "METRIC",
     [("LTIFR", "FULL"), ("FATALITIES", "FULL"), ("PERM_DISABILITIES", "FULL")], "SafetyRelatedIncidents"),
    ("BRSR", "C.P3.NARRATIVE", "Principle 3 — employee well-being", "C", "P3", "ESSENTIAL", None, "NARRATIVE", [("NARR.P3", "FULL")], None),
    # ── P4 ──
    ("BRSR", "C.P4.NARRATIVE", "Principle 4 — stakeholder engagement (material topics)", "C", "P4", "ESSENTIAL", None, "NARRATIVE", [("NARR.P4", "FULL")], None),
    # ── P5 ──
    ("BRSR", "C.P5.E3b", "Gross wages paid to females as % of total wages", "C", "P5", "ESSENTIAL", 6, "METRIC", [("WAGES_FEMALE_PCT", "FULL")], "GrossWagesPaidToFemalesAsPercentageOfTotalWages"),
    ("BRSR", "C.P5.E7", "Complaints on POSH — number, % of female employees, upheld", "C", "P5", "ESSENTIAL", 6, "METRIC",
     [("POSH_COMPLAINTS", "FULL"), ("POSH_PCT_FEMALE", "FULL"), ("POSH_UPHELD", "FULL")], "ComplaintsOnPOSH"),
    ("BRSR", "C.P5.NARRATIVE", "Principle 5 — human rights", "C", "P5", "ESSENTIAL", None, "NARRATIVE", [("NARR.P5", "FULL")], None),
    # ── P6 ──
    ("BRSR", "C.P6.E1", "Energy consumption and energy intensity", "C", "P6", "ESSENTIAL", 3, "METRIC",
     [("ENERGY_TOTAL_GJ", "FULL"), ("ENERGY_RENEWABLE_GJ", "FULL"), ("ENERGY_NONRENEWABLE_GJ", "FULL"), ("ENERGY_RENEWABLE_PCT", "FULL"),
      ("ELEC_RENEWABLE_PCT", "FULL"), ("ENERGY_INTENSITY_REV", "FULL"), ("ENERGY_INTENSITY_PPP", "FULL"), ("ENERGY_PER_PIECE", "FULL")],
     "TotalEnergyConsumption"),
    ("BRSR", "C.P6.E3", "Water withdrawal, consumption and water intensity", "C", "P6", "ESSENTIAL", 2, "METRIC",
     [("WATER_WITHDRAWAL_KL", "FULL"), ("WATER_CONSUMPTION_KL", "FULL"), ("WATER_INTENSITY_REV", "FULL"), ("WATER_INTENSITY_PPP", "FULL"),
      ("WATER_PER_PIECE", "FULL")], "TotalVolumeOfWaterWithdrawal"),
    ("BRSR", "C.P6.E4", "Water discharge by destination and level of treatment", "C", "P6", "ESSENTIAL", 2, "METRIC",
     [("WATER_DISCHARGE_KL", "FULL"), *[(f"WATER_DIS_{d}_{t}_KL", "FULL") for d in ("SURFACE", "GROUND", "SEA", "THIRD", "OTHER") for t in ("NT", "T")]],
     "TotalWaterDischargedInKilolitres"),
    ("BRSR", "C.P6.E5", "Zero liquid discharge — coverage and implementation", "C", "P6", "ESSENTIAL", None, "NARRATIVE", [("NARR.P6.ZLD", "FULL")], None),
    ("BRSR", "C.P6.E7", "Greenhouse gas emissions (Scope 1 and Scope 2) and intensity", "C", "P6", "ESSENTIAL", 1, "METRIC",
     [("GHG_S1_TCO2E", "FULL"), *[(f"GHG_S1_{g}_TCO2E", "FULL") for g in ("CO2", "CH4", "N2O", "HFC", "PFC", "SF6", "NF3")],
      ("GHG_S2_LB_TCO2E", "FULL"), ("GHG_INTENSITY_REV", "FULL"), ("GHG_INTENSITY_PPP", "FULL"), ("GHG_PER_PIECE", "FULL")], "TotalScope1Emissions"),
    ("BRSR", "C.P6.E8", "Projects related to reducing GHG emissions", "C", "P6", "ESSENTIAL", None, "NARRATIVE", [("NARR.P6.REDUCTION", "FULL")], None),
    ("BRSR", "C.P6.E9", "Waste generated, recovered and disposed; waste intensity", "C", "P6", "ESSENTIAL", 4, "METRIC",
     [("WASTE_TOTAL_T", "FULL"), *[(f"WASTE_CAT_{k}_T", "FULL") for k in "ABCDEFGH"], ("WASTE_RECOVERED_T", "FULL"),
      ("WASTE_REC_RECYCLED_T", "FULL"), ("WASTE_REC_REUSED_T", "FULL"), ("WASTE_REC_OTHER_T", "FULL"), ("WASTE_DISPOSED_T", "FULL"),
      ("WASTE_DIS_INCINERATION_T", "FULL"), ("WASTE_DIS_LANDFILL_T", "FULL"), ("WASTE_DIS_OTHER_T", "FULL"),
      ("WASTE_INTENSITY_REV", "FULL"), ("WASTE_INTENSITY_PPP", "FULL"), ("WASTE_PER_PIECE", "FULL")], "TotalWasteGenerated"),
    ("BRSR", "C.P6.L2", "Scope 3 emissions and intensity", "C", "P6", "LEADERSHIP", None, "METRIC", [("GHG_S3_TOTAL", "PARTIAL")], "TotalScope3Emissions"),
    ("BRSR", "C.P6.NARRATIVE", "Principle 6 — protecting and restoring the environment", "C", "P6", "ESSENTIAL", None, "NARRATIVE", [("NARR.P6", "FULL")], None),
    # ── P7 ──
    ("BRSR", "C.P7.L1", "Public policy positions advocated by the entity", "C", "P7", "LEADERSHIP", None, "NARRATIVE",
     [("NARR.P7.POLICY", "FULL")], None),
    ("BRSR", "C.P7.NARRATIVE", "Principle 7 — public and regulatory policy", "C", "P7", "ESSENTIAL", None, "NARRATIVE", [("NARR.P7", "FULL")], None),
    # ── P8 ──
    ("BRSR", "C.P8.E4", "Input material sourced from MSMEs / small producers and from within India", "C", "P8", "ESSENTIAL", 7, "METRIC",
     [("MSME_SOURCING_PCT", "FULL"), ("INDIA_SOURCING_PCT", "FULL")], "InputMaterialSourcedFromMSMEs"),
    ("BRSR", "C.P8.E5", "Job creation in smaller towns — wages paid in rural / semi-urban locations", "C", "P8", "ESSENTIAL", 7, "METRIC", [("WAGES_SMALL_TOWN_PCT", "FULL")], "JobCreationInSmallerTowns"),
    ("BRSR", "C.P8.NARRATIVE", "Principle 8 — inclusive growth", "C", "P8", "ESSENTIAL", None, "NARRATIVE", [("NARR.P8", "FULL")], None),
    # ── P9 ──
    ("BRSR", "C.P9.E7", "Data breaches — number and % involving customer data", "C", "P9", "ESSENTIAL", 8, "METRIC", [("DATA_BREACHES", "FULL")], "NumberOfInstancesOfDataBreaches"),
    ("BRSR", "C.P9.NARRATIVE", "Principle 9 — responsible consumer engagement", "C", "P9", "ESSENTIAL", None, "NARRATIVE", [("NARR.P9", "FULL")], None),
    # ── value chain (BRSR Core value-chain disclosures) ──
    ("BRSR", "C.VC.CORE", "Value chain — BRSR Core disclosures for partners ≥ 2% of purchases / sales", "C", "P6", "LEADERSHIP", None, "NARRATIVE", [("NARR.VALUE_CHAIN", "FULL")], None),
    # ── GRI ──
    ("GRI", "302-1", "Energy consumption within the organization", None, None, None, None, "METRIC", [("ENERGY_TOTAL_GJ", "FULL"), ("ENERGY_RENEWABLE_GJ", "FULL")], None),
    ("GRI", "302-3", "Energy intensity", None, None, None, None, "METRIC", [("ENERGY_INTENSITY_REV", "FULL")], None),
    ("GRI", "303-3", "Water withdrawal", None, None, None, None, "METRIC", [("WATER_WITHDRAWAL_KL", "FULL")], None),
    ("GRI", "303-4", "Water discharge", None, None, None, None, "METRIC", [("WATER_DISCHARGE_KL", "FULL")], None),
    ("GRI", "303-5", "Water consumption", None, None, None, None, "METRIC", [("WATER_CONSUMPTION_KL", "FULL")], None),
    ("GRI", "305-1", "Direct (Scope 1) GHG emissions", None, None, None, None, "METRIC", [("GHG_S1_TCO2E", "FULL")], None),
    ("GRI", "305-2", "Energy indirect (Scope 2) GHG emissions", None, None, None, None, "METRIC", [("GHG_S2_LB_TCO2E", "FULL"), ("GHG_S2_MB_TCO2E", "FULL")], None),
    ("GRI", "305-3", "Other indirect (Scope 3) GHG emissions", None, None, None, None, "METRIC", [("GHG_S3_TOTAL", "PARTIAL")], None),
    ("GRI", "305-4", "GHG emissions intensity", None, None, None, None, "METRIC", [("GHG_INTENSITY_REV", "FULL")], None),
    ("GRI", "305-5", "Reduction of GHG emissions", None, None, None, None, "NARRATIVE", [("NARR.P6.REDUCTION", "PARTIAL")], None),
    ("GRI", "306-3", "Waste generated", None, None, None, None, "METRIC", [("WASTE_TOTAL_T", "FULL")], None),
    ("GRI", "306-4", "Waste diverted from disposal", None, None, None, None, "METRIC", [("WASTE_RECOVERED_T", "FULL")], None),
    ("GRI", "306-5", "Waste directed to disposal", None, None, None, None, "METRIC", [("WASTE_DISPOSED_T", "FULL")], None),
    ("GRI", "2-7", "Employees", None, None, None, None, "METRIC", [("HEADCOUNT_TOTAL", "FULL")], None),
    ("GRI", "401-1", "New employee hires and employee turnover", None, None, None, None, "METRIC", [("TURNOVER_RATE_PCT", "PARTIAL")], None),
    ("GRI", "403-9", "Work-related injuries", None, None, None, None, "METRIC", [("LTIFR", "FULL"), ("FATALITIES", "FULL")], None),
    ("GRI", "405-1", "Diversity of governance bodies and employees", None, None, None, None, "METRIC", [("WOMEN_PCT", "PARTIAL")], None),
    ("GRI", "405-2", "Ratio of basic salary and remuneration of women to men", None, None, None, None, "METRIC", [], None),
    ("GRI", "308-1", "New suppliers screened using environmental criteria", None, None, None, None, "NARRATIVE", [("NARR.VALUE_CHAIN", "PARTIAL")], None),
    # ── SASB Apparel, Accessories & Footwear ──
    ("SASB", "CG-AA-250a.1", "Processes to maintain compliance with restricted substances regulations", None, None, None, None, "NARRATIVE", [("NARR.CHEMISTRY", "FULL")], None),
    ("SASB", "CG-AA-250a.2", "Processes to assess and manage risks / hazards associated with chemicals", None, None, None, None, "NARRATIVE", [("NARR.CHEMISTRY", "PARTIAL")], None),
    ("SASB", "CG-AA-430a.1", "Supplier facilities in compliance with wastewater discharge permits", None, None, None, None, "METRIC", [], None),
    ("SASB", "CG-AA-430a.2", "Supplier facilities that completed an environmental data assessment", None, None, None, None, "NARRATIVE", [("NARR.VALUE_CHAIN", "PARTIAL")], None),
    ("SASB", "CG-AA-430b.1", "Tier 1 supplier facilities audited to a labour code", None, None, None, None, "NARRATIVE", [("NARR.VALUE_CHAIN", "PARTIAL")], None),
    ("SASB", "CG-AA-440a.3", "Raw materials sourced — certified share", None, None, None, None, "METRIC", [], None),
    # ── ISSB S2 ──
    ("ISSB_S2", "29(a)(i)(1)", "Gross Scope 1 GHG emissions", None, None, None, None, "METRIC", [("GHG_S1_TCO2E", "FULL")], None),
    ("ISSB_S2", "29(a)(i)(2)", "Gross Scope 2 GHG emissions (location-based)", None, None, None, None, "METRIC", [("GHG_S2_LB_TCO2E", "FULL")], None),
    ("ISSB_S2", "29(a)(i)(3)", "Gross Scope 3 GHG emissions by category", None, None, None, None, "METRIC", [("GHG_S3_TOTAL", "PARTIAL")], None),
    ("ISSB_S2", "29(a)(v)", "Contractual instruments informing Scope 2 (market-based)", None, None, None, None, "METRIC", [("GHG_S2_MB_TCO2E", "FULL")], None),
    ("ISSB_S2", "10-22", "Climate-related risks and opportunities, strategy and resilience", None, None, None, None, "NARRATIVE", [("NARR.CLIMATE", "PARTIAL")], None),
    ("ISSB_S2", "33-36", "Climate-related targets", None, None, None, None, "NARRATIVE", [("NARR.TARGETS", "FULL")], None),
    # ── CDP Climate ──
    ("CDP", "C6.1", "Gross global Scope 1 emissions", None, None, None, None, "METRIC", [("GHG_S1_TCO2E", "FULL")], None),
    ("CDP", "C6.3", "Gross global Scope 2 emissions (location and market)", None, None, None, None, "METRIC", [("GHG_S2_LB_TCO2E", "FULL"), ("GHG_S2_MB_TCO2E", "FULL")], None),
    ("CDP", "C6.5", "Scope 3 emissions by category", None, None, None, None, "METRIC", [("GHG_S3_TOTAL", "PARTIAL")], None),
    ("CDP", "C6.10", "Emissions intensity per unit currency", None, None, None, None, "METRIC", [("GHG_INTENSITY_REV", "FULL")], None),
    ("CDP", "C8.2a", "Energy consumption", None, None, None, None, "METRIC", [("ENERGY_TOTAL_GJ", "FULL"), ("ENERGY_RENEWABLE_GJ", "FULL")], None),
    ("CDP", "C4.1", "Emissions targets", None, None, None, None, "NARRATIVE", [("NARR.TARGETS", "FULL")], None),
    ("CDP", "C2.3", "Climate risks with substantive impact", None, None, None, None, "NARRATIVE", [("NARR.CLIMATE", "PARTIAL")], None),
    # ── ESRS E1 ──
    ("ESRS_E1", "E1-4", "Targets related to climate change mitigation", None, None, None, None, "NARRATIVE", [("NARR.TARGETS", "FULL")], None),
    ("ESRS_E1", "E1-5", "Energy consumption and mix", None, None, None, None, "METRIC", [("ENERGY_TOTAL_GJ", "FULL"), ("ENERGY_RENEWABLE_PCT", "FULL")], None),
    ("ESRS_E1", "E1-6", "Gross Scopes 1, 2, 3 and total GHG emissions", None, None, None, None, "METRIC",
     [("GHG_S1_TCO2E", "FULL"), ("GHG_S2_LB_TCO2E", "FULL"), ("GHG_S2_MB_TCO2E", "FULL"), ("GHG_S3_TOTAL", "PARTIAL")], None),
    ("ESRS_E1", "E1-6.53", "GHG intensity per net revenue", None, None, None, None, "METRIC", [("GHG_INTENSITY_REV", "FULL")], None),
    ("ESRS_E1", "E1-9", "Anticipated financial effects from physical risks", None, None, None, None, "NARRATIVE", [("NARR.CLIMATE", "PARTIAL")], None),
]


def _with_social(base: list[tuple]) -> list[tuple]:
    """Add the BRSR social and governance tables (WS6): a disclosure per table, mapped to every figure it shows.
    A table answering a disclosure already listed adds its figures after the ones already mapped (so the BRSR Core
    attributes keep theirs); the GRI disclosures each table answers are mapped the same way."""
    from .social import catalog as SC

    out = [list(d) for d in base]
    index = {(d[0], d[1]): d for d in out}
    for t in SC.TABLES:
        codes = SC.report_codes(t)
        key = ("BRSR", t.brsr)
        if key in index:
            d = index[key]
            d[8] = list(d[8]) + [(c, "FULL") for c in codes if c not in {rc for rc, _ in d[8]}]
            d[9] = d[9] or t.xbrl
        else:
            sec, pr = ("A", None) if t.principle == "A" else ("C", t.principle)
            new = ["BRSR", t.brsr, SC.pick(t.title, "en"), sec, pr, t.indicator, None, "METRIC", [(c, "FULL") for c in codes], t.xbrl]
            # before the principle's narrative (Section A: after its last table)
            anchor = ("BRSR", "A.II.NARRATIVE") if t.principle == "A" else ("BRSR", f"C.{t.principle}.NARRATIVE")
            at = next((i for i, d in enumerate(out) if (d[0], d[1]) == anchor), len(out))
            out.insert(at, new)
            index[key] = new
        for g in t.gri:
            gk = ("GRI", g)
            if gk in index:
                d = index[gk]
                d[8] = list(d[8]) + [(c, "PARTIAL" if d[8] else "FULL") for c in codes if c not in {rc for rc, _ in d[8]}]
            else:
                new = ["GRI", g, SC.GRI_TITLES.get(g, g), None, None, None, None, "METRIC", [(c, "FULL") for c in codes], None]
                last = max(i for i, d in enumerate(out) if d[0] == "GRI")
                out.insert(last + 1, new)
                index[gk] = new
    # BRSR rows in question order within each principle: essential, leadership, then the narrative
    slots = [i for i, d in enumerate(out) if d[0] == "BRSR"]
    ordered = sorted((out[i] for i in slots), key=lambda d: _brsr_order(d[1]))
    for i, d in zip(slots, ordered):
        out[i] = d
    return [tuple(d) for d in out]


def _brsr_order(code: str) -> tuple:
    parts = code.split(".")
    sec = "ABC".index(parts[0])
    if sec == 1:
        return (sec, 0, 0, 0, "")
    if parts[1] == "VC":
        return (sec, 99, 0, 0, "")
    pr = int(parts[1][1:]) if sec == 2 else 0
    m = re.match(r"([EL]?)(\d+)([a-z]?)$", parts[-1])
    if m is None:
        return (sec, pr, 2, 0, "")
    return (sec, pr, 1 if m.group(1) == "L" else 0, int(m.group(2)), m.group(3))


_D = _with_social(_BASE)

FRAMEWORK_LABELS = {
    "BRSR": "BRSR (SEBI)", "BRSR_CORE": "BRSR Core", "GRI": "GRI Standards", "SASB": "SASB — Apparel, Accessories & Footwear",
    "ISSB_S2": "IFRS S2 (ISSB) / TCFD", "CDP": "CDP Climate", "ESRS_E1": "ESRS E1 Climate change",
}

NARRATIVE_SLOTS = sorted({rc for d in _D for rc, _ in d[8] if rc.startswith("NARR.")})


async def seed_catalogue(db: AsyncSession) -> int:
    """Idempotent: rebuilds the catalogue (no tenant data lives here)."""
    await db.execute(delete(DisclosureMapping))
    await db.execute(delete(FrameworkDisclosure))
    n = 0
    for i, (fw, code, title, sec, pr, cls, core, kind, maps, xe) in enumerate(_D):
        d = FrameworkDisclosure(framework=fw, code=code, title=title, section=sec, principle=pr, indicatorClass=cls,
                                isCore=core is not None, coreAttribute=core, valueKind=kind, xbrlElement=xe, sortOrder=i)
        db.add(d)
        await db.flush()
        for rc, cov in maps:
            db.add(DisclosureMapping(disclosureId=d.id, resultCode=rc, coverage=cov))
        n += 1
    # BRSR Core view = the Core-tagged BRSR disclosures, one per attribute
    for attr, (title, codes) in CORE_ATTRIBUTES.items():
        d = FrameworkDisclosure(framework="BRSR_CORE", code=f"CORE.{attr}", title=f"Attribute {attr} — {title}",
                                isCore=True, coreAttribute=attr, valueKind="METRIC", sortOrder=1000 + attr)
        db.add(d)
        await db.flush()
        for rc in codes:
            db.add(DisclosureMapping(disclosureId=d.id, resultCode=rc, coverage="FULL"))
        n += 1
    await db.flush()
    return n


async def source_badges(db: AsyncSession, record_ids: set[str]) -> dict[str, str]:
    if not record_ids:
        return {}
    out: dict[str, str] = {}
    ids = list(record_ids)
    for i in range(0, len(ids), 5000):
        rows = (await db.execute(select(EsgActivityRecord.id, EsgActivityRecord.sourceType).where(EsgActivityRecord.id.in_(ids[i:i + 5000])))).all()
        out.update({r[0]: r[1] for r in rows})
    return out


async def runs_for_fys(db: AsyncSession, partition: str, fys: list[str], kinds=("FINAL", "RESTATEMENT")) -> dict[str, str]:
    """The latest FINAL / RESTATEMENT run that actually calculated each FY.

    A calculation may be run for a subset of FYs (e.g. a restatement of one
    FY). Taking simply the newest run would then hide every other FY, so each
    FY reads the newest run whose ``totalsJson.fys`` includes it (a run without
    that list is taken to cover every FY)."""
    out: dict[str, str] = {}
    # only the run ids and their FY list — totalsJson itself is large
    runs = (await db.execute(select(EsgCalculationRun.id, EsgCalculationRun.totalsJson["fys"]).where(
        EsgCalculationRun.partition == partition, EsgCalculationRun.kind.in_(kinds))
        .order_by(EsgCalculationRun.createdAt.desc()).limit(200))).all()
    for fy in fys:
        for rid, covered in runs:
            if not covered or fy in covered:
                out[fy] = rid
                break
    return out


async def result_sources(db: AsyncSession, result_ids: list[str]) -> dict[str, list[str]]:
    """Distinct source types (METER/BILL/MODULE/IMPORT/MANUAL/API) of the
    records behind each result, resolved inside Postgres so the (large)
    inputRecordIds arrays never travel to the API process."""
    # calc results are immutable once written, so their source set never changes:
    # cache per result id (a new calculation run produces new ids).
    missing = [r for r in result_ids if r not in _SOURCES_CACHE]
    if missing:
        _SOURCES_CACHE.update(await _result_sources_sql(db, missing))
        for r in missing:
            _SOURCES_CACHE.setdefault(r, [])
    if len(_SOURCES_CACHE) > 50_000:
        _SOURCES_CACHE.clear()
    return {r: _SOURCES_CACHE.get(r, []) for r in result_ids}


_SOURCES_CACHE: dict[str, list[str]] = {}


async def _result_sources_sql(db: AsyncSession, result_ids: list[str]) -> dict[str, list[str]]:
    if not result_ids:
        return {}
    q = text('''
        SELECT r.id, array_agg(DISTINCT a."sourceType") AS srcs
        FROM "EsgCalcResult" r
        CROSS JOIN LATERAL json_array_elements_text(COALESCE(r."inputRecordIds", '[]'::json)) AS x(rid)
        JOIN "EsgActivityRecord" a ON a.id = x.rid
        WHERE r.id IN :ids
        GROUP BY r.id
    ''').bindparams(bindparam("ids", expanding=True))
    return {rid: sorted(s for s in (srcs or []) if s) for rid, srcs in (await db.execute(q, {"ids": list(result_ids)})).all()}


async def framework_view(db: AsyncSession, partition: str, framework: str, run_id: str | None, fys: list[str],
                         run_ids: dict[str, str] | None = None) -> dict:
    """Rows for one framework, each figure for each FY with lineage + source badges.

    ``run_ids`` maps FY -> calculation run (see ``runs_for_fys``); without it
    every FY reads ``run_id``."""
    discs = (await db.execute(select(FrameworkDisclosure).where(FrameworkDisclosure.framework == framework)
                              .order_by(FrameworkDisclosure.sortOrder))).scalars().all()
    maps = defaultdict(list)
    for m in (await db.execute(select(DisclosureMapping).where(DisclosureMapping.disclosureId.in_([d.id for d in discs])))).scalars():
        maps[m.disclosureId].append(m)
    results: dict[tuple[str, str], EsgCalcResult] = {}
    if run_ids is None:
        run_ids = {fy: run_id for fy in fys} if run_id else {}
    if run_ids:
        codes = {m.resultCode for ms in maps.values() for m in ms if not m.resultCode.startswith("NARR.")}
        for r in (await db.execute(select(EsgCalcResult).options(defer(EsgCalcResult.inputRecordIds), defer(EsgCalcResult.factorIds)).where(
            EsgCalcResult.runId.in_(set(run_ids.values())), EsgCalcResult.plantId.is_(None), EsgCalcResult.periodMonth.is_(None),
            EsgCalcResult.resultCode.in_(codes), EsgCalcResult.fy.in_(fys),
        ))).scalars():
            if run_ids.get(r.fy) == r.runId:
                results[(r.resultCode, r.fy)] = r
    narr = {(n.slotKey, n.fy): n for n in (await db.execute(select(EsgNarrative).where(EsgNarrative.partition == partition))).scalars()}
    srcs_by_result = await result_sources(db, [r.id for r in results.values()])

    rows, cov_count = [], defaultdict(int)
    for d in discs:
        figures, any_value, all_value, partial = [], False, True, False
        for m in maps[d.id]:
            if m.coverage == "PARTIAL":
                partial = True
            if m.resultCode.startswith("NARR."):
                per_fy = {}
                for fy in fys:
                    n = narr.get((m.resultCode, fy))
                    per_fy[fy] = {"text": n.text if n else None, "status": n.status if n else "EMPTY",
                                  "aiAssisted": n.aiAssisted if n else False, "narrativeId": n.id if n else None}
                # covered only when approved for the year being reported, and not a placeholder: an approved
                # text from an earlier year does not make this year's disclosure written
                latest = per_fy.get(fys[-1]) or {}
                has = latest.get("status") == "APPROVED" and not has_placeholder(latest.get("text"))
                any_value |= has
                all_value &= has
                figures.append({"resultCode": m.resultCode, "kind": "NARRATIVE", "coverage": m.coverage, "byFy": per_fy})
                continue
            per_fy = {}
            for fy in fys:
                r = results.get((m.resultCode, fy))
                srcs = srcs_by_result.get(r.id, []) if r else []
                per_fy[fy] = None if r is None else {
                    "resultId": r.id, "value": r.value, "unit": r.unit, "computable": r.computable, "note": r.note, "sources": srcs,
                }
            latest = per_fy.get(fys[-1])
            has = bool(latest and latest["computable"])
            any_value |= has
            all_value &= has
            figures.append({"resultCode": m.resultCode, "label": RESULTS.get(m.resultCode, (m.resultCode, "", ""))[0],
                            "kind": "METRIC", "coverage": m.coverage, "byFy": per_fy})
        if not maps[d.id]:
            coverage = "NOT_COVERED"
        elif all_value and not partial:
            coverage = "FULL"
        elif any_value:
            coverage = "PARTIAL"
        else:
            coverage = "NOT_COVERED"
        cov_count[coverage] += 1
        rows.append({"id": d.id, "code": d.code, "title": d.title, "section": d.section, "principle": d.principle,
                     "indicatorClass": d.indicatorClass, "isCore": d.isCore, "coreAttribute": d.coreAttribute,
                     "valueKind": d.valueKind, "xbrlElement": d.xbrlElement, "coverage": coverage, "figures": figures})
    return {"framework": framework, "label": FRAMEWORK_LABELS.get(framework, framework), "fys": fys,
            "runId": run_ids.get(fys[-1]) if fys else run_id, "runIds": run_ids,
            "coverage": dict(cov_count), "rows": rows}


PLACEHOLDER = re.compile(r"\(\s*TODO\b|\bTBD\b|\[\s*(?:name|insert|todo)[^\]]*\]|lorem ipsum", re.I)


def has_placeholder(text: str | None) -> bool:
    """Text still holding a placeholder ("(TODO: name)", "TBD", "[insert …]") is not ready to file."""
    return bool(text and PLACEHOLDER.search(text))


def disclosures_using(result_code: str) -> list[dict]:
    """Every framework disclosure mapped to a calculated result."""
    return [{"framework": fw, "code": code, "title": title} for (fw, code, title, *rest) in _D
            if any(rc == result_code for rc, _coverage in rest[5])]
