"""Deterministic ESG calculation engine.

``compute()`` is a pure function: (ledger rows, factor sets, site types) ->
results. Same inputs and factor versions always give byte-identical outputs,
which ``inputs_hash`` / ``outputs_hash`` prove. AI never touches this module.

Every result carries its lineage: the ledger record ids it summed and the
factor ids it multiplied by, so any figure on any report is one click from
its sources.

Safety rates come from ``app.services.frequency_rates``, the single definition.
"""

from __future__ import annotations

import hashlib
from uuid import uuid4
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timezone

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.services import frequency_rates

from .access import fy_bounds, fy_of, months_between
from .catalog import RESULTS
from .formatting import count as _count
from .models import (
    FACTOR_PUBLISHED,
    REC_APPROVED,
    EmissionFactor,
    EmissionFactorSet,
    EsgActivityRecord,
    EsgCalcResult,
    EsgCalculationRun,
    EsgDisclosureFlag,
    EsgSiteProfile,
    ValueChainPartner,
)


@dataclass(frozen=True)
class Rec:
    id: str
    plant: str
    month: date
    metric: str
    value: float


@dataclass
class FSet:
    id: str
    code: str
    version: int
    effective_from: date
    effective_to: date | None
    factors: dict[str, tuple[str, float]]  # factorCode -> (factorId, value)


@dataclass
class Result:
    code: str
    plant: str | None
    month: date | None
    fy: str
    value: float | None
    unit: str
    formula: str = ""
    inputs: list[str] = field(default_factory=list)
    factors: list[str] = field(default_factory=list)
    note: str | None = None

    @property
    def computable(self) -> bool:
        return self.value is not None


@dataclass
class Override:
    """Supplier-specific Scope 3 data replacing the spend-based estimate."""
    partner_id: str
    category_metric: str  # S3_C1_* metric whose spend it replaces
    spend_inr: float
    tco2e: float
    # WS4: where the figure came from and whether a third party verified it (a verified figure
    # scores better on reliability). The defaults are what every override meant before.
    verified: bool = False
    source: str = "supplier_portal"

    @property
    def tagged(self) -> bool:
        """Says more than an override before WS4 did, so the hash and the manifest carry it."""
        return self.verified or self.source != "supplier_portal"


@dataclass
class Inputs:
    """Everything a run depends on. Same inputs, same hashes."""
    records: list[Rec]
    sets: list[FSet]
    overrides: list[Override]
    site_types: dict[str, str]
    fys: list[str]
    engine: int = 1  # see ENGINES
    extras: dict = field(default_factory=dict)  # engine 2+: plain JSON, hashed line by line


# Engine versions. 1 is the base engine; the others add to it and leave its results alone. Versions 5-8 are
# 1-4 with the BRSR Core breakdowns (waste by category and route, Scope 1 by gas, water discharge by destination
# and treatment, renewable electricity share, intensity per piece). Runs keep the version they were made with,
# so a run made before the breakdowns still verifies exactly.
ENGINES = {1: "base", 2: "base + Scope 3 by line item", 3: "base + BRSR social tables", 4: "base + Scope 3 by line item + BRSR social tables",
           5: "base + BRSR Core breakdowns", 6: "base + BRSR Core breakdowns + Scope 3 by line item",
           7: "base + BRSR Core breakdowns + BRSR social tables", 8: "base + BRSR Core breakdowns + Scope 3 by line item + BRSR social tables"}
S3_ENGINES = (2, 4, 6, 8)  # runs that keep Scope 3 line items
SOCIAL_ENGINES = (3, 4, 7, 8)
CORE_ENGINES = (5, 6, 7, 8)


def engine_for(s3: bool, social: bool, core: bool = False) -> int:
    return {(False, False): 1, (True, False): 2, (False, True): 3, (True, True): 4}[(s3, social)] + (4 if core else 0)


# Waste streams and routes. The base lists are engine 1-4 and never change; the core lists are engine 5-8.
WASTE_GEN_BASE = ("WASTE_FABRIC_T", "WASTE_PACKAGING_T", "WASTE_ETP_SLUDGE_T", "WASTE_EWASTE_T", "WASTE_HAZARDOUS_T")
WASTE_REC_BASE = ("WASTE_RECYCLED_T", "WASTE_COPROCESSED_T")
WASTE_DIS_BASE = ("WASTE_LANDFILL_T", "WASTE_INCINERATED_T")
WASTE_GEN_CORE = WASTE_GEN_BASE + ("WASTE_PLASTIC_T", "WASTE_BIOMEDICAL_T", "WASTE_CND_T", "WASTE_BATTERY_T")
WASTE_REC_CORE = WASTE_REC_BASE + ("WASTE_REUSED_T",)
WASTE_DIS_CORE = WASTE_DIS_BASE + ("WASTE_OTHER_DISPOSAL_T",)
WASTE_CAT_OF = {"WASTE_PLASTIC_T": "A", "WASTE_EWASTE_T": "B", "WASTE_BIOMEDICAL_T": "C", "WASTE_CND_T": "D", "WASTE_BATTERY_T": "E",
                "WASTE_ETP_SLUDGE_T": "G", "WASTE_HAZARDOUS_T": "G", "WASTE_FABRIC_T": "H", "WASTE_PACKAGING_T": "H"}
WASTE_METHOD_OF = {"WASTE_RECYCLED_T": "WASTE_REC_RECYCLED_T", "WASTE_REUSED_T": "WASTE_REC_REUSED_T", "WASTE_COPROCESSED_T": "WASTE_REC_OTHER_T",
                   "WASTE_INCINERATED_T": "WASTE_DIS_INCINERATION_T", "WASTE_LANDFILL_T": "WASTE_DIS_LANDFILL_T",
                   "WASTE_OTHER_DISPOSAL_T": "WASTE_DIS_OTHER_T"}
# Scope 1 by gas: each fuel's share of its CO2e from IPCC 2006 default stationary-combustion factors (kg/TJ:
# diesel/gas oil CO2 74,100, CH4 3, N2O 0.6; LPG 63,100 / 1 / 0.1; natural gas 56,100 / 1 / 0.1; residual fuel
# oil 77,400 / 3 / 0.6) with AR5 GWPs (CH4 28, N2O 265). The refrigerant top-up is all HFC.
GAS_SHARE = {
    "DIESEL": {"CO2": 74100 / 74343.0, "CH4": 84 / 74343.0, "N2O": 159 / 74343.0},
    "LPG": {"CO2": 63100 / 63154.5, "CH4": 28 / 63154.5, "N2O": 26.5 / 63154.5},
    "PNG": {"CO2": 56100 / 56154.5, "CH4": 28 / 56154.5, "N2O": 26.5 / 56154.5},
    "FURNACE_OIL": {"CO2": 77400 / 77643.0, "CH4": 84 / 77643.0, "N2O": 159 / 77643.0},
    "R410A": {"HFC": 1.0},
}
GASES = ("CO2", "CH4", "N2O", "HFC", "PFC", "SF6", "NF3")
DISCHARGE_DEST = {"SURFACE": "SURFACE", "GROUND": "GROUND", "SEA": "SEA", "THIRD_PARTY": "THIRD", "OTHER": "OTHER"}
TREATMENT_LABEL = {"PRIMARY": "primary treatment", "SECONDARY": "secondary treatment", "TERTIARY": "tertiary treatment"}


