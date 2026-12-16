"""Higg FEM imports (WS4). File-based: a CSV or Excel export from the Higg platform, read
with a column template the company can change, since exports differ by year and by who ran
them. No API access is assumed.

Each facility row becomes an assessment for a value-chain partner (through the company's
facility map) and a year:

* it waits for a reviewer (``SUBMITTED``), with checks like the other review queues;
* it offers its figures to the supplier's questionnaire (``EsgSupplierPrefill``), so the
  supplier confirms rather than re-types; offering is not accepting;
* once accepted, the partner's supplier-specific Scope 3 figure becomes its facilities'
  Scope 1 + 2 × the share of their output made for the company. A verified assessment
  (vFEM) outranks a self-assessed one, and scores better on reliability in Scope 3.

The parsing, units and checks here are pure; the functions taking ``db`` file and review.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import models as M
from ..access import EsgCtx, audit
from ..formatting import num
from ..models_apparel import (H_ACCEPTED, H_RETURNED, H_SUBMITTED, H_SUPERSEDED, H_UNMAPPED, SELF_ASSESSED, VERIFIED, EsgHiggAssessment,
                              EsgHiggFacility, EsgHiggImport)
from ..models_quality import REASON_CODES
from ..models_supplier import Q_ACCEPTED, EsgSupplierPrefill

SOURCE = "higg_import"
PREFILL_SOURCE = "HIGG_FEM"
MIN_JUSTIFICATION = 20
BLOCK, WARN, NOTE = "BLOCK", "WARN", "NOTE"

# What a column may be given in, per canonical unit: multiply to get the canonical value.
UNITS: dict[str, dict[str, float]] = {
    "GJ": {"GJ": 1.0, "MWh": 3.6, "kWh": 0.0036},
    "kL": {"kL": 1.0, "m3": 1.0, "m³": 1.0, "L": 0.001, "ML": 1000.0},
    "t": {"t": 1.0, "kg": 0.001},
    "tCO2e": {"tCO2e": 1.0, "kgCO2e": 0.001},
}

# The fields an import reads. Energy is taken in energy units only: converting litres of diesel or
# tonnes of coal needs a calorific value, which the export states and the portal does not guess.
FIELDS: list[dict] = [
    {"key": "higgId", "label": "Higg facility ID", "group": "Facility", "kind": "text", "required": True},
    {"key": "facilityName", "label": "Facility name", "group": "Facility", "kind": "text", "required": True},
    {"key": "country", "label": "Country", "group": "Facility", "kind": "text"},
    {"key": "module", "label": "Module (FEM)", "group": "Facility", "kind": "text"},
    {"key": "year", "label": "Reporting year", "group": "Facility", "kind": "year", "required": True},
    {"key": "verification", "label": "Verification status", "group": "Facility", "kind": "text", "required": True},
    {"key": "elec_grid", "label": "Electricity from the grid", "group": "Energy", "kind": "number", "canonical": "GJ", "renewable": False, "electricity": True},
    {"key": "elec_solar_onsite", "label": "Electricity from on-site solar", "group": "Energy", "kind": "number", "canonical": "GJ", "renewable": True, "electricity": True},
    {"key": "elec_renewable_purchased", "label": "Renewable electricity bought (PPA, green tariff)", "group": "Energy", "kind": "number", "canonical": "GJ",
     "renewable": True, "electricity": True},
    {"key": "fuel_diesel", "label": "Diesel", "group": "Energy", "kind": "number", "canonical": "GJ"},
    {"key": "fuel_natural_gas", "label": "Natural gas", "group": "Energy", "kind": "number", "canonical": "GJ"},
    {"key": "fuel_lpg", "label": "LPG", "group": "Energy", "kind": "number", "canonical": "GJ"},
    {"key": "fuel_coal", "label": "Coal", "group": "Energy", "kind": "number", "canonical": "GJ"},
    {"key": "fuel_biomass", "label": "Biomass", "group": "Energy", "kind": "number", "canonical": "GJ"},
    {"key": "steam_purchased", "label": "Steam bought", "group": "Energy", "kind": "number", "canonical": "GJ"},
    {"key": "water_municipal", "label": "Water from the municipality", "group": "Water", "kind": "number", "canonical": "kL"},
    {"key": "water_ground", "label": "Groundwater", "group": "Water", "kind": "number", "canonical": "kL"},
    {"key": "water_surface", "label": "Surface water", "group": "Water", "kind": "number", "canonical": "kL"},
    {"key": "water_rain", "label": "Rainwater harvested", "group": "Water", "kind": "number", "canonical": "kL"},
    {"key": "water_third_party", "label": "Water bought from third parties (tankers)", "group": "Water", "kind": "number", "canonical": "kL"},
    {"key": "wastewater", "label": "Wastewater discharged", "group": "Wastewater", "kind": "number", "canonical": "kL"},
    {"key": "wastewater_treatment", "label": "Wastewater treatment", "group": "Wastewater", "kind": "text"},
    {"key": "waste_hazardous", "label": "Hazardous waste", "group": "Waste", "kind": "number", "canonical": "t"},
    {"key": "waste_non_hazardous", "label": "Non-hazardous waste", "group": "Waste", "kind": "number", "canonical": "t"},
    {"key": "chem_level", "label": "Chemicals management level", "group": "Chemicals", "kind": "text"},
    {"key": "ghg_scope1", "label": "Scope 1 emissions", "group": "GHG", "kind": "number", "canonical": "tCO2e"},
    {"key": "ghg_scope2", "label": "Scope 2 emissions (location-based)", "group": "GHG", "kind": "number", "canonical": "tCO2e"},
]
BY_KEY = {f["key"]: f for f in FIELDS}

# The column template matching the sample export the portal offers. A company changes the header
# names (and the units of number columns) to match its own export.
DEFAULT_COLUMNS: dict[str, dict] = {
    "higgId": {"header": "Higg Facility ID"}, "facilityName": {"header": "Facility Name"}, "country": {"header": "Country"},
    "module": {"header": "Module"}, "year": {"header": "Reporting Year"}, "verification": {"header": "Verification Status"},
    "elec_grid": {"header": "Electricity - Grid (kWh)", "unit": "kWh"},
    "elec_solar_onsite": {"header": "Electricity - Onsite Solar (kWh)", "unit": "kWh"},
    "elec_renewable_purchased": {"header": "Electricity - Renewable Purchased (kWh)", "unit": "kWh"},
    "fuel_diesel": {"header": "Diesel (GJ)", "unit": "GJ"}, "fuel_natural_gas": {"header": "Natural Gas (GJ)", "unit": "GJ"},
    "fuel_lpg": {"header": "LPG (GJ)", "unit": "GJ"}, "fuel_coal": {"header": "Coal (GJ)", "unit": "GJ"},
    "fuel_biomass": {"header": "Biomass (GJ)", "unit": "GJ"}, "steam_purchased": {"header": "Purchased Steam (GJ)", "unit": "GJ"},
    "water_municipal": {"header": "Water - Municipal (m3)", "unit": "m3"}, "water_ground": {"header": "Water - Groundwater (m3)", "unit": "m3"},
    "water_surface": {"header": "Water - Surface (m3)", "unit": "m3"}, "water_rain": {"header": "Water - Rainwater (m3)", "unit": "m3"},
    "water_third_party": {"header": "Water - Third Party (m3)", "unit": "m3"},
    "wastewater": {"header": "Wastewater Discharged (m3)", "unit": "m3"}, "wastewater_treatment": {"header": "Wastewater Treatment"},
    "waste_hazardous": {"header": "Hazardous Waste (t)", "unit": "t"}, "waste_non_hazardous": {"header": "Non-Hazardous Waste (t)", "unit": "t"},
    "chem_level": {"header": "Chemicals Management Level"},
    "ghg_scope1": {"header": "Scope 1 GHG (tCO2e)", "unit": "tCO2e"}, "ghg_scope2": {"header": "Scope 2 GHG (tCO2e)", "unit": "tCO2e"},
}
DEFAULT_VERIFIED_VALUES = ["Verified", "vFEM", "vFEM Verified", "Verification Complete"]


def template_of(setting: M.EsgTenantSetting | None) -> dict:
    """The company's column template: its own, else the default."""
    own = ((setting.settingsJson or {}) if setting else {}).get("higgColumns") or {}
    cols = {k: {**v} for k, v in DEFAULT_COLUMNS.items()}
    for k, v in (own.get("columns") or {}).items():
        if k in BY_KEY and isinstance(v, dict):
            cols[k] = {"header": (v.get("header") or "").strip() or None, **({"unit": v["unit"]} if v.get("unit") else {})}
    return {"columns": cols, "verifiedValues": own.get("verifiedValues") or DEFAULT_VERIFIED_VALUES}