def resolve_set(sets: list[FSet], month: date) -> FSet | None:
    live = [s for s in sets if s.effective_from <= month and (s.effective_to is None or month < s.effective_to)]
    return max(live, key=lambda s: (s.effective_from, s.version)) if live else None


def _r(v: float | None, nd: int = 6) -> float | None:
    return None if v is None else round(v, nd)


# results that need an emission factor / NCV: "cannot be computed", never 0, when the factor is missing
FACTOR_RESULTS = {"GHG_S1_TCO2E", "GHG_S2_LB_TCO2E", "GHG_S2_MB_TCO2E", "ENERGY_TOTAL_GJ", "ENERGY_RENEWABLE_GJ",
                  "ENERGY_NONRENEWABLE_GJ", *(f"GHG_S1_{g}_TCO2E" for g in ("CO2", "CH4", "N2O", "HFC", "PFC", "SF6", "NF3"))}


def compute(records: list[Rec], sets: list[FSet], site_types: dict[str, str], fys: list[str],
            overrides: list[Override] | None = None, months_by_fy: dict[str, list[date]] | None = None,
            core: dict | None = None) -> list[Result]:
    """``core`` (engine 5-8): the BRSR Core breakdowns and their inputs (where each site discharges water)."""
    out: list[Result] = []
    gen_codes = WASTE_GEN_CORE if core is not None else WASTE_GEN_BASE
    rec_codes = WASTE_REC_CORE if core is not None else WASTE_REC_BASE
    dis_codes = WASTE_DIS_CORE if core is not None else WASTE_DIS_BASE
    by_sm: dict[tuple[str, date], dict[str, list[Rec]]] = defaultdict(lambda: defaultdict(list))
    for r in records:
        by_sm[(r.plant, r.month)][r.metric].append(r)

    def val(bucket: dict[str, list[Rec]], m: str) -> tuple[float, list[str]]:
        rs = bucket.get(m, [])
        return sum(x.value for x in rs), [x.id for x in rs]

    # ── site-month results ───────────────────────────────────────────────
    sm_results: dict[tuple[str, date], dict[str, Result]] = {}
    for (plant, month), bucket in sorted(by_sm.items()):
        fs = resolve_set(sets, month)
        fy = fy_of(month)
        res: dict[str, Result] = {}

        missing: set[str] = set()

        def f(code: str) -> tuple[str | None, float]:
            if fs is None or code not in fs.factors:
                missing.add(code)
                return None, 0.0
            return fs.factors[code]

        no_set_note = f"Cannot be computed — no emission-factor set covers {month:%b %Y}."

        def fv(value: float, needed: set[str]) -> tuple[float | None, str | None]:
            """None (cannot be computed) when no set covers the month or a factor the value needs is absent — never 0."""
            if fs is None:
                return None, no_set_note
            gap = sorted(needed & missing)
            if gap:
                return None, f"Cannot be computed — factor {', '.join(gap)} missing from {fs.code} v{fs.version}."
            return _r(value), None

        # Scope 1
        s1, s1_in, s1_f, s1_need = 0.0, [], [], set()
        for metric, fcode in (("DG_DIESEL_L", "DIESEL"), ("LPG_KG", "LPG"), ("PNG_SCM", "PNG"),
                              ("FURNACE_OIL_L", "FURNACE_OIL"), ("REFRIGERANT_KG", "R410A")):
            q, ids = val(bucket, metric)
            if ids:
                fid, fval = f(fcode)
                s1 += q * fval / 1000.0
                s1_in += ids
                s1_need.add(fcode)
                if fid:
                    s1_f.append(fid)
        v, nt = fv(s1, s1_need)
        res["GHG_S1_TCO2E"] = Result("GHG_S1_TCO2E", plant, month, fy, v, "tCO2e",
                                     "Σ fuel quantity × combustion factor ÷ 1000", s1_in, s1_f, nt)
        if core is not None:
            by_gas = {g: 0.0 for g in GASES}
            for metric, fcode in (("DG_DIESEL_L", "DIESEL"), ("LPG_KG", "LPG"), ("PNG_SCM", "PNG"),
                                  ("FURNACE_OIL_L", "FURNACE_OIL"), ("REFRIGERANT_KG", "R410A")):
                q, ids = val(bucket, metric)
                if ids:
                    _fid, fval = f(fcode)
                    for g, share in GAS_SHARE[fcode].items():
                        by_gas[g] += q * fval / 1000.0 * share
            for g in GASES:
                gv, gnt = fv(by_gas[g], s1_need)
                res[f"GHG_S1_{g}_TCO2E"] = Result(f"GHG_S1_{g}_TCO2E", plant, month, fy, gv, "tCO2e",
                                                  f"Σ fuel CO2e × {g} share (IPCC 2006 defaults, AR5 GWP)", s1_in, s1_f, gnt)
        grid, gid = val(bucket, "ELEC_GRID_KWH")
        ppa, pid = val(bucket, "ELEC_PPA_KWH")
        solar, sid = val(bucket, "ELEC_SOLAR_KWH")
        gfid, gf = f("GRID_ELEC_IN")
        pfid, pf = f("PPA_RENEWABLE")
        need_lb = {"GRID_ELEC_IN"} if (gid or pid) else set()
        need_mb = ({"GRID_ELEC_IN"} if gid else set()) | ({"PPA_RENEWABLE"} if pid else set())
        v, nt = fv((grid + ppa) * gf / 1000.0, need_lb)
        res["GHG_S2_LB_TCO2E"] = Result("GHG_S2_LB_TCO2E", plant, month, fy, v, "tCO2e",
                                        "(grid kWh + PPA kWh) × grid average factor ÷ 1000", gid + pid, [x for x in [gfid] if x], nt)
        v, nt = fv((grid * gf + ppa * pf) / 1000.0, need_mb)
        res["GHG_S2_MB_TCO2E"] = Result("GHG_S2_MB_TCO2E", plant, month, fy, v, "tCO2e",
                                        "grid kWh × grid factor + PPA kWh × contractual factor ÷ 1000", gid + pid, [x for x in [gfid, pfid] if x], nt)
        # Energy
        e_ids, e_f = gid + pid + sid, []
        e_need = {"NCV_ELEC"} if e_ids else set()
        efid, ef = f("NCV_ELEC")
        energy = (grid + ppa + solar) * ef
        if efid:
            e_f.append(efid)
        for metric, ncv in (("DG_DIESEL_L", "NCV_DIESEL"), ("LPG_KG", "NCV_LPG"), ("PNG_SCM", "NCV_PNG"), ("FURNACE_OIL_L", "NCV_FURNACE_OIL")):
            q, ids = val(bucket, metric)
            if ids:
                nid, nv = f(ncv)
                energy += q * nv
                e_ids += ids
                e_need.add(ncv)
                if nid:
                    e_f.append(nid)
        renewable = (ppa + solar) * ef
        v_tot, nt_tot = fv(energy, e_need)
        v_ren, nt_ren = fv(renewable, {"NCV_ELEC"} if (pid or sid) else set())
        res["ENERGY_TOTAL_GJ"] = Result("ENERGY_TOTAL_GJ", plant, month, fy, v_tot, "GJ",
                                        "Σ electricity kWh × 0.0036 + Σ fuel × NCV", e_ids, e_f, nt_tot)
        res["ENERGY_RENEWABLE_GJ"] = Result("ENERGY_RENEWABLE_GJ", plant, month, fy, v_ren, "GJ",
                                            "(PPA kWh + solar kWh) × 0.0036", pid + sid, [x for x in [efid] if x], nt_ren)
        res["ENERGY_NONRENEWABLE_GJ"] = Result("ENERGY_NONRENEWABLE_GJ", plant, month, fy,
                                               None if (v_tot is None or v_ren is None) else _r(energy - renewable), "GJ",
                                               "total energy − renewable energy", e_ids, e_f, nt_tot or nt_ren)
        # Water
        w_ids, withdrawal = [], 0.0
        for m in ("WATER_BOREWELL_KL", "WATER_MUNICIPAL_KL", "WATER_TANKER_KL", "WATER_RAINWATER_KL"):
            q, ids = val(bucket, m)
            withdrawal += q
            w_ids += ids
        discharge, did = val(bucket, "WATER_DISCHARGE_KL")
        res["WATER_WITHDRAWAL_KL"] = Result("WATER_WITHDRAWAL_KL", plant, month, fy, _r(withdrawal), "kL", "Σ withdrawal by source", w_ids)
        res["WATER_DISCHARGE_KL"] = Result("WATER_DISCHARGE_KL", plant, month, fy, _r(discharge), "kL", "Σ treated discharge", did)
        res["WATER_CONSUMPTION_KL"] = Result("WATER_CONSUMPTION_KL", plant, month, fy, _r(withdrawal - discharge), "kL",
                                             "withdrawal − discharge", w_ids + did)
        # Waste
        wt, wt_ids = 0.0, []
        for m in gen_codes:
            q, ids = val(bucket, m)
            wt += q
            wt_ids += ids
        rec_t, rec_ids = 0.0, []
        for m in rec_codes:
            q, ids = val(bucket, m)
            rec_t += q
            rec_ids += ids
        dis_t, dis_ids = 0.0, []
        for m in dis_codes:
            q, ids = val(bucket, m)
            dis_t += q
            dis_ids += ids
        res["WASTE_TOTAL_T"] = Result("WASTE_TOTAL_T", plant, month, fy, _r(wt), "t", "Σ waste generated by stream", wt_ids)
        res["WASTE_RECOVERED_T"] = Result("WASTE_RECOVERED_T", plant, month, fy, _r(rec_t), "t",
                                          "recycled + re-used + other recovery" if core is not None else "recycled + co-processed", rec_ids)
        res["WASTE_DISPOSED_T"] = Result("WASTE_DISPOSED_T", plant, month, fy, _r(dis_t), "t",
                                         "incineration + landfill + other disposal" if core is not None else "landfill + incinerated", dis_ids)
        # Production + safety
        pcs, pc_ids = val(bucket, "PRODUCTION_PIECES")
        res["PRODUCTION_PIECES"] = Result("PRODUCTION_PIECES", plant, month, fy, _r(pcs), "pcs", "Σ pieces", pc_ids)
        mh, mh_ids = val(bucket, "MANHOURS_H")
        lti, lti_ids = val(bucket, "LTI_COUNT")
        fat, fat_ids = val(bucket, "FATALITY_COUNT")
        pd, pd_ids = val(bucket, "PERM_DISABILITY_COUNT")
        if site_types.get(plant) == "MANUFACTURING" or mh_ids:
            lt = frequency_rates.ltifr(lti=int(lti), fatalities=int(fat), exposure_hours=mh if mh_ids else None)
            res["LTIFR"] = Result("LTIFR", plant, month, fy, lt, "per mn h",
                                  "(LTIs + fatalities) × 1,000,000 ÷ exposure hours (platform frequency_rates.ltifr)",
                                  mh_ids + lti_ids + fat_ids, [],
                                  None if lt is not None else "Cannot be computed — exposure hours (manhours) not reported for this month.")
            res["MANHOURS"] = Result("MANHOURS", plant, month, fy, _r(mh) if mh_ids else None, "h", "Σ exposure hours", mh_ids,
                                     note=None if mh_ids else "Manhours not reported.")
            res["FATALITIES"] = Result("FATALITIES", plant, month, fy, _r(fat), "count", "Σ fatalities", fat_ids)
            res["PERM_DISABILITIES"] = Result("PERM_DISABILITIES", plant, month, fy, _r(pd), "count", "Σ permanent disabilities", pd_ids)
        sm_results[(plant, month)] = res
        out.extend(res.values())

    # ── FY entity totals ─────────────────────────────────────────────────
    corp_annual: dict[str, dict[str, list[Rec]]] = defaultdict(lambda: defaultdict(list))
    for r in records:
        corp_annual[fy_of(r.month)][r.metric].append(r)

    sum_codes = ["GHG_S1_TCO2E", "GHG_S2_LB_TCO2E", "GHG_S2_MB_TCO2E", "ENERGY_TOTAL_GJ", "ENERGY_RENEWABLE_GJ",
                 "ENERGY_NONRENEWABLE_GJ", "WATER_WITHDRAWAL_KL", "WATER_DISCHARGE_KL", "WATER_CONSUMPTION_KL",
                 "WASTE_TOTAL_T", "WASTE_RECOVERED_T", "WASTE_DISPOSED_T", "PRODUCTION_PIECES", "FATALITIES",
                 "PERM_DISABILITIES"]
    for fy in fys:
        fy_items = [(k, v) for k, v in sm_results.items() if fy_of(k[1]) == fy]
        tot: dict[str, Result] = {}

        def agg(code: str, plant: str | None = None) -> Result:
            vals = [v[code] for k, v in fy_items if code in v and (plant is None or k[0] == plant)]
            ins = sorted({i for x in vals for i in x.inputs})
            fac = sorted({i for x in vals for i in x.factors})
            gaps = [x for x in vals if x.value is None]
            if gaps and code in FACTOR_RESULTS:
                return Result(code, plant, None, fy, None, RESULTS[code][1], f"Σ monthly {code}", ins, fac,
                              f"Cannot be computed — {_count(len(gaps), 'site-month')} of {fy} {'has' if len(gaps) == 1 else 'have'} no applicable emission factor "
                              f"(first: {min(x.month for x in gaps):%b %Y}).")
            s = sum(x.value or 0.0 for x in vals)
            return Result(code, plant, None, fy, _r(s), RESULTS[code][1], f"Σ monthly {code}", ins, fac)

        for code in sum_codes:
            tot[code] = agg(code)
        # FY per-site totals (for plant dashboards and benchmarks)
        for plant in sorted({k[0] for k, _ in fy_items}):
            for code in ("GHG_S1_TCO2E", "GHG_S2_LB_TCO2E", "GHG_S2_MB_TCO2E", "ENERGY_TOTAL_GJ", "WATER_WITHDRAWAL_KL", "WASTE_TOTAL_T"):
                out.append(agg(code, plant))

        s12_ok = tot["GHG_S1_TCO2E"].value is not None and tot["GHG_S2_LB_TCO2E"].value is not None
        s12 = Result("GHG_S12_LB_TCO2E", None, None, fy,
                     _r(tot["GHG_S1_TCO2E"].value + tot["GHG_S2_LB_TCO2E"].value) if s12_ok else None, "tCO2e",
                     "Scope 1 + Scope 2 (location-based)",
                     sorted(set(tot["GHG_S1_TCO2E"].inputs) | set(tot["GHG_S2_LB_TCO2E"].inputs)),
                     sorted(set(tot["GHG_S1_TCO2E"].factors) | set(tot["GHG_S2_LB_TCO2E"].factors)),
                     None if s12_ok else (tot["GHG_S1_TCO2E"].note or tot["GHG_S2_LB_TCO2E"].note))
        tot["GHG_S12_LB_TCO2E"] = s12
        e = tot["ENERGY_TOTAL_GJ"].value
        tot["ENERGY_RENEWABLE_PCT"] = Result("ENERGY_RENEWABLE_PCT", None, None, fy,
                                             frequency_rates.pct(tot["ENERGY_RENEWABLE_GJ"].value, e) if e is not None else None, "%",
                                             "renewable GJ ÷ total GJ × 100", tot["ENERGY_TOTAL_GJ"].inputs, tot["ENERGY_TOTAL_GJ"].factors)

        ann = corp_annual[fy]

        def a(m: str) -> tuple[float | None, list[str]]:
            rs = ann.get(m, [])
            return (sum(x.value for x in rs), [x.id for x in rs]) if rs else (None, [])

        rev, rev_ids = a("REVENUE_INR")
        tot["REVENUE_INR"] = Result("REVENUE_INR", None, None, fy, _r(rev), "INR", "Σ quarterly revenue", rev_ids,
                                    note=None if rev is not None else "Revenue not reported.")
        months = (months_by_fy or {}).get(fy)
        last_month = max((k[1] for k, _ in fy_items), default=None)
        mid_fs = resolve_set(sets, last_month) if last_month else None
        ppp_id, ppp = (mid_fs.factors.get("PPP_INR_PER_USD", (None, 0.0)) if mid_fs else (None, 0.0))
        crore = (rev / 1e7) if rev else None
        usd_mn_ppp = (rev / ppp / 1e6) if (rev and ppp) else None

        def intensity(code: str, num_code: str, per: float | None, label: str, extra_f: list[str] | None = None) -> None:
            num = tot[num_code]
            v = None if (per in (None, 0) or num.value is None) else _r(num.value / per)
            tot[code] = Result(code, None, None, fy, v, RESULTS[code][1], label, sorted(set(num.inputs) | set(rev_ids)),
                               sorted(set(num.factors) | set(extra_f or [])),
                               None if v is not None else (num.note if (num.value is None and num.note)
                                                           else "Cannot be computed — revenue (denominator) not reported for this FY."))

        intensity("GHG_INTENSITY_REV", "GHG_S12_LB_TCO2E", crore, "Scope 1+2 ÷ revenue (₹ crore)")
        intensity("GHG_INTENSITY_PPP", "GHG_S12_LB_TCO2E", usd_mn_ppp, "Scope 1+2 ÷ revenue (USD mn, PPP-adjusted)", [ppp_id] if ppp_id else [])
        intensity("ENERGY_INTENSITY_REV", "ENERGY_TOTAL_GJ", crore, "energy GJ ÷ revenue (₹ crore)")
        intensity("ENERGY_INTENSITY_PPP", "ENERGY_TOTAL_GJ", usd_mn_ppp, "energy GJ ÷ revenue (USD mn, PPP)", [ppp_id] if ppp_id else [])
        intensity("WATER_INTENSITY_REV", "WATER_CONSUMPTION_KL", crore, "water consumption kL ÷ revenue (₹ crore)")
        intensity("WATER_INTENSITY_PPP", "WATER_CONSUMPTION_KL", usd_mn_ppp, "water consumption kL ÷ revenue (USD mn, PPP)", [ppp_id] if ppp_id else [])
        intensity("WASTE_INTENSITY_REV", "WASTE_TOTAL_T", crore, "waste t ÷ revenue (₹ crore)")
        intensity("WASTE_INTENSITY_PPP", "WASTE_TOTAL_T", usd_mn_ppp, "waste t ÷ revenue (USD mn, PPP)", [ppp_id] if ppp_id else [])
        pcs = tot["PRODUCTION_PIECES"].value
        tot["GHG_PER_PIECE"] = Result("GHG_PER_PIECE", None, None, fy,
                                      _r(s12.value * 1000 / pcs) if (pcs and s12.value is not None) else None, "kgCO2e/piece", "Scope 1+2 kg ÷ pieces",
                                      sorted(set(s12.inputs) | set(tot["PRODUCTION_PIECES"].inputs)), s12.factors,
                                      None if (pcs and s12.value is not None) else (s12.note if pcs else "Cannot be computed — production not reported."))
        wc = tot["WATER_CONSUMPTION_KL"]
        tot["WATER_PER_PIECE"] = Result("WATER_PER_PIECE", None, None, fy,
                                        _r(wc.value * 1000 / pcs) if pcs else None, "L/piece", "water consumption L ÷ pieces",
                                        sorted(set(wc.inputs) | set(tot["PRODUCTION_PIECES"].inputs)))

        # LTIFR FY — only computable when every expected site-month has manhours
        mh_vals = [(k, v.get("MANHOURS")) for k, v in fy_items if "MANHOURS" in v]
        missing = [f"{k[1]:%b %Y}" for k, m in mh_vals if m is None or m.value is None]
        lti_total = sum(int(x.value) for x in records if fy_of(x.month) == fy and x.metric in ("LTI_COUNT",))
        fat_total = sum(int(x.value) for x in records if fy_of(x.month) == fy and x.metric in ("FATALITY_COUNT",))
        mh_total = sum((m.value or 0) for _, m in mh_vals if m is not None)
        ins = sorted({i for _, m in mh_vals if m for i in m.inputs} | {x.id for x in records if fy_of(x.month) == fy and x.metric in ("LTI_COUNT", "FATALITY_COUNT")})
        if missing:
            tot["LTIFR"] = Result("LTIFR", None, None, fy, None, "per mn h", "(LTIs + fatalities) × 10⁶ ÷ Σ exposure hours", ins,
                                  note=f"Cannot be computed — manhours missing for {_count(len(missing), 'site-month')}: {', '.join(sorted(set(missing)))}.")
        else:
            lt = frequency_rates.ltifr(lti=lti_total, fatalities=fat_total, exposure_hours=mh_total or None)
            tot["LTIFR"] = Result("LTIFR", None, None, fy, lt, "per mn h", "(LTIs + fatalities) × 10⁶ ÷ Σ exposure hours", ins,
                                  note=None if lt is not None else "Cannot be computed — no exposure hours reported.")
        tot["MANHOURS"] = Result("MANHOURS", None, None, fy, _r(mh_total) if mh_vals else None, "h", "Σ exposure hours",
                                 sorted({i for _, m in mh_vals if m for i in m.inputs}))

        # ── annual social / governance ──
        def ratio(code: str, num: str, den: list[str], label: str, scale: float = 100.0) -> None:
            n, nid = a(num)
            dvals = [a(d) for d in den]
            if n is None or any(dv[0] is None for dv in dvals):
                tot[code] = Result(code, None, None, fy, None, RESULTS[code][1], label, nid,
                                   note="Cannot be computed — annual data not yet reported for this FY.")
                return
            d = sum(dv[0] for dv in dvals)
            ids = nid + [i for dv in dvals for i in dv[1]]
            tot[code] = Result(code, None, None, fy, _r(n * scale / d) if d else None, RESULTS[code][1], label, ids,
                               note=None if d else "Cannot be computed — denominator is zero.")

        def count(code: str, metric: str) -> None:
            v, ids = a(metric)
            tot[code] = Result(code, None, None, fy, _r(v), RESULTS[code][1], f"reported {metric}", ids,
                               note=None if v is not None else "Cannot be computed — annual data not yet reported for this FY.")

        if rev is not None:
            ratio("WELLBEING_SPEND_PCT_REV", "WELLBEING_SPEND_INR", ["REVENUE_INR"], "well-being spend ÷ revenue × 100")
        else:
            tot["WELLBEING_SPEND_PCT_REV"] = Result("WELLBEING_SPEND_PCT_REV", None, None, fy, None, "%", "well-being spend ÷ revenue × 100",
                                                    note="Cannot be computed — revenue not reported.")
        ratio("WAGES_FEMALE_PCT", "WAGES_FEMALE_INR", ["WAGES_TOTAL_INR"], "female gross wages ÷ total gross wages × 100")
        count("POSH_COMPLAINTS", "POSH_COMPLAINTS")
        count("POSH_UPHELD", "POSH_UPHELD")
        ratio("POSH_PCT_FEMALE", "POSH_COMPLAINTS", ["HC_EMP_PERM_F", "HC_WRK_PERM_F", "HC_WRK_CONTRACT_F"],
              "POSH complaints ÷ female employees & workers × 100")
        hc_codes = ["HC_EMP_PERM_M", "HC_EMP_PERM_F", "HC_WRK_PERM_M", "HC_WRK_PERM_F", "HC_WRK_CONTRACT_M", "HC_WRK_CONTRACT_F"]
        hcs = [a(c) for c in hc_codes]
        if all(h[0] is not None for h in hcs):
            total = sum(h[0] for h in hcs)
            fem = hcs[1][0] + hcs[3][0] + hcs[5][0]
            ids = [i for h in hcs for i in h[1]]
            tot["HEADCOUNT_TOTAL"] = Result("HEADCOUNT_TOTAL", None, None, fy, _r(total), "count", "Σ headcount", ids)
            tot["WOMEN_PCT"] = Result("WOMEN_PCT", None, None, fy, frequency_rates.pct(fem, total), "%", "female headcount ÷ total × 100", ids)
        else:
            for c in ("HEADCOUNT_TOTAL", "WOMEN_PCT"):
                tot[c] = Result(c, None, None, fy, None, RESULTS[c][1], "headcount", note="Cannot be computed — annual HR data not yet reported.")
        ratio("TURNOVER_RATE_PCT", "LEAVERS_PERM", ["HC_EMP_PERM_M", "HC_EMP_PERM_F", "HC_WRK_PERM_M", "HC_WRK_PERM_F"],
              "permanent leavers ÷ permanent headcount × 100")
        ratio("MSME_SOURCING_PCT", "PURCHASES_MSME_INR", ["PURCHASES_TOTAL_INR"], "MSME purchases ÷ total purchases × 100")
        ratio("INDIA_SOURCING_PCT", "PURCHASES_INDIA_INR", ["PURCHASES_TOTAL_INR"], "India purchases ÷ total purchases × 100")
        ratio("WAGES_SMALL_TOWN_PCT", "WAGES_SMALL_TOWN_INR", ["WAGES_TOTAL_INR"], "rural + semi-urban wages ÷ total wages × 100")
        ratio("DAYS_PAYABLE", "ACCOUNTS_PAYABLE_INR", ["COGS_PROCURED_INR"], "accounts payable × 365 ÷ cost of goods procured", 365.0)
        count("DATA_BREACHES", "DATA_BREACHES_COUNT")
        ratio("PURCHASE_TRADING_PCT", "PURCHASES_TRADING_INR", ["PURCHASES_TOTAL_INR"], "trading-house purchases ÷ total purchases × 100")
        ratio("PURCHASE_TOP10_TRADING_PCT", "PURCHASES_TOP10_TRADING_INR", ["PURCHASES_TRADING_INR"], "top-10 trading ÷ trading purchases × 100")
        count("TRADING_HOUSES", "TRADING_HOUSES_COUNT")
        if rev is not None:
            ratio("SALES_DEALERS_PCT", "SALES_DEALERS_INR", ["REVENUE_INR"], "dealer sales ÷ revenue × 100")
            ratio("RPT_SALES_PCT", "RPT_SALES_INR", ["REVENUE_INR"], "related-party sales ÷ revenue × 100")
        else:
            for c in ("SALES_DEALERS_PCT", "RPT_SALES_PCT"):
                tot[c] = Result(c, None, None, fy, None, "%", "÷ revenue", note="Cannot be computed — revenue not reported.")
        ratio("SALES_TOP10_DEALERS_PCT", "SALES_TOP10_DEALERS_INR", ["SALES_DEALERS_INR"], "top-10 dealer sales ÷ dealer sales × 100")
        count("DEALERS", "DEALERS_COUNT")
        ratio("RPT_PURCHASES_PCT", "RPT_PURCHASES_INR", ["PURCHASES_TOTAL_INR"], "related-party purchases ÷ total purchases × 100")

        # ── BRSR Core breakdowns (engine 5-8) ──
        if core is not None:
            for g in GASES:
                tot[f"GHG_S1_{g}_TCO2E"] = agg(f"GHG_S1_{g}_TCO2E")
            tot.update(_core(fy, records, tot, core))
        # ── Scope 3 ──
        tot.update(_scope3(fy, ann, fy_items, records, mid_fs, [o for o in (overrides or [])]))
        out.extend(tot.values())
        _ = months
    return out