def check_template(t: dict) -> list[str]:
    """What is wrong with a column template, in words."""
    out = []
    cols = t.get("columns") or {}
    for f in FIELDS:
        c = cols.get(f["key"]) or {}
        if f.get("required") and not (c.get("header") or "").strip():
            out.append(f"{f['label']} needs a column.")
        if f["kind"] == "number" and c.get("header") and c.get("unit") not in UNITS[f["canonical"]]:
            out.append(f"{f['label']}: the unit must be one of {', '.join(UNITS[f['canonical']])}.")
    heads = [(c.get("header") or "").strip().lower() for c in cols.values() if (c.get("header") or "").strip()]
    dup = sorted({h for h in heads if heads.count(h) > 1})
    if dup:
        out.append(f"A column is used for two fields: {', '.join(dup)}.")
    if not [v for v in t.get("verifiedValues") or [] if str(v).strip()]:
        out.append("Say which verification values mean verified.")
    return out


# ── reading a file ──────────────────────────────────────────────────────────
@dataclass
class Row:
    line: int  # the row number in the file, header = 1
    raw: dict
    higg_id: str = ""
    name: str = ""
    country: str | None = None
    module: str = "FEM"
    year: int | None = None
    verification: str = SELF_ASSESSED
    values: dict[str, float] = field(default_factory=dict)  # canonical units
    texts: dict[str, str] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)

    @property
    def payload_hash(self) -> str:
        """The row's content, so the same figures hash the same from a CSV (text) and an XLSX (numbers)."""
        return hashlib.sha256(json.dumps({k: _canon(v) for k, v in self.raw.items()}, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _canon(v) -> str:
    try:
        n = _number(v)
    except ValueError:
        return str(v).strip()
    return "" if n is None else f"{n:.12g}"


def _number(v) -> float | None:
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace(",", "").replace(" ", "")
    if s in ("", "-", "—", "N/A", "n/a", "NA"):
        return None
    return float(s)


def _norm(h: str) -> str:
    return re.sub(r"\s+", " ", str(h or "")).strip().lower()


def read_rows(header: list[str], rows: list[dict], t: dict) -> tuple[list[Row], list[str]]:
    """The facility rows of a file, each with its problems; and what is wrong with the file as a whole."""
    by_head = {_norm(h): h for h in header}
    cols = t["columns"]
    missing = [BY_KEY[k]["label"] + f" ({c['header']})" for k, c in cols.items()
               if BY_KEY[k].get("required") and c.get("header") and _norm(c["header"]) not in by_head]
    if missing:
        return [], [f"The file has no column for: {', '.join(missing)}."]
    present = {k: by_head[_norm(c["header"])] for k, c in cols.items() if c.get("header") and _norm(c["header"]) in by_head}
    if not any(BY_KEY[k]["kind"] == "number" for k in present):
        return [], ["The file has none of the template's figure columns."]
    verified_values = {_norm(v) for v in t["verifiedValues"]}
    out = []
    for i, r in enumerate(rows):
        row = Row(line=i + 2, raw={present[k]: r.get(present[k]) for k in sorted(present)})
        if not any(str(v or "").strip() for v in r.values()):
            continue
        row.higg_id = str(r.get(present["higgId"]) or "").strip()
        row.name = str(r.get(present["facilityName"]) or "").strip()
        if not row.higg_id:
            row.problems.append("No Higg facility ID.")
        if not row.name:
            row.problems.append("No facility name.")
        if "country" in present:
            row.country = str(r.get(present["country"]) or "").strip() or None
        if "module" in present:
            row.module = (str(r.get(present["module"]) or "").strip().upper() or "FEM")
        if row.module not in ("FEM", "FDM"):
            row.problems.append(f"Module {row.module}: only Higg FEM facility data is read here.")
        try:
            y = _number(r.get(present["year"]))
            row.year = int(y) if y is not None else None
        except ValueError:
            row.year = None
        if row.year is None or not 2015 <= row.year <= 2100:
            row.problems.append(f"Reporting year {r.get(present['year'])!r} is not a year.")
        row.verification = VERIFIED if _norm(r.get(present["verification"]) or "") in verified_values else SELF_ASSESSED
        for k, h in present.items():
            f = BY_KEY[k]
            if f["kind"] == "text" and k not in ("higgId", "facilityName", "country", "module", "verification"):
                s = str(r.get(h) or "").strip()
                if s:
                    row.texts[k] = s
            elif f["kind"] == "number":
                try:
                    v = _number(r.get(h))
                except ValueError:
                    row.problems.append(f"{f['label']}: {r.get(h)!r} is not a number.")
                    continue
                if v is not None:
                    row.values[k] = round(v * UNITS[f["canonical"]][cols[k]["unit"]], 6)
        out.append(row)
    return out, []


def fy_for(year: int) -> str:
    """A calendar reporting year is reported in the financial year it mostly falls in: 2025 (Jan–Dec) → FY 2025-26 (9 of 12 months)."""
    return f"FY {year}-{(year + 1) % 100:02d}"


def totals(values: dict[str, float], texts: dict[str, str]) -> dict:
    """The figures an assessment keeps, from the values by source."""
    def total(group: str) -> float | None:
        vs = [v for k, v in values.items() if BY_KEY[k].get("group") == group]
        return round(sum(vs), 6) if vs else None
    elec = [k for k in values if BY_KEY[k].get("electricity")]
    elec_total = sum(values[k] for k in elec)
    ren = sum(values[k] for k in elec if BY_KEY[k].get("renewable"))
    waste = [values[k] for k in ("waste_hazardous", "waste_non_hazardous") if k in values]
    return {
        "energyGj": total("Energy"), "renewableElecPct": round(ren * 100 / elec_total, 2) if elec_total > 0 else None,
        "waterKl": total("Water"), "wastewaterKl": values.get("wastewater"), "wasteT": round(sum(waste), 6) if waste else None,
        "hazardousWasteT": values.get("waste_hazardous"), "chemLevel": texts.get("chem_level"),
        "s1Tco2e": values.get("ghg_scope1"), "s2Tco2e": values.get("ghg_scope2"),
    }


@dataclass
class Check:
    rule: str
    severity: str
    message: str

    def as_dict(self) -> dict:
        return {"rule": self.rule, "severity": self.severity, "message": self.message}


def checks(a: EsgHiggAssessment, previous: EsgHiggAssessment | None, share: float | None) -> list[Check]:
    """What a reviewer should look at before accepting an assessment."""
    out: list[Check] = []
    neg = [BY_KEY[k]["label"] for k, v in (a.figuresJson.get("values") or {}).items() if v < 0]
    if neg:
        out.append(Check("NEGATIVE", BLOCK, f"Below zero: {', '.join(neg)}."))
    if a.s1Tco2e is None or a.s2Tco2e is None:
        out.append(Check("NO_GHG", WARN, "The export has no Scope 1 or Scope 2 figure, so this assessment cannot set the supplier's Scope 3."))
    elif share is None:
        out.append(Check("NO_SHARE", WARN, "No share of the facility's output is recorded for the company: set it on the facility map, "
                                           "or accept the supplier's questionnaire answer, before Scope 3 can use this assessment."))
    start = int(a.fy[3:7])
    if a.assessmentYear < start - 1:
        out.append(Check("OLD_DATA", WARN, f"Reporting year {a.assessmentYear} is more than a year before {a.fy}."))
    if previous is not None:
        for label, cur, old in (("Energy", a.energyGj, previous.energyGj), ("Water withdrawal", a.waterKl, previous.waterKl),
                                ("Scope 1 + 2", _s12(a), _s12(previous))):
            if cur is not None and old and (cur / old > 1.5 or cur / old < 1 / 1.5):
                out.append(Check("YEAR_ON_YEAR", WARN, f"{label} moved from {num(old, 1)} to {num(cur, 1)} against reporting year "
                                                        f"{previous.assessmentYear} ({num((cur - old) * 100 / old, 0)}%)."))
    if a.verification == SELF_ASSESSED:
        out.append(Check("SELF_ASSESSED", NOTE, "Self-assessed, not verified: a verified figure for this supplier ranks above it."))
    return out


def _s12(a: EsgHiggAssessment) -> float | None:
    return None if a.s1Tco2e is None or a.s2Tco2e is None else a.s1Tco2e + a.s2Tco2e


# ── filing an import ────────────────────────────────────────────────────────
async def facility_map(db: AsyncSession, partition: str) -> dict[str, EsgHiggFacility]:
    return {f.higgId: f for f in (await db.execute(select(EsgHiggFacility).where(EsgHiggFacility.partition == partition))).scalars()}


async def partner_for(db: AsyncSession, partition: str, code: str | None, fy: str) -> M.ValueChainPartner | None:
    if not code:
        return None
    return (await db.execute(select(M.ValueChainPartner).where(M.ValueChainPartner.partition == partition, M.ValueChainPartner.code == code,
                                                                M.ValueChainPartner.fyLabel == fy))).scalars().first()


async def run_import(db: AsyncSession, ctx: EsgCtx, *, file_name: str, sha: str, evidence_id: str | None, header: list[str], rows: list[dict],
                     t: dict, fy: str | None, now: datetime) -> EsgHiggImport:
    """File every facility row of an export. A row already imported unchanged is skipped; a changed one
    replaces the assessment still waiting for review."""
    imp = EsgHiggImport(partition=ctx.partition, fileName=file_name, evidenceId=evidence_id, sha256=sha, columnsJson=t, uploadedById=ctx.user.id,
                        createdAt=now)
    db.add(imp)
    await db.flush()
    parsed, file_problems = read_rows(header, rows, t)
    problems: list[dict] = [{"row": None, "message": p} for p in file_problems]
    fmap = await facility_map(db, ctx.partition)
    touched: set[tuple[str, str]] = set()
    for r in parsed:
        imp.rowsRead += 1
        if r.problems:
            imp.rejected += 1
            problems.append({"row": r.line, "higgId": r.higg_id or None, "message": " ".join(r.problems)})
            continue
        imp.module = r.module
        year_fy = fy or fy_for(r.year)
        f = fmap.get(r.higg_id)
        if f is None:
            f = EsgHiggFacility(partition=ctx.partition, higgId=r.higg_id, facilityName=r.name, country=r.country, updatedById=ctx.user.id)
            db.add(f)
            fmap[r.higg_id] = f
        h = r.payload_hash
        same = (await db.execute(select(EsgHiggAssessment).where(
            EsgHiggAssessment.partition == ctx.partition, EsgHiggAssessment.higgId == r.higg_id, EsgHiggAssessment.assessmentYear == r.year,
            EsgHiggAssessment.rawPayloadHash == h, EsgHiggAssessment.status.not_in([H_RETURNED, H_SUPERSEDED])))).scalars().first()
        if same is not None:
            imp.duplicates += 1
            continue
        p = await partner_for(db, ctx.partition, f.partnerCode, year_fy)
        a = EsgHiggAssessment(
            partition=ctx.partition, importId=imp.id, higgId=r.higg_id, facilityName=r.name, partnerCode=f.partnerCode, partnerId=p.id if p else None,
            fy=year_fy, module=r.module, assessmentYear=r.year, verification=r.verification,
            status=H_SUBMITTED if p else H_UNMAPPED, figuresJson={"values": r.values, "texts": r.texts}, **totals(r.values, r.texts),
            sourceType=SOURCE, sourceRef=f"{file_name}#row {r.line}", evidenceIds=[evidence_id] if evidence_id else [], ingestedById=ctx.user.id,
            ingestedAt=now, extractionConfidence=None, rawPayloadHash=h, createdAt=now)
        db.add(a)
        await db.flush()
        if p is None:
            imp.unmapped += 1
            problems.append({"row": r.line, "higgId": r.higg_id, "message": (
                f"{r.name} ({r.higg_id}) is not mapped to a partner yet." if not f.partnerCode else
                f"{f.partnerCode} has no partner record for {year_fy}.")})
            continue
        await _supersede_waiting(db, a)
        a.checksJson = [c.as_dict() for c in checks(a, await _previous(db, a), await share_for(db, a, f))]
        imp.filed += 1
        touched.add((p.code, year_fy))
    for code, y in sorted(touched):
        await refresh_prefill(db, ctx.partition, code, y, now)
    imp.problemsJson = problems
    await audit(db, ctx.partition, ctx.user, "HIGG_IMPORT", "EsgHiggImport", imp.id,
                {"fileName": file_name, "sha256": sha, "rows": imp.rowsRead, "filed": imp.filed, "unmapped": imp.unmapped,
                 "rejected": imp.rejected, "duplicates": imp.duplicates})
    return imp


async def _supersede_waiting(db: AsyncSession, a: EsgHiggAssessment) -> None:
    """A newer export of the same facility and year replaces the one still waiting for review."""
    for o in (await db.execute(select(EsgHiggAssessment).where(
            EsgHiggAssessment.partition == a.partition, EsgHiggAssessment.higgId == a.higgId, EsgHiggAssessment.assessmentYear == a.assessmentYear,
            EsgHiggAssessment.id != a.id, EsgHiggAssessment.status.in_([H_SUBMITTED, H_UNMAPPED])))).scalars():
        o.status = H_SUPERSEDED


async def _previous(db: AsyncSession, a: EsgHiggAssessment) -> EsgHiggAssessment | None:
    """The facility's latest accepted assessment of an earlier reporting year."""
    return (await db.execute(select(EsgHiggAssessment).where(
        EsgHiggAssessment.partition == a.partition, EsgHiggAssessment.higgId == a.higgId, EsgHiggAssessment.assessmentYear < a.assessmentYear,
        EsgHiggAssessment.status == H_ACCEPTED).order_by(EsgHiggAssessment.assessmentYear.desc()))).scalars().first()


async def share_for(db: AsyncSession, a: EsgHiggAssessment, f: EsgHiggFacility | None) -> float | None:
    """The share of the facility's output made for the company: the facility map's, else the supplier's
    accepted questionnaire answer for the year."""
    if f is not None and f.sharePct is not None:
        return f.sharePct
    if not a.partnerId:
        return None
    row = (await db.execute(select(M.SupplierResponse.numericValue).join(M.SupplierQuestionnaire, M.SupplierQuestionnaire.id == M.SupplierResponse.questionnaireId)
                            .where(M.SupplierQuestionnaire.partnerId == a.partnerId, M.SupplierQuestionnaire.status == Q_ACCEPTED,
                                   M.SupplierResponse.questionCode == "SHARE_OUTPUT_PCT", M.SupplierResponse.numericValue.is_not(None))
                            .order_by(M.SupplierQuestionnaire.reviewedAt.desc()))).first()
    return row[0] if row else None


# ── pre-filling the questionnaire ───────────────────────────────────────────
def prefill_values(items: list[EsgHiggAssessment]) -> dict[str, tuple[float | None, str | None]]:
    """Questionnaire answers from a partner's facilities for a year: totals across facilities."""
    def add(attr: str) -> float | None:
        vs = [getattr(a, attr) for a in items]
        return round(sum(vs), 3) if vs and all(v is not None for v in vs) else None
    s12 = [_s12(a) for a in items]
    elec = [(a.figuresJson.get("values") or {}) for a in items]
    e_tot = sum(v for d in elec for k, v in d.items() if BY_KEY.get(k, {}).get("electricity"))
    e_ren = sum(v for d in elec for k, v in d.items() if BY_KEY.get(k, {}).get("electricity") and BY_KEY[k].get("renewable"))
    out: dict[str, tuple[float | None, str | None]] = {
        "S1S2_TCO2E": (round(sum(s12), 3) if s12 and all(v is not None for v in s12) else None, None),
        "ENERGY_GJ": (add("energyGj"), None), "WATER_KL": (add("waterKl"), None), "WASTE_T": (add("wasteT"), None),
        "RENEWABLE_PCT": (round(e_ren * 100 / e_tot, 2) if e_tot > 0 else None, None),
    }
    if items and all(a.verification == VERIFIED for a in items) and out["S1S2_TCO2E"][0] is not None:
        years = ", ".join(sorted({str(a.assessmentYear) for a in items}))
        out["S1S2_VERIFIED"] = (None, f"Yes — verified Higg FEM ({years})")
    return {k: v for k, v in out.items() if v[0] is not None or v[1] is not None}


async def refresh_prefill(db: AsyncSession, partition: str, partner_code: str, fy: str, now: datetime) -> int:
    """Offer the partner's Higg figures for the year to its questionnaire: from the assessments
    waiting for review or accepted (a returned one is withdrawn)."""
    items = (await db.execute(select(EsgHiggAssessment).where(
        EsgHiggAssessment.partition == partition, EsgHiggAssessment.partnerCode == partner_code, EsgHiggAssessment.fy == fy,
        EsgHiggAssessment.status.in_([H_SUBMITTED, H_ACCEPTED])).order_by(EsgHiggAssessment.higgId))).scalars().all()
    # one assessment per facility: the accepted one unless a newer one waits
    latest: dict[str, EsgHiggAssessment] = {}
    for a in items:
        cur = latest.get(a.higgId)
        if cur is None or (a.assessmentYear, a.createdAt) > (cur.assessmentYear, cur.createdAt):
            latest[a.higgId] = a
    vals = prefill_values(list(latest.values()))
    P = EsgSupplierPrefill
    have = {r.questionCode: r for r in (await db.execute(select(P).where(P.partition == partition, P.partnerCode == partner_code, P.fy == fy,
                                                                          P.source == PREFILL_SOURCE))).scalars()}
    verified = bool(latest) and all(a.verification == VERIFIED for a in latest.values())
    ref = " · ".join(f"Higg {a.module} {a.assessmentYear} {a.higgId}{' (verified)' if a.verification == VERIFIED else ''}"
                     for a in sorted(latest.values(), key=lambda a: a.higgId))
    for code, row in have.items():
        if code not in vals:
            await db.delete(row)
    for code, (n, text) in vals.items():
        row = have.get(code)
        if row is None:
            db.add(P(partition=partition, partnerCode=partner_code, fy=fy, questionCode=code, numericValue=n, answer=text, source=PREFILL_SOURCE,
                     sourceRef=ref[:250], verified=verified, createdAt=now))
        else:
            row.numericValue, row.answer, row.sourceRef, row.verified = n, text, ref[:250], verified
    await db.flush()
    return len(vals)


# ── mapping and review ──────────────────────────────────────────────────────
async def map_facility(db: AsyncSession, ctx: EsgCtx, higg_id: str, partner_code: str | None, share: float | None, now: datetime) -> dict:
    """Tie a facility to a partner (or untie it) and set the company's share of its output. Its assessments
    waiting for a partner are filed; ones waiting for review move with it."""
    fmap = await facility_map(db, ctx.partition)
    f = fmap.get(higg_id)
    if f is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such Higg facility")
    code = (partner_code or "").strip() or None
    if code and not (await db.execute(select(M.ValueChainPartner.id).where(M.ValueChainPartner.partition == ctx.partition,
                                                                            M.ValueChainPartner.code == code))).first():
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"There is no value-chain partner {code}.")
    if share is not None and not 0 < share <= 100:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "The share of output is a percentage above 0 and at most 100.")
    before = {"partnerCode": f.partnerCode, "sharePct": f.sharePct}
    old_code = f.partnerCode
    f.partnerCode, f.sharePct, f.updatedById = code, share, ctx.user.id
    filed = 0
    touched: set[tuple[str, str]] = set()
    for a in (await db.execute(select(EsgHiggAssessment).where(EsgHiggAssessment.partition == ctx.partition, EsgHiggAssessment.higgId == higg_id,
                                                               EsgHiggAssessment.status.in_([H_UNMAPPED, H_SUBMITTED])))).scalars().all():
        if a.partnerCode:
            touched.add((a.partnerCode, a.fy))
        p = await partner_for(db, ctx.partition, code, a.fy)
        a.partnerCode, a.partnerId = code, p.id if p else None
        if p is None:
            a.status = H_UNMAPPED
            continue
        if a.status == H_UNMAPPED:
            await _supersede_waiting(db, a)
            filed += 1
        a.status = H_SUBMITTED
        a.checksJson = [c.as_dict() for c in checks(a, await _previous(db, a), await share_for(db, a, f))]
        touched.add((code, a.fy))
    await db.flush()  # the prefill reads the assessments back
    for c, y in sorted(touched):
        await refresh_prefill(db, ctx.partition, c, y, now)
    await audit(db, ctx.partition, ctx.user, "HIGG_FACILITY_MAP", "EsgHiggFacility", f.id, {"higgId": higg_id, "filed": filed, "was": old_code},
                before=before, after={"partnerCode": code, "sharePct": share})
    return {"higgId": higg_id, "partnerCode": code, "sharePct": share, "filed": filed}