def _core(fy: str, records: list[Rec], tot: dict[str, Result], core: dict) -> dict[str, Result]:
    """The BRSR Core breakdowns of one financial year, from the year's records and totals."""
    res: dict[str, Result] = {}
    mine = [r for r in records if fy_of(r.month) == fy]

    def total(codes) -> tuple[float, list[str]]:
        rs = [r for r in mine if r.metric in codes]
        return sum(r.value for r in rs), sorted(r.id for r in rs)

    # renewable share of electricity
    el, el_ids = total(("ELEC_GRID_KWH", "ELEC_PPA_KWH", "ELEC_SOLAR_KWH"))
    re_, _ = total(("ELEC_PPA_KWH", "ELEC_SOLAR_KWH"))
    res["ELEC_RENEWABLE_PCT"] = Result("ELEC_RENEWABLE_PCT", None, None, fy, frequency_rates.pct(re_, el) if el else None, "%",
                                       "(PPA kWh + on-site solar kWh) ÷ all electricity kWh × 100", el_ids,
                                       note=None if el else "Cannot be computed — no electricity reported for this FY.")
    # intensity per piece produced
    pcs = tot["PRODUCTION_PIECES"].value
    for code, num_code, scale, label in (("ENERGY_PER_PIECE", "ENERGY_TOTAL_GJ", 1000.0, "energy MJ ÷ pieces"),
                                         ("WASTE_PER_PIECE", "WASTE_TOTAL_T", 1_000_000.0, "waste kg ÷ (pieces ÷ 1,000)")):
        n = tot[num_code]
        ok = bool(pcs) and n.value is not None
        res[code] = Result(code, None, None, fy, _r(n.value * scale / pcs) if ok else None, RESULTS[code][1], label,
                           sorted(set(n.inputs) | set(tot["PRODUCTION_PIECES"].inputs)), n.factors,
                           None if ok else (n.note if pcs else "Cannot be computed — production not reported."))
    # waste by category, and recovered / disposed by method
    for k in "ABCDEFGH":
        codes = [m for m, c in WASTE_CAT_OF.items() if c == k]
        v, ids = total(codes)
        res[f"WASTE_CAT_{k}_T"] = Result(f"WASTE_CAT_{k}_T", None, None, fy, _r(v), "t",
                                         ("Σ " + ", ".join(codes)) if codes else "No waste stream of this category is set up for any site", ids)
    for metric, code in WASTE_METHOD_OF.items():
        v, ids = total((metric,))
        res[code] = Result(code, None, None, fy, _r(v), "t", f"Σ {metric}", ids)
    # water discharged, by destination and treatment
    where = core.get("discharge") or {}
    buckets: dict[str, tuple[float, list[str], set[str]]] = {}
    for r in mine:
        if r.metric != "WATER_DISCHARGE_KL":
            continue
        dest, treat = (where.get(r.plant) or [None, None])[:2]
        key = f"WATER_DIS_{DISCHARGE_DEST.get(dest or '', 'OTHER')}_{'T' if treat in TREATMENT_LABEL else 'NT'}_KL"
        v, ids, levels = buckets.get(key, (0.0, [], set()))
        buckets[key] = (v + r.value, ids + [r.id], levels | ({TREATMENT_LABEL[treat]} if treat in TREATMENT_LABEL else set()))
    for d in ("SURFACE", "GROUND", "SEA", "THIRD", "OTHER"):
        for t in ("NT", "T"):
            code = f"WATER_DIS_{d}_{t}_KL"
            v, ids, levels = buckets.get(code, (0.0, [], set()))
            how = "Σ treated discharge of the sites that discharge here" + (f" ({', '.join(sorted(levels))})" if levels else "")
            res[code] = Result(code, None, None, fy, _r(v), "kL", how, sorted(ids))
    return res