async def _reviewable(db: AsyncSession, ctx: EsgCtx, aid: str) -> EsgHiggAssessment:
    a = await db.get(EsgHiggAssessment, aid)
    if a is None or a.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No such Higg assessment")
    if a.status != H_SUBMITTED:
        raise HTTPException(status.HTTP_409_CONFLICT, {"code": "NOT_WAITING", "message": f"This assessment is {a.status.lower()}, not waiting for review."})
    return a


async def accept(db: AsyncSession, ctx: EsgCtx, aid: str, comment: str | None, reason: str | None, justification: str | None,
                 now: datetime) -> dict:
    """Accept an assessment. Past a blocking check only with a reason and a written justification.
    The partner's Scope 3 figure becomes the sum over its accepted facilities for the year."""
    a = await _reviewable(db, ctx, aid)
    fmap = await facility_map(db, ctx.partition)
    share = await share_for(db, a, fmap.get(a.higgId))
    found = checks(a, await _previous(db, a), share)
    blocks = [c for c in found if c.severity == BLOCK]
    just = (justification or "").strip()
    if blocks and (reason not in REASON_CODES or len(just) < MIN_JUSTIFICATION):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, {
            "code": "JUSTIFICATION_REQUIRED", "flags": [c.as_dict() for c in blocks],
            "message": "This assessment has a blocking check. " + ("Choose a reason: " + ", ".join(REASON_CODES.values()) + "."
                                                                   if reason not in REASON_CODES else
                                                                   f"Explain why it is right in at least {MIN_JUSTIFICATION} characters.")})
    for o in (await db.execute(select(EsgHiggAssessment).where(
            EsgHiggAssessment.partition == a.partition, EsgHiggAssessment.higgId == a.higgId, EsgHiggAssessment.fy == a.fy,
            EsgHiggAssessment.status == H_ACCEPTED))).scalars():
        o.status = H_SUPERSEDED  # the facility's newer accepted assessment for the year replaces the older
    a.status, a.reviewedById, a.reviewedAt, a.reviewNote = H_ACCEPTED, ctx.user.id, now, (comment or "").strip()[:2000] or None
    a.checksJson = [c.as_dict() for c in found]
    if blocks:
        a.reasonCode, a.justification = reason, just
    a.sharePct = share
    a.allocatedTco2e = round(_s12(a) * share / 100, 3) if _s12(a) is not None and share is not None else None
    await db.flush()
    effect = await apply_scope3(db, ctx, a)
    await refresh_prefill(db, ctx.partition, a.partnerCode, a.fy, now)
    await audit(db, ctx.partition, ctx.user, "HIGG_ACCEPT", "EsgHiggAssessment", a.id,
                {"higgId": a.higgId, "partnerCode": a.partnerCode, "fy": a.fy, "verification": a.verification, "comment": a.reviewNote,
                 "overridden": [c.rule for c in blocks], **({"scope3": effect} if effect else {})},
                before={"status": H_SUBMITTED}, after={"status": H_ACCEPTED},
                reason=f"{REASON_CODES[reason]}: {just}" if blocks else None)
    return {"status": a.status, "overridden": [c.rule for c in blocks], "scope3": effect}