S3_METHODS = {
    "GHG_S3_C1": "Spend-based (generic EEIO factors per ₹) by purchase category; supplier-specific totals from the supplier portal replace the spend-based estimate for that supplier's share.",
    "GHG_S3_C3": "Activity-based: well-to-tank factor on diesel litres + grid T&D loss factor on grid kWh.",
    "GHG_S3_C4": "Activity-based: upstream freight tonne-km × road freight factor.",
    "GHG_S3_C5": "Activity-based: tonnes by disposal route × waste-treatment factor.",
    "GHG_S3_C6": "Activity-based: passenger-km by mode × travel factor.",
    "GHG_S3_C7": "Activity-based: survey-based commute passenger-km × mixed-mode factor.",
    "GHG_S3_C9": "Activity-based: downstream freight tonne-km × road freight factor.",
    "GHG_S3_C12": "Activity-based: tonnes of product sold × end-of-life textile factor.",
}


def _scope3(fy: str, ann, fy_items, records, fs: FSet | None, overrides: list[Override]) -> dict[str, Result]:
    res: dict[str, Result] = {}

    def fac(code: str) -> tuple[str | None, float]:
        return fs.factors.get(code, (None, 0.0)) if fs else (None, 0.0)

    def a(m: str) -> tuple[float | None, list[str]]:
        rs = ann.get(m, [])
        return (sum(x.value for x in rs), [x.id for x in rs]) if rs else (None, [])

    # Cat 1 — spend-based with supplier-specific overrides
    c1, c1_in, c1_f, override_spend, total_spend = 0.0, [], [], 0.0, 0.0
    any_c1 = False
    for metric, fcode in (("S3_C1_FABRIC_INR", "S3_FABRIC_SPEND"), ("S3_C1_YARN_INR", "S3_YARN_SPEND"),
                          ("S3_C1_ELASTIC_INR", "S3_ELASTIC_SPEND"), ("S3_C1_PACKAGING_INR", "S3_PACKAGING_SPEND")):
        spend, ids = a(metric)
        if spend is None:
            continue
        any_c1 = True
        total_spend += spend
        ov = [o for o in overrides if o.category_metric == metric]
        ov_spend = sum(o.spend_inr for o in ov)
        fid, fv = fac(fcode)
        c1 += max(spend - ov_spend, 0) * fv / 1000.0 + sum(o.tco2e for o in ov)
        override_spend += ov_spend
        c1_in += ids
        if fid:
            c1_f.append(fid)
    if any_c1:
        share = override_spend / total_spend if total_spend else 0
        res["GHG_S3_C1"] = Result("GHG_S3_C1", None, None, fy, _r(c1), "tCO2e", S3_METHODS["GHG_S3_C1"], c1_in, c1_f,
                                  f"DQ score {round(5 - 3 * share, 1)} (1 best, 5 spend-based only); supplier-specific share {share * 100:.1f}% of spend.")
    else:
        res["GHG_S3_C1"] = Result("GHG_S3_C1", None, None, fy, None, "tCO2e", S3_METHODS["GHG_S3_C1"],
                                  note="Cannot be computed — purchase spend not yet reported for this FY.")

    fy_recs = [r for r in records if fy_of(r.month) == fy]

    def monthly(metric: str) -> tuple[float, list[str]]:
        rs = [r for r in fy_recs if r.metric == metric]
        return sum(r.value for r in rs), [r.id for r in rs]

    d, dids = monthly("DG_DIESEL_L")
    g, gids = monthly("ELEC_GRID_KWH")
    w1, w1v = fac("S3_WTT_DIESEL")
    w2, w2v = fac("S3_TD_LOSS")
    res["GHG_S3_C3"] = Result("GHG_S3_C3", None, None, fy, _r((d * w1v + g * w2v) / 1000.0), "tCO2e", S3_METHODS["GHG_S3_C3"],
                              dids + gids, [x for x in [w1, w2] if x], "DQ score 2 (activity data, generic factors).")
    c5, c5_in, c5_f = 0.0, [], []
    for metric, fcode in (("WASTE_LANDFILL_T", "S3_WASTE_LANDFILL"), ("WASTE_RECYCLED_T", "S3_WASTE_RECYCLE"),
                          ("WASTE_COPROCESSED_T", "S3_WASTE_COPROCESS"), ("WASTE_INCINERATED_T", "S3_WASTE_INCINERATE")):
        q, ids = monthly(metric)
        fid, fv = fac(fcode)
        c5 += q * fv / 1000.0
        c5_in += ids
        if fid:
            c5_f.append(fid)
    res["GHG_S3_C5"] = Result("GHG_S3_C5", None, None, fy, _r(c5), "tCO2e", S3_METHODS["GHG_S3_C5"], c5_in, c5_f, "DQ score 2.")
    for code, metric, fcodes, dq in (
        ("GHG_S3_C4", "S3_C4_TKM", ["S3_ROAD_FREIGHT"], 3),
        ("GHG_S3_C6", None, None, 3),
        ("GHG_S3_C7", "S3_C7_COMMUTE_PKM", ["S3_COMMUTE"], 4),
        ("GHG_S3_C9", "S3_C9_TKM", ["S3_DOWNSTREAM_FREIGHT"], 3),
        ("GHG_S3_C12", "S3_C12_PRODUCT_T", ["S3_EOL_TEXTILE"], 4),
    ):
        if code == "GHG_S3_C6":
            air, aids = a("S3_C6_AIR_PKM")
            rail, rids = a("S3_C6_RAIL_PKM")
            if air is None and rail is None:
                res[code] = Result(code, None, None, fy, None, "tCO2e", S3_METHODS[code], note="Cannot be computed — travel data not yet reported.")
                continue
            af, av = fac("S3_AIR_TRAVEL")
            rf, rv = fac("S3_RAIL_ROAD")
            res[code] = Result(code, None, None, fy, _r(((air or 0) * av + (rail or 0) * rv) / 1000.0), "tCO2e", S3_METHODS[code],
                               aids + rids, [x for x in [af, rf] if x], "DQ score 3.")
            continue
        q, ids = a(metric)
        if q is None:
            res[code] = Result(code, None, None, fy, None, "tCO2e", S3_METHODS[code], note="Cannot be computed — activity data not yet reported.")
            continue
        fid, fv = fac(fcodes[0])
        res[code] = Result(code, None, None, fy, _r(q * fv / 1000.0), "tCO2e", S3_METHODS[code], ids, [x for x in [fid] if x], f"DQ score {dq}.")
    parts = [res[c] for c in ("GHG_S3_C1", "GHG_S3_C3", "GHG_S3_C4", "GHG_S3_C5", "GHG_S3_C6", "GHG_S3_C7", "GHG_S3_C9", "GHG_S3_C12")]
    covered = [p for p in parts if p.value is not None]
    res["GHG_S3_TOTAL"] = Result("GHG_S3_TOTAL", None, None, fy, _r(sum(p.value for p in covered)) if covered else None, "tCO2e",
                                 "Σ categories computed", sorted({i for p in covered for i in p.inputs}),
                                 sorted({i for p in covered for i in p.factors}),
                                 f"{len(covered)} of 8 categories computed.")
    return res