async def apply_scope3(db: AsyncSession, ctx: EsgCtx, a: EsgHiggAssessment) -> dict | None:
    """The partner's facilities accepted for the year, allocated by share, as its supplier-specific Scope 3."""
    from ..suppliers.service import set_supplier_figure

    if a.allocatedTco2e is None or not a.partnerId:
        return None
    p = await db.get(M.ValueChainPartner, a.partnerId)
    rows = (await db.execute(select(EsgHiggAssessment).where(
        EsgHiggAssessment.partition == a.partition, EsgHiggAssessment.partnerId == a.partnerId, EsgHiggAssessment.status == H_ACCEPTED,
        EsgHiggAssessment.allocatedTco2e.is_not(None)).order_by(EsgHiggAssessment.higgId))).scalars().all()
    value = round(sum(r.allocatedTco2e for r in rows), 3)
    verified = all(r.verification == VERIFIED for r in rows)
    return await set_supplier_figure(db, ctx, p, value, source=SOURCE, verified=verified, ref=f"higg:{p.code}:{p.fyLabel}", cause_id=a.id,
                                     detail={"assessments": [r.id for r in rows], "facilities": [r.higgId for r in rows],
                                             "allocatedBy": "share of output"})


async def return_(db: AsyncSession, ctx: EsgCtx, aid: str, comment: str, now: datetime) -> dict:
    """Send an assessment back (a wrong facility, a figure the reviewer does not trust). Its figures are
    no longer offered to the supplier."""
    a = await _reviewable(db, ctx, aid)
    a.status, a.reviewedById, a.reviewedAt, a.reviewNote = H_RETURNED, ctx.user.id, now, comment.strip()[:2000]
    await db.flush()
    if a.partnerCode:
        await refresh_prefill(db, ctx.partition, a.partnerCode, a.fy, now)
    await audit(db, ctx.partition, ctx.user, "HIGG_RETURN", "EsgHiggAssessment", a.id, {"higgId": a.higgId, "comment": a.reviewNote},
                before={"status": H_SUBMITTED}, after={"status": H_RETURNED})
    return {"status": a.status}


def assessment_out(a: EsgHiggAssessment, names: dict | None = None, partner_names: dict | None = None) -> dict:
    return {"id": a.id, "importId": a.importId, "higgId": a.higgId, "facilityName": a.facilityName, "partnerCode": a.partnerCode,
            "partnerName": (partner_names or {}).get(a.partnerCode or ""), "partnerId": a.partnerId, "fy": a.fy, "module": a.module,
            "assessmentYear": a.assessmentYear, "verification": a.verification, "status": a.status,
            "energyGj": a.energyGj, "renewableElecPct": a.renewableElecPct, "waterKl": a.waterKl, "wastewaterKl": a.wastewaterKl,
            "wasteT": a.wasteT, "hazardousWasteT": a.hazardousWasteT, "chemLevel": a.chemLevel, "s1Tco2e": a.s1Tco2e, "s2Tco2e": a.s2Tco2e,
            "bySource": [{"key": k, "label": BY_KEY[k]["label"], "group": BY_KEY[k]["group"], "value": v, "unit": BY_KEY[k]["canonical"]}
                         for k, v in (a.figuresJson.get("values") or {}).items() if k in BY_KEY],
            "texts": a.figuresJson.get("texts") or {}, "checks": a.checksJson or [], "sharePct": a.sharePct, "allocatedTco2e": a.allocatedTco2e,
            "reviewedBy": (names or {}).get(a.reviewedById or ""), "reviewedAt": a.reviewedAt.isoformat() if a.reviewedAt else None,
            "reviewNote": a.reviewNote, "reasonCode": a.reasonCode, "justification": a.justification,
            "provenance": {"sourceType": a.sourceType, "sourceRef": a.sourceRef, "evidenceIds": a.evidenceIds or [], "ingestedAt": a.ingestedAt.isoformat()
                           if a.ingestedAt else None, "extractionConfidence": a.extractionConfidence, "rawPayloadHash": a.rawPayloadHash}}