# ── hashing ─────────────────────────────────────────────────────────────────
def inputs_hash(records: list[Rec], sets: list[FSet], overrides: list[Override]) -> str:
    h = hashlib.sha256()
    for r in sorted(records, key=lambda x: x.id):
        h.update(f"{r.id}|{r.plant}|{r.month.isoformat()}|{r.metric}|{r.value!r}\n".encode())
    for s in sorted(sets, key=lambda x: x.id):
        h.update(f"S|{s.id}|{s.effective_from}|{s.effective_to}\n".encode())
        for code in sorted(s.factors):
            fid, v = s.factors[code]
            h.update(f"F|{fid}|{code}|{v!r}\n".encode())
    for o in sorted(overrides, key=lambda x: x.partner_id):
        # An untagged override hashes exactly as it always did, so earlier runs still verify.
        tag = f"|{o.source}|{'V' if o.verified else 'S'}" if o.tagged else ""
        h.update(f"O|{o.partner_id}|{o.category_metric}|{o.spend_inr!r}|{o.tco2e!r}{tag}\n".encode())
    return h.hexdigest()


def outputs_hash(results: list[Result]) -> str:
    h = hashlib.sha256()
    for r in sorted(results, key=lambda x: (x.code, x.plant or "", x.month.isoformat() if x.month else "", x.fy)):
        h.update(f"{r.code}|{r.plant}|{r.month}|{r.fy}|{r.value!r}\n".encode())
    return h.hexdigest()