# ── a sample export ─────────────────────────────────────────────────────────
SAMPLE_FACILITIES = [
    # Generated, fictional facilities: not real Higg IDs or companies. Scope 1 and 2 are worked out from the
    # energy columns for this sample only (IPCC 2006 default fuel factors; one grid factor, location-based).
    ("HG-DEMO-10001", "Demo Knit Fabrics Unit 1", "India", 2025, "vFEM Verified", (2_850_000, 420_000, 0, 9_800, 0, 1_150, 0, 14_200, 0),
     (61_000, 18_500, 0, 4_200, 0), 52_400, "Onsite ETP", (38.5, 412.0), "Level 2", (825.8, 2_040.6)),
    ("HG-DEMO-10002", "Demo Yarn Spinners", "India", 2025, "Self-Assessed", (4_120_000, 0, 610_000, 2_400, 0, 380, 0, 0, 0),
     (22_000, 9_400, 0, 1_100, 0), 4_100, "CETP", (6.2, 188.0), "Level 1", (201.8, 3_386.7)),
    ("HG-DEMO-10003", "Demo Elastic Tapes", "India", 2025, "vFEM", (1_480_000, 260_000, 0, 1_900, 0, 640, 0, 0, 0),
     (8_600, 3_100, 0, 900, 0), 9_800, "Onsite ETP", (4.1, 96.5), "Level 2", (181.2, 1_059.7)),
    ("HG-DEMO-10004", "Demo Dye House", "India", 2025, "Self-Assessed", (3_640_000, 0, 0, 6_200, 0, 2_050, 21_500, 31_000, 0),
     (74_000, 41_000, 0, 6_300, 2_400), 98_700, "Onsite ETP with ZLD", (92.0, 640.0), "Level 1", (2_681.6, 2_606.2)),
    ("HG-DEMO-10005", "Demo Packaging Works", "India", 2025, "Verified", (980_000, 120_000, 0, 1_100, 0, 410, 0, 0, 0),
     (5_200, 0, 0, 600, 1_900), 2_300, "Municipal sewer", (2.6, 214.0), "Level 1", (107.4, 701.7)),
]