def compute_inputs(inp: Inputs) -> list[Result]:
    """Run the engine version the inputs ask for."""
    months = {fy: months_between(*fy_bounds(fy)) for fy in inp.fys}
    core = (inp.extras.get("core") or {}) if inp.engine in CORE_ENGINES else None
    base = compute(inp.records, inp.sets, inp.site_types, inp.fys, inp.overrides, months, core=core)
    if inp.engine in S3_ENGINES:
        from .calc_v2 import extend

        base = extend(inp, base)
    if inp.engine in SOCIAL_ENGINES:
        from .social.engine import extend as social

        base = social(inp, base)
    return base


def hash_inputs(inp: Inputs) -> str:
    h = inputs_hash(inp.records, inp.sets, inp.overrides)
    if inp.engine == 1:
        return h
    from .calc_v2 import extras_hash

    return extras_hash(h, inp)


# ── persistence ─────────────────────────────────────────────────────────────
async def load_sets(db: AsyncSession, partition: str, extra: FSet | None = None, statuses: tuple[str, ...] = (FACTOR_PUBLISHED,)) -> list[FSet]:
    sets = (await db.execute(select(EmissionFactorSet).where(
        EmissionFactorSet.partition == partition, EmissionFactorSet.status.in_(statuses)
    ))).scalars().all()
    out: list[FSet] = []
    for s in sets:
        rows = (await db.execute(select(EmissionFactor).where(EmissionFactor.setId == s.id))).scalars().all()
        out.append(FSet(s.id, s.code, s.version, s.effectiveFrom, s.effectiveTo, {r.factorCode: (r.id, r.value) for r in rows}))
    if extra is not None:
        # Preview: the draft set takes effect from its date and cuts every
        # published set that would otherwise overlap it.
        trimmed = []
        for s in out:
            if s.effective_from >= extra.effective_from:
                continue
            if s.effective_to is None or s.effective_to > extra.effective_from:
                s = FSet(s.id, s.code, s.version, s.effective_from, extra.effective_from, s.factors)
            trimmed.append(s)
        out = trimmed + [extra]
    return out


async def load_records(db: AsyncSession, partition: str, d_from: date, d_to: date) -> list[Rec]:
    rows = (await db.execute(select(
        EsgActivityRecord.id, EsgActivityRecord.plantId, EsgActivityRecord.periodMonth,
        EsgActivityRecord.metricCode, EsgActivityRecord.normalisedValue,
    ).where(
        EsgActivityRecord.partition == partition, EsgActivityRecord.isCurrent.is_(True),
        EsgActivityRecord.status == REC_APPROVED,
        EsgActivityRecord.periodMonth >= d_from, EsgActivityRecord.periodMonth <= d_to,
    ).order_by(EsgActivityRecord.id))).all()
    return [Rec(r[0], r[1], r[2], r[3], float(r[4])) for r in rows]


async def load_overrides(db: AsyncSession, partition: str, fy: str) -> list[Override]:
    cat_metric = {"FABRIC_MILL": "S3_C1_FABRIC_INR", "YARN": "S3_C1_YARN_INR", "ELASTIC_TRIMS": "S3_C1_ELASTIC_INR", "PACKAGING": "S3_C1_PACKAGING_INR"}
    rows = (await db.execute(select(ValueChainPartner).where(
        ValueChainPartner.partition == partition, ValueChainPartner.fyLabel == fy,
        ValueChainPartner.scope3EmissionsTco2e.is_not(None),
    ))).scalars().all()
    return [Override(p.id, cat_metric[p.category], p.spendInr, p.scope3EmissionsTco2e, bool(p.scope3Verified), p.scope3Source or "supplier_portal")
            for p in rows if p.category in cat_metric]