def sample_rows(t: dict | None = None) -> tuple[list[str], list[dict]]:
    """A synthetic Higg FEM export for five fictional facilities, in the default template's layout."""
    cols = (t or {"columns": DEFAULT_COLUMNS})["columns"]
    keys = ["higgId", "facilityName", "country", "module", "year", "verification", "elec_grid", "elec_solar_onsite", "elec_renewable_purchased",
            "fuel_diesel", "fuel_natural_gas", "fuel_lpg", "fuel_coal", "fuel_biomass", "steam_purchased", "water_municipal", "water_ground",
            "water_surface", "water_rain", "water_third_party", "wastewater", "wastewater_treatment", "waste_hazardous", "waste_non_hazardous",
            "chem_level", "ghg_scope1", "ghg_scope2"]
    header = [cols[k]["header"] for k in keys if cols.get(k, {}).get("header")]
    rows = []
    for hid, name, country, year, ver, energy, water, ww, treat, waste, chem, ghg in SAMPLE_FACILITIES:
        vals = [hid, name, country, "FEM", year, ver, *energy, *water, ww, treat, *waste, chem, *ghg]
        rows.append({cols[k]["header"]: v for k, v in zip(keys, vals) if cols.get(k, {}).get("header")})
    return header, rows


def sample_csv(t: dict | None = None) -> bytes:
    import csv
    import io

    header, rows = sample_rows(t)
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=header, lineterminator="\n")
    w.writeheader()
    w.writerows(rows)
    return buf.getvalue().encode("utf-8")