async def site_types(db: AsyncSession, partition: str) -> dict[str, str]:
    rows = (await db.execute(select(EsgSiteProfile.plantId, EsgSiteProfile.siteType).where(EsgSiteProfile.partition == partition))).all()
    return {p: t for p, t in rows}


async def gather(db: AsyncSession, partition: str, fys: list[str], draft_set: FSet | None = None, s3_change: dict | None = None) -> Inputs:
    """The inputs a run started now would use. Scope 3 by line item and the BRSR social tables,
    when switched on for the company, choose the engine version (``ENGINES``) and add their inputs."""
    sets = await load_sets(db, partition, draft_set)
    recs = await load_records(db, partition, min(fy_bounds(f)[0] for f in fys), max(fy_bounds(f)[1] for f in fys))
    overrides: list[Override] = []
    for fy in fys:
        overrides += await load_overrides(db, partition, fy)
    inp = Inputs(records=recs, sets=sets, overrides=overrides, site_types=await site_types(db, partition), fys=fys)
    from .flags import load_flags

    flags = await load_flags(db, partition)
    if flags.get("ff_scope3_v2"):
        from .scope3.service import extras

        inp.extras["s3"] = await extras(db, partition, fys, overrides, s3_change)
    if flags.get("ff_social"):
        from .social.engine import extras as social_extras

        inp.extras["social"] = social_extras()
    inp.extras["core"] = await core_extras(db, partition)
    inp.engine = engine_for("s3" in inp.extras, "social" in inp.extras, True)
    return inp


async def core_extras(db: AsyncSession, partition: str) -> dict:
    """Inputs of the BRSR Core breakdowns that are not ledger records: where each site discharges water."""
    rows = (await db.execute(select(EsgSiteProfile.plantId, EsgSiteProfile.dischargeTo, EsgSiteProfile.dischargeTreatment).where(
        EsgSiteProfile.partition == partition))).all()
    return {"version": 1, "discharge": {p: [d, t] for p, d, t in sorted(rows) if d or t}}


PENDING_REASONS = ("FACTOR_CHANGE", "GWP_CHANGE", "SCOPE3_DATA")


class RestatementRequired(Exception):
    """A published factor, GWP or closed-year Scope 3 change waits for a restatement run; a final run would apply it silently."""

    def __init__(self, fys: list[str]):
        self.fys = fys
        super().__init__(f"A factor or Scope 3 change for {', '.join(fys)} waits for a restatement run. "
                         "Run a restatement, with the reason, before any other calculation.")


async def pending_changes(db: AsyncSession, partition: str, fys: list[str] | None = None) -> list[EsgDisclosureFlag]:
    q = select(EsgDisclosureFlag).where(EsgDisclosureFlag.partition == partition, EsgDisclosureFlag.reason.in_(PENDING_REASONS),
                                        EsgDisclosureFlag.resolvedAt.is_(None))
    if fys is not None:
        q = q.where(EsgDisclosureFlag.fy.in_(fys))
    return list((await db.execute(q.order_by(EsgDisclosureFlag.createdAt))).scalars().all())


async def run_calculation(db: AsyncSession, partition: str, fys: list[str], user_id: str, kind: str = "FINAL",
                          draft_set: FSet | None = None, title: str | None = None, reason: str | None = None, persist: bool = True,
                          s3_change: dict | None = None):
    """Calculate ``fys``. Returns (run, results, inputs hash, outputs hash); ``run`` is None when not persisted.

    A restatement has to say why it was made. While a published factor change waits for one,
    no final run is made for the years it touches (``RestatementRequired``); the restatement
    run resolves the wait."""
    if persist and kind == "RESTATEMENT" and not (reason or "").strip():
        raise ValueError("A restatement needs a reason.")
    pending = await pending_changes(db, partition, fys) if persist else []
    if pending and kind == "FINAL":
        raise RestatementRequired(sorted({f.fy for f in pending}))
    inp = await gather(db, partition, fys, draft_set, s3_change)
    results = compute_inputs(inp)
    ih, oh = hash_inputs(inp), outputs_hash(results)
    if not persist:
        return None, results, ih, oh
    totals = {r.code: r.value for r in results if r.plant is None and r.month is None and r.fy == fys[-1]}
    if kind == "RESTATEMENT" and title and not title.startswith("Restatement: "):
        title = f"Restatement: {title}"
    run = EsgCalculationRun(
        partition=partition, kind=kind, fyFrom=min(fy_bounds(f)[0] for f in fys), fyTo=max(fy_bounds(f)[1] for f in fys),
        factorSetIds=sorted(s.id for s in inp.sets), inputsHash=ih, outputsHash=oh, recordCount=len(inp.records), resultCount=len(results),
        totalsJson={"fys": fys, "latest": totals}, createdById=user_id, createdAt=datetime.now(timezone.utc),
        title=title or f"Calculation for {fys[0] if len(fys) == 1 else f'{fys[0]} to {fys[-1]}'}", reason=reason, engineVersion=inp.engine,
    )
    db.add(run)
    await db.flush()
    from .calc_manifest import pack
    from .models_platform import EsgRunManifest

    db.add(EsgRunManifest(runId=run.id, partition=partition, payload=pack(inp)))
    # Core bulk insert (batched) — the ORM unit of work is ~2× slower for the
    # ~12k result rows of a full run, and long runs hit the web proxy deadline.
    rows = [dict(id=uuid4().hex, runId=run.id, plantId=r.plant, periodMonth=r.month, fy=r.fy, resultCode=r.code, value=r.value,
                 unit=r.unit, computable=r.value is not None, note=r.note, formula=r.formula, inputRecordIds=r.inputs,
                 factorIds=r.factors) for r in results]
    for i in range(0, len(rows), 2000):
        await db.execute(insert(EsgCalcResult), rows[i:i + 2000])
    if inp.engine in S3_ENGINES:
        from .scope3.service import persist_lines

        await persist_lines(db, run, inp)
    if kind == "RESTATEMENT":
        now = datetime.now(timezone.utc)
        for f in pending:
            f.resolvedAt, f.resolvedRunId = now, run.id
    return run, results, ih, oh


def diff_totals(before: list[Result], after: list[Result]) -> list[dict]:
    """Entity-level FY diff, per result code."""
    def key(r: Result):
        return (r.fy, r.code)
    b = {key(r): r for r in before if r.plant is None and r.month is None}
    a = {key(r): r for r in after if r.plant is None and r.month is None}
    out = []
    for k in sorted(set(a) | set(b)):
        bv = b[k].value if k in b else None
        av = a[k].value if k in a else None
        if bv != av:
            out.append({"fy": k[0], "resultCode": k[1], "label": RESULTS.get(k[1], (k[1],))[0], "unit": (a.get(k) or b.get(k)).unit,
                        "before": bv, "after": av,
                        "delta": None if bv is None or av is None else round(av - bv, 6),
                        "deltaPct": None if not bv or av is None else round((av - bv) * 100 / bv, 3)})
    return out
