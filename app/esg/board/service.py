"""The board paper, read from issued calculation runs.

Every figure on the paper is a result of a FINAL or RESTATEMENT run (or two results of one run
put side by side, which says so), and carries that run's outputs hash. Nothing here writes.

* **Decomposition.** Scope 1+2, energy, water consumption and waste are split into what activity
  did and what intensity did. On a turnover basis the activity is turnover in ₹ crore (the BRSR
  intensity); on a production basis it is pieces produced, site by site, so that production moving
  between sites shows as its own mix effect. Water consumption has no site figures, so on the
  production basis it is split at company level.
* **Targets on every tile.** A tile whose figure an objective tracks shows where the glide path from
  the objective's baseline to its target stands in the paper's year, and whether the figure is on
  track, at risk or off track by the same rule as the mission pages.
* **The headline** is written from a small set of facts (``facts``) by ``narrative.template``. A
  reworded headline is shown only while the facts it was checked against still hold.
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from .. import models as M
from ..analytics import scenario as SC
from ..catalog import RESULTS
from ..common import result_label, site_map
from ..frameworks import runs_for_fys
from ..models_analytics import EsgScenario
from ..models_board import BASES, EsgBoardNarrative
from ..models_social import EsgSafeOpsLink, EsgSafeOpsSync
from ..progress import STATUSES, expected_pct, metric_progress, mission_progress, rag_status
from ..social.catalog import TABLE_BY_KEY
from . import narrative as N
from .decompose import DecompositionError, by_site, by_turnover

CRORE = 10_000_000
TURNOVER, PRODUCTION = BASES
STATUS_LABEL = {"GREEN": "On track", "AMBER": "At risk", "RED": "Off track", "NOT_TRACKED": "Not tracked"}
LIGHT = (defer(M.EsgCalcResult.inputRecordIds), defer(M.EsgCalcResult.factorIds))


class Kpi:
    """An absolute figure with an intensity pair."""

    def __init__(self, code: str, label: str, site: tuple[str, ...] | None, rev: str, ppp: str, piece: str | None,
                 piece_unit: str, piece_scale: float):
        self.code, self.label, self.site, self.rev, self.ppp = code, label, site, rev, ppp
        # per piece: a result of the run where there is one, otherwise the figure ÷ pieces of the same run
        self.piece, self.piece_unit, self.piece_scale = piece, piece_unit, piece_scale


DECOMPOSED = [
    Kpi("GHG_S12_LB_TCO2E", "Scope 1+2 emissions", ("GHG_S1_TCO2E", "GHG_S2_LB_TCO2E"), "GHG_INTENSITY_REV", "GHG_INTENSITY_PPP",
        "GHG_PER_PIECE", "kgCO2e/piece", 1000.0),
    Kpi("ENERGY_TOTAL_GJ", "Energy consumed", ("ENERGY_TOTAL_GJ",), "ENERGY_INTENSITY_REV", "ENERGY_INTENSITY_PPP", None, "MJ/piece", 1000.0),
    Kpi("WATER_CONSUMPTION_KL", "Water consumption", None, "WATER_INTENSITY_REV", "WATER_INTENSITY_PPP", "WATER_PER_PIECE", "L/piece", 1000.0),
    Kpi("WASTE_TOTAL_T", "Waste generated", ("WASTE_TOTAL_T",), "WASTE_INTENSITY_REV", "WASTE_INTENSITY_PPP", None, "g/piece", 1_000_000.0),
]
HEADLINE = "GHG_S12_LB_TCO2E"
WAGE_GROUPS = (("EP", "Permanent employees"), ("EO", "Other employees"), ("WP", "Permanent workers"), ("WO", "Other workers"))
WAGE_CELLS = {g: (TABLE_BY_KEY["P5E2"].cell(f"{g}_T", "A").code, TABLE_BY_KEY["P5E2"].cell(f"{g}_T", "EQ_MIN").code,
                  TABLE_BY_KEY["P5E2"].cell(f"{g}_T", "MORE_MIN").code) for g, _ in WAGE_GROUPS}
WATER_SOURCE = {"WATER_BOREWELL_KL": "ground", "WATER_MUNICIPAL_KL": "thirdParty", "WATER_TANKER_KL": "thirdParty", "WATER_RAINWATER_KL": "rain"}
WATER_SOURCES = (("surface", "Surface water"), ("ground", "Groundwater"), ("thirdParty", "Third-party water"), ("rain", "Rainwater harvested"))
STRESS = {"hazard": "WATER_STRESS", "scenario": "SSP2-4.5", "horizon": "2030", "threshold": 4.0}
ELEC = {"ELEC_GRID_KWH": "grid", "ELEC_PPA_KWH": "ppa", "ELEC_SOLAR_KWH": "solar"}
# results whose source records the paper reads (everything else is read without them)
WITH_RECORDS = {"PRODUCTION_PIECES", "WATER_WITHDRAWAL_KL", "GHG_S2_LB_TCO2E", "ENERGY_RENEWABLE_GJ", "LTIFR"}
NEEDED = ({c for k in DECOMPOSED for c in (k.code, k.rev, k.ppp, k.piece) if c} | WITH_RECORDS | {c for w in WAGE_CELLS.values() for c in w}
          | {"REVENUE_INR", "GHG_S3_TOTAL", "S3_SHARE_SUPPLIER_TOTAL", "ENERGY_RENEWABLE_PCT", "ELEC_RENEWABLE_PCT", "WASTE_RECOVERED_T",
             "WASTE_DISPOSED_T", "WOMEN_PCT"})


def fy_year(fy: str) -> int:
    return int(fy.split()[1][:4])


def prev_fy(fy: str) -> str:
    y = fy_year(fy) - 1
    return f"FY {y}-{str(y + 1)[2:]}"


def yoy(cur: float | None, prev: float | None) -> float | None:
    if cur is None or prev in (None, 0):
        return None
    return round((cur - prev) * 100 / abs(prev), 1) + 0.0


def trend(pct: float | None, better: str) -> str | None:
    if pct is None:
        return None
    if pct == 0:
        return "FLAT"
    return "IMPROVING" if (pct < 0) == (better == "LOWER") else "WORSENING"


def digest(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str).encode()).hexdigest()


class Book:
    """The results of the paper's two years, and the runs they came from, read once."""

    def __init__(self, db: AsyncSession, partition: str, fy: str, prior: str):
        self.db, self.partition, self.fy, self.prior = db, partition, fy, prior

    async def load(self) -> None:
        db, R = self.db, M.EsgCalcResult
        self.run_ids = await runs_for_fys(db, self.partition, [self.fy, self.prior])
        ids = set(self.run_ids.values())
        self.runs = {r.id: r for r in (await db.execute(select(M.EsgCalculationRun).options(defer(M.EsgCalculationRun.totalsJson))
                                                         .where(M.EsgCalculationRun.id.in_(ids or ["-"])))).scalars()}
        self.entity: dict[tuple[str, str], M.EsgCalcResult] = {}
        self.sites: dict[tuple[str, str, str], M.EsgCalcResult] = {}
        if not ids:
            return
        light = [c for c in NEEDED if c not in WITH_RECORDS]
        for opts, cs in ((LIGHT, light), ((), list(WITH_RECORDS))):
            for r in (await db.execute(select(R).options(*opts).where(
                    R.runId.in_(ids), R.plantId.is_(None), R.periodMonth.is_(None), R.fy.in_(list(self.run_ids)), R.resultCode.in_(cs)))).scalars():
                if self.run_ids.get(r.fy) == r.runId:
                    self.entity[(r.resultCode, r.fy)] = r
        site_codes = {c for k in DECOMPOSED for c in (k.site or ())} | {"WATER_WITHDRAWAL_KL"}
        for r in (await db.execute(select(R).options(*LIGHT).where(
                R.runId.in_(ids), R.plantId.is_not(None), R.periodMonth.is_(None), R.fy.in_(list(self.run_ids)),
                R.resultCode.in_(list(site_codes))))).scalars():
            if self.run_ids.get(r.fy) == r.runId:
                self.sites[(r.resultCode, r.fy, r.plantId)] = r

    def result(self, code: str, fy: str) -> M.EsgCalcResult | None:
        return self.entity.get((code, fy))

    def value(self, code: str, fy: str) -> float | None:
        r = self.entity.get((code, fy))
        return r.value if r is not None and r.computable and r.value is not None else None

    def run_of(self, fy: str) -> M.EsgCalculationRun | None:
        rid = self.run_ids.get(fy)
        return self.runs.get(rid) if rid else None

    def fig(self, code: str, fy: str, *, dp: int | None = None) -> dict | None:
        r = self.entity.get((code, fy))
        if r is None:
            return None
        run = self.runs.get(r.runId)
        v = r.value if r.computable else None
        return {"value": (round(v, dp) if (v is not None and dp is not None) else v), "unit": r.unit, "fy": fy, "resultId": r.id,
                "resultCode": code, "runId": r.runId, "runHash": run.outputsHash if run else None, "computable": r.computable, "note": r.note}

    def derived(self, value: float | None, unit: str, fy: str, formula: str, codes: list[str]) -> dict | None:
        """A figure worked out on the paper from results of one run; it names them."""
        run = self.run_of(fy)
        if run is None:
            return None
        return {"value": value, "unit": unit, "fy": fy, "resultId": None, "resultCode": None, "runId": run.id, "runHash": run.outputsHash,
                "computable": value is not None, "note": None, "derived": True, "formula": formula,
                "fromResults": [self.entity[(c, fy)].id for c in codes if (c, fy) in self.entity]}

    async def records(self, ids: list[str], codes: list[str] | None = None) -> list[tuple[str, str, float, str]]:
        """(metric, site, normalised value, origin) of the records a result used."""
        if not ids:
            return []
        A = M.EsgActivityRecord
        q = select(A.metricCode, A.plantId, A.normalisedValue, A.origin).where(A.partition == self.partition, A.id.in_(ids))
        if codes:
            q = q.where(A.metricCode.in_(codes))
        return [tuple(r) for r in (await self.db.execute(q)).all()]

    async def production_by_site(self, fy: str) -> dict[str, float]:
        r = self.entity.get(("PRODUCTION_PIECES", fy))
        out: dict[str, float] = defaultdict(float)
        for _, site, v, _ in await self.records(list(r.inputRecordIds or []) if r is not None else []):
            out[site] += v
        return dict(out)


# ── decomposition ──────────────────────────────────────────────────────────
def _labels(basis: str) -> dict:
    if basis == TURNOVER:
        return {"activityLabel": "turnover", "activityUnit": "₹ crore", "intensityLabel": "per ₹ crore of turnover"}
    return {"activityLabel": "production", "activityUnit": "pieces", "intensityLabel": "per piece produced"}


async def decompositions(book: Book, basis: str) -> dict[str, dict]:
    fy, pr = book.fy, book.prior
    out: dict[str, dict] = {}
    prod: dict[str, dict[str, float]] | None = None
    for k in DECOMPOSED:
        k0, k1 = book.value(k.code, pr), book.value(k.code, fy)
        base = {"kpi": k.code, "label": k.label, "unit": RESULTS[k.code][1], "basis": basis, **_labels(basis), "level": "COMPANY",
                "fy": fy, "compareFy": pr, "runs": {f: (book.run_of(f).outputsHash if book.run_of(f) else None) for f in (pr, fy)}}
        if k0 is None or k1 is None:
            out[k.code] = {**base, "available": False, "reason": f"{k.label} is not calculated for both {pr} and {fy}."}
            continue
        try:
            if basis == TURNOVER:
                a0, a1 = book.value("REVENUE_INR", pr), book.value("REVENUE_INR", fy)
                if a0 is None or a1 is None:
                    raise DecompositionError(f"Turnover is not calculated for both {pr} and {fy}.")
                d = by_turnover(k0, k1, a0 / CRORE, a1 / CRORE)
                base["activityResults"] = [book.result("REVENUE_INR", f).id for f in (pr, fy)]
            elif k.site:
                if prod is None:
                    prod = {f: await book.production_by_site(f) for f in (pr, fy)}
                sites: dict[str, list[float]] = {}
                for (code, f, site), r in book.sites.items():
                    if code in k.site and r.computable and r.value is not None:
                        row = sites.setdefault(site, [0.0, 0.0, prod[pr].get(site, 0.0), prod[fy].get(site, 0.0)])
                        row[0 if f == pr else 1] += r.value
                d = by_site({s: tuple(v) for s, v in sites.items()}, k0, k1)
                d["sites"] = {"inBoth": d["sites"]["inBoth"], "other": len(d["sites"]["other"])}
                base["level"] = "SITE"
            else:
                a0, a1 = book.value("PRODUCTION_PIECES", pr), book.value("PRODUCTION_PIECES", fy)
                if a0 is None or a1 is None:
                    raise DecompositionError(f"Production is not calculated for both {pr} and {fy}.")
                d = by_turnover(k0, k1, a0, a1)
                base["note"] = f"{k.label} has no site figures, so it is split at company level against total production."
        except DecompositionError as e:
            out[k.code] = {**base, "available": False, "reason": str(e)}
            continue
        out[k.code] = {**base, "available": True, **d}
    return out


# ── targets ────────────────────────────────────────────────────────────────
def overlay(objectives: list[dict], code: str, fy: str, current: float | None) -> dict | None:
    """Where the glide path of the objective tracking ``code`` stands in ``fy``, and the tile's status."""
    o = next((x for x in objectives if x["metricCode"] == code), None)
    if o is None:
        return None

    class _O:  # the objective as progress.py reads it
        pass

    ob = _O()
    for k in ("direction", "baselineValue", "targetValue", "baselineYear", "targetYear"):
        setattr(ob, k, o[k])
    expected = expected_pct(ob, fy)
    glide = o["baselineValue"] + (o["targetValue"] - o["baselineValue"]) * expected / 100
    progress = metric_progress(ob, current)
    rag = rag_status(progress, expected)
    return {"objectiveId": o["id"], "objectiveCode": o["code"], "objectiveName": o["name"], "missionCode": o["missionCode"],
            "metricCode": code, "metricLabel": result_label(code), "unit": o["unit"], "direction": o["direction"],
            "baselineYear": o["baselineYear"], "baselineValue": o["baselineValue"], "targetYear": o["targetYear"], "targetValue": o["targetValue"],
            "glideFy": fy, "glideValue": round(glide, 3), "expectedPct": expected, "progressPct": progress,
            "status": rag, "statusLabel": STATUS_LABEL[rag]}


# ── tiles ──────────────────────────────────────────────────────────────────
async def _ppp_factor(db: AsyncSession, book: Book) -> dict | None:
    r = book.result("GHG_INTENSITY_PPP", book.fy)
    if r is None:
        return None
    ids = (await db.execute(select(M.EsgCalcResult.factorIds).where(M.EsgCalcResult.id == r.id))).scalar_one() or []
    row = (await db.execute(select(M.EmissionFactor, M.EmissionFactorSet).join(M.EmissionFactorSet, M.EmissionFactorSet.id == M.EmissionFactor.setId)
                            .where(M.EmissionFactor.id.in_(ids or ["-"]), M.EmissionFactor.factorCode == "PPP_INR_PER_USD"))).first()
    if row is None:
        return None
    f, s = row
    return {"factorId": f.id, "code": f.factorCode, "value": f.value, "unit": f.unit, "citation": f.citation,
            "setCode": s.code, "setVersion": s.version, "setName": s.name, "source": s.source}


def _intensity(book: Book, k: Kpi, ppp: dict | None) -> list[dict]:
    fy, pr = book.fy, book.prior
    out = []
    for key, code, label, short in (("REV", k.rev, "per ₹ crore of turnover", "per ₹ crore"),
                                    ("PPP", k.ppp, "per USD million of turnover, PPP-adjusted", "per USD mn (PPP)")):
        cur, prv = book.fig(code, fy), book.fig(code, pr)
        row = {"key": key, "label": label, "short": short, "resultCode": code, "current": cur, "prior": prv,
               "yoyPct": yoy(cur and cur["value"], prv and prv["value"])}
        if key == "PPP":
            row["factor"] = ppp
        out.append(row)
    if k.piece:
        cur, prv = book.fig(k.piece, fy), book.fig(k.piece, pr)
    else:
        def per_piece(f: str) -> dict | None:
            v, n = book.value(k.code, f), book.value("PRODUCTION_PIECES", f)
            val = round(v * k.piece_scale / n, 6) if (v is not None and n) else None
            return book.derived(val, k.piece_unit, f, f"{result_label(k.code)} ÷ pieces produced", [k.code, "PRODUCTION_PIECES"])
        cur, prv = per_piece(fy), per_piece(pr)
    out.append({"key": "PIECE", "label": "per piece produced", "short": "per piece", "resultCode": k.piece, "current": cur, "prior": prv,
                "yoyPct": yoy(cur and cur["value"], prv and prv["value"])})
    return out


def _basic(book: Book, code: str, label: str, better: str, *, dp: int | None = None) -> dict:
    cur, prv = book.fig(code, book.fy, dp=dp), book.fig(code, book.prior, dp=dp)
    # The change is worked out from the full values, as on the overview, never from the rounded ones shown.
    pct = yoy(book.value(code, book.fy), book.value(code, book.prior))
    return {"code": code, "label": label, "unit": RESULTS[code][1], "betterWhen": better, "current": cur, "prior": prv,
            "yoyPct": pct, "trend": trend(pct, better)}


async def _re_electricity(book: Book) -> dict:
    out = {}
    for f in (book.prior, book.fy):
        ids = set()
        for c in ("GHG_S2_LB_TCO2E", "ENERGY_RENEWABLE_GJ"):
            r = book.result(c, f)
            ids |= set(r.inputRecordIds or []) if r is not None else set()
        el = {"grid": 0.0, "ppa": 0.0, "solar": 0.0}
        for code, _, v, _ in await book.records(list(ids), list(ELEC)):
            el[ELEC[code]] += v
        total = sum(el.values())
        pct = round((el["ppa"] + el["solar"]) * 100 / total, 2) if total else None
        fig = book.derived(pct, "%", f, "(PPA kWh + on-site solar kWh) ÷ all electricity kWh × 100, from the records the run used",
                           ["GHG_S2_LB_TCO2E", "ENERGY_RENEWABLE_GJ"])
        out[f] = (fig, {k: round(v, 1) for k, v in el.items()})
    cur, split = out[book.fy]
    prv, _ = out[book.prior]
    pct = yoy(cur and cur["value"], prv and prv["value"])
    return {"code": "RE_ELECTRICITY_PCT", "label": "Renewable electricity share", "unit": "%", "betterWhen": "HIGHER",
            "current": cur, "prior": prv, "yoyPct": pct, "trend": trend(pct, "HIGHER"), "electricityKwh": split,
            "energyShare": book.fig("ENERGY_RENEWABLE_PCT", book.fy)}


async def _water(book: Book, db: AsyncSession, partition: str) -> dict:
    tile = _basic(book, "WATER_WITHDRAWAL_KL", "Water withdrawal by source", "LOWER")
    r = book.result("WATER_WITHDRAWAL_KL", book.fy)
    by = {k: 0.0 for k, _ in WATER_SOURCES}
    for code, _, v, _ in await book.records(list(r.inputRecordIds or []) if r is not None else [], list(WATER_SOURCE)):
        by[WATER_SOURCE[code]] += v
    total = sum(by.values())
    tile["bySource"] = [{"key": k, "label": lab, "kl": round(by[k], 1), "sharePct": round(by[k] * 100 / total, 1) if total else None}
                        for k, lab in WATER_SOURCES]
    tile["sourceNote"] = ("Borewells are groundwater; municipal supply and tankers are third-party water. "
                          + ("No surface-water source is recorded." if not by["surface"] else ""))
    CR = M.ClimateRiskSite
    scores = {pid: s for pid, s in (await db.execute(select(CR.plantId, CR.exposureScore).where(
        CR.partition == partition, CR.hazard == STRESS["hazard"], CR.scenario == STRESS["scenario"], CR.horizon == STRESS["horizon"]))).all()}
    stressed = {pid for pid, s in scores.items() if s >= STRESS["threshold"]}
    site_w = {pid: rr.value for (code, f, pid), rr in book.sites.items() if code == "WATER_WITHDRAWAL_KL" and f == book.fy and rr.value is not None}
    in_stress = sum(v for pid, v in site_w.items() if pid in stressed)
    all_sites = sum(site_w.values())
    tile["waterStress"] = {
        "flag": bool(in_stress), "sitesFlagged": len(stressed & set(site_w)), "sitesAssessed": len(set(scores) & set(site_w)),
        "withdrawalKl": round(in_stress, 1), "sharePct": round(in_stress * 100 / all_sites, 1) if all_sites else None,
        "basis": (f"Sites whose water-stress exposure is {STRESS['threshold']:g} or more out of 5 under {STRESS['scenario']} for "
                  f"{STRESS['horizon']}, from the climate-risk register."),
    }
    return tile


def _waste(book: Book) -> dict:
    tile = _basic(book, "WASTE_TOTAL_T", "Waste recovered and disposed", "LOWER")
    t, rec, dis = (book.value(c, book.fy) for c in ("WASTE_TOTAL_T", "WASTE_RECOVERED_T", "WASTE_DISPOSED_T"))
    tile["recovered"], tile["disposed"] = book.fig("WASTE_RECOVERED_T", book.fy), book.fig("WASTE_DISPOSED_T", book.fy)
    tile["recoveredPct"] = round(rec * 100 / t, 1) if (t and rec is not None) else None
    tile["notSplit"] = round(t - rec - dis, 3) if None not in (t, rec, dis) else None
    tile["disposedPrior"] = book.fig("WASTE_DISPOSED_T", book.prior)
    return tile


async def _ltifr(book: Book, db: AsyncSession, partition: str) -> dict:
    tile = _basic(book, "LTIFR", "LTIFR", "LOWER", dp=2)
    r = book.result("LTIFR", book.fy)
    recs = await book.records(list(r.inputRecordIds or []) if r is not None else [])
    link = (await db.execute(select(EsgSafeOpsLink).where(EsgSafeOpsLink.partition == partition))).scalar_one_or_none()
    last = (await db.execute(select(EsgSafeOpsSync).where(EsgSafeOpsSync.partition == partition, EsgSafeOpsSync.finishedAt.is_not(None))
                             .order_by(EsgSafeOpsSync.finishedAt.desc()).limit(1))).scalar_one_or_none()
    tile["feed"] = {"linked": bool(link and link.enabled), "records": len(recs), "fromSafeOps": sum(1 for x in recs if x[3] == "safeops360"),
                    "lastSyncAt": last.finishedAt.isoformat() if last else None, "lastSyncStatus": last.status if last else None,
                    "yearToDate": await _ltifr_to_date(book, db, partition)}
    return tile


async def _ltifr_to_date(book: Book, db: AsyncSession, partition: str) -> dict | None:
    """The year in progress, where the SafeOps360 feed brings the safety figures in month by month."""
    latest = (await db.execute(select(func.max(M.EsgReportingPeriod.fy)).where(M.EsgReportingPeriod.partition == partition))).scalar_one_or_none()
    if latest is None or latest <= book.fy:
        return None
    rid = (await runs_for_fys(db, partition, [latest])).get(latest)
    R = M.EsgCalcResult
    r = (await db.execute(select(R).where(R.runId == rid, R.fy == latest, R.resultCode == "LTIFR", R.plantId.is_(None),
                                          R.periodMonth.is_(None)))).scalar_one_or_none() if rid else None
    if r is None:
        return None
    run = book.runs.get(rid) or await db.get(M.EsgCalculationRun, rid)
    recs = await book.records(list(r.inputRecordIds or []))
    return {"fy": latest, "figure": {"value": round(r.value, 2) if (r.computable and r.value is not None) else None, "unit": r.unit, "fy": latest,
                                     "resultId": r.id, "resultCode": "LTIFR", "runId": rid, "runHash": run.outputsHash, "computable": r.computable,
                                     "note": r.note},
            "records": len(recs), "fromSafeOps": sum(1 for x in recs if x[3] == "safeops360")}


def _wages(book: Book) -> dict:
    def pct(f: str, groups) -> float | None:
        a = eq = 0.0
        for g in groups:
            hc, e, m = (book.value(c, f) for c in WAGE_CELLS[g])
            if hc is None or e is None or m is None:
                return None
            a, eq = a + hc, eq + e + m
        return round(eq * 100 / a, 2) if a else None

    codes = [c for w in WAGE_CELLS.values() for c in w]
    groups = [g for g, _ in WAGE_GROUPS]
    cur = book.derived(pct(book.fy, groups), "%", book.fy, "people paid at or above minimum wage ÷ headcount × 100 (BRSR P5 E2)", codes)
    prv = book.derived(pct(book.prior, groups), "%", book.prior, "people paid at or above minimum wage ÷ headcount × 100 (BRSR P5 E2)", codes)
    p = yoy(cur and cur["value"], prv and prv["value"])
    return {"code": "WAGE_COMPLIANCE_PCT", "label": "Paid at least minimum wage", "unit": "%", "betterWhen": "HIGHER",
            "current": cur, "prior": prv, "yoyPct": p, "trend": trend(p, "HIGHER"),
            "byGroup": [{"group": g, "label": lab, "pct": pct(book.fy, [g])} for g, lab in WAGE_GROUPS]}


def _scope3(book: Book) -> dict:
    tile = _basic(book, "GHG_S3_TOTAL", "Scope 3 emissions", "LOWER")
    tile["supplierSpecific"] = book.fig("S3_SHARE_SUPPLIER_TOTAL", book.fy)
    tile["supplierSpecificPrior"] = book.fig("S3_SHARE_SUPPLIER_TOTAL", book.prior)
    return tile


# ── the paper ──────────────────────────────────────────────────────────────
async def _missions(db: AsyncSession, partition: str, fy: str) -> tuple[dict, list[dict], list[dict]]:
    book, missions = await mission_progress(db, partition, fy)
    objectives = [{**o, "missionCode": m["code"]} for m in missions for o in m["objectives"]]
    counts = {k: sum(1 for m in missions if m["rag"] == k) for k in STATUSES}
    summary = {"total": len(missions), **counts, "asOf": book.as_of}
    rows = [{"code": m["code"], "name": m["name"], "pillar": m["pillar"], "rag": m["rag"], "statusLabel": STATUS_LABEL[m["rag"]],
             "progressPct": m["progressPct"], "expectedPct": m["expectedPct"], "objectives": m["objectiveCount"]} for m in missions]
    return summary, rows, objectives


async def _assurance(db: AsyncSession, partition: str) -> dict:
    from ..assurance_counts import query_counts  # the one count of assessor queries (Overview, dashboard, assessor)
    Q = M.AssessorQuery
    counts = await query_counts(db, partition)
    rows = (await db.execute(select(Q).where(Q.partition == partition, Q.status == "OPEN", Q.engagementId.in_(sorted(counts.active) or ["-"]))
                             .order_by(Q.createdAt))).scalars().all()
    now = datetime.now(timezone.utc)
    return {"openQueries": counts.open, "answeredQueries": counts.answered,
            "open": [{"id": q.id, "resultCode": q.resultCode, "label": result_label(q.resultCode), "fy": q.fy,
                      "question": q.question if len(q.question) <= 240 else q.question[:237] + "...",
                      "raisedAt": q.createdAt.isoformat() if q.createdAt else None,
                      "ageDays": (now - q.createdAt).days if q.createdAt else None} for q in rows]}


async def _value_chain(db: AsyncSession, partition: str, book: Book) -> dict:
    Q = M.SupplierQuestionnaire
    counts = dict((await db.execute(select(Q.status, func.count()).where(Q.partition == partition).group_by(Q.status))).all())
    return {"scope3": book.fig("GHG_S3_TOTAL", book.fy), "supplierSpecific": book.fig("S3_SHARE_SUPPLIER_TOTAL", book.fy),
            "questionnaires": {"sent": sum(counts.values()), "notStarted": counts.get("SENT", 0), "inProgress": counts.get("IN_PROGRESS", 0),
                               "submitted": counts.get("RESPONDED", 0), "returned": counts.get("RETURNED", 0), "accepted": counts.get("REVIEWED", 0)}}


async def _scenarios(db: AsyncSession, partition: str) -> list[dict]:
    rows = (await db.execute(select(EsgScenario).where(EsgScenario.partition == partition, EsgScenario.inBoardPack.is_(True),
                                                       EsgScenario.archivedAt.is_(None)).order_by(EsgScenario.createdAt))).scalars().all()
    out = []
    for s in rows:
        try:
            _, ih, oh = SC.run(s.inputs)
            reproduced = ih == s.inputsHash and oh == s.outputsHash
        except Exception:  # noqa: BLE001  a scenario that no longer computes is shown as not reproduced
            reproduced = False
        last = (s.outputs.get("years") or [{}])[-1]
        labels = s.outputs.get("labels") or {}
        out.append({"id": s.id, "name": s.name, "baseFy": s.baseFy, "baseRunHash": s.baseRunHash, "horizonYear": s.horizonYear,
                    "inputsHash": s.inputsHash, "outputsHash": s.outputsHash, "reproduced": reproduced, "lastFy": last.get("fy"),
                    "baseline": (last.get("baseline") or {}).get("S12_LB"), "scenario": (last.get("scenario") or {}).get("S12_LB"),
                    "targets": [{"metric": t.get("metric"), "label": labels.get(t.get("metric"), {}).get("label", t.get("metric")), "fy": t.get("fy"),
                                 "value": t.get("value"), "scenarioValue": t.get("scenarioValue"), "met": t.get("met")}
                                for t in (s.outputs.get("targets") or [])]})
    return out


def facts_of(company: str, fy: str, prior: str, basis: str, dec: dict, missions: dict, close: dict | None, assurance: dict) -> dict:
    """The facts the headline is written from: nothing else may appear in it."""
    d = dec.get(HEADLINE) or {}
    head = None
    if d.get("available"):
        head = {"kpi": d["label"], "unit": d["unit"], "before": d["before"], "after": d["after"], "change": d["change"],
                "changePct": d["changePct"], "intensityChangePct": d["intensityChangePct"], "intensityLabel": d["intensityLabel"],
                "activityLabel": d["activityLabel"], "activityChangePct": d["activityChangePct"],
                "effects": {k: v for k, v in d["effects"].items() if v is not None}}
    return {"company": company, "fy": fy, "compareFy": prior, "basis": basis, "headline": head, "missions": missions,
            "close": None if close is None else {"label": close["label"], "completenessPct": close["completenessPct"],
                                                 "openBlockers": close["openBlockers"]},
            "assurance": {"openQueries": assurance["openQueries"]}}


async def latest_narrative(db: AsyncSession, partition: str, fy: str, prior: str, basis: str) -> EsgBoardNarrative | None:
    B = EsgBoardNarrative
    return (await db.execute(select(B).where(B.partition == partition, B.fy == fy, B.compareFy == prior, B.basis == basis)
                             .order_by(B.createdAt.desc(), B.id.desc()).limit(1))).scalar_one_or_none()


def narrative_out(facts: dict, fh: str, last: EsgBoardNarrative | None) -> dict:
    """The template, or the last rewording when it was checked against these very facts and still passes."""
    tmpl = N.template(facts)
    out = {"template": tmpl, "text": tmpl, "shown": "TEMPLATE", "factsHash": fh, "facts": facts, "lastAttempt": None}
    if last is None:
        return out
    same = last.factsHash == fh
    out["lastAttempt"] = {"id": last.id, "at": last.createdAt.isoformat() if last.createdAt else None, "shown": last.shown,
                          "rejected": last.rejected, "unknownNumbers": last.unknownNumbers, "provider": last.provider,
                          "aiCallId": last.aiCallId, "current": same}
    if same and last.shown == "POLISHED" and last.polished:
        ok, _, _ = N.check(last.polished, facts, template_text=tmpl)
        if ok:
            out.update(text=last.polished, shown="POLISHED", narrativeId=last.id)
    return out


async def paper(db: AsyncSession, partition: str, company: str, fy: str, compare: str | None, basis: str) -> dict:
    from ..routers.dashboards import _close_summary  # the same close figures as the board dashboard

    prior = compare if compare and compare != fy else prev_fy(fy)
    book = Book(db, partition, fy, prior)
    await book.load()
    dec = await decompositions(book, basis)
    missions, mission_rows, objectives = await _missions(db, partition, fy)
    ppp = await _ppp_factor(db, book)

    tiles = []
    for k in DECOMPOSED:
        t = _basic(book, k.code, k.label, "LOWER")
        t.update(kind="DECOMPOSED", intensity=_intensity(book, k, ppp), decomposition=dec[k.code])
        tiles.append(t)
    tiles.append({**_scope3(book), "kind": "SCOPE3"})
    # the renewable objective tracks the renewable share of electricity: the figure this tile shows
    tiles.append({**await _re_electricity(book), "kind": "RE_ELECTRICITY", "targetCode": "ELEC_RENEWABLE_PCT", "scoresShown": True})
    tiles.append({**await _water(book, db, partition), "kind": "WATER_SOURCES"})
    tiles.append({**_waste(book), "kind": "WASTE_SPLIT", "targetCode": "WASTE_DISPOSED_T"})
    tiles.append({**await _ltifr(book, db, partition), "kind": "LTIFR"})
    tiles.append({**_basic(book, "WOMEN_PCT", "Women in workforce", "HIGHER"), "kind": "BASIC"})
    tiles.append({**_wages(book), "kind": "WAGES"})
    for t in tiles:
        code = t.get("targetCode") or t["code"]
        shown = code == t["code"] or t.pop("scoresShown", False)
        cur = (t["current"] or {}).get("value") if shown else book.value(code, fy)
        t["target"] = overlay(objectives, code, fy, cur)

    close = await _close_summary(db, partition)
    assurance = await _assurance(db, partition)
    facts = facts_of(company, fy, prior, basis, dec, missions, close, assurance)
    fh = digest(facts)
    runs = [{"fy": f, "runId": r.id, "runHash": r.outputsHash, "kind": r.kind, "title": r.title,
             "createdAt": r.createdAt.isoformat() if r.createdAt else None, "engineVersion": r.engineVersion}
            for f in (prior, fy) if (r := book.run_of(f)) is not None]
    return {"fy": fy, "compareFy": prior, "basis": basis, "bases": list(BASES), "companyName": company, "runs": runs,
            "narrative": narrative_out(facts, fh, await latest_narrative(db, partition, fy, prior, basis)),
            "tiles": tiles, "decompositions": dec, "missions": missions, "missionRows": mission_rows,
            "close": close, "assurance": assurance, "valueChain": await _value_chain(db, partition, book),
            "scenarios": await _scenarios(db, partition)}


# ── one site ───────────────────────────────────────────────────────────────
SITE_SERIES = (("GHG_S12", "Scope 1+2 emissions", ("GHG_S1_TCO2E", "GHG_S2_LB_TCO2E"), "tCO2e"),
               ("ENERGY_TOTAL_GJ", "Energy consumed", ("ENERGY_TOTAL_GJ",), "GJ"),
               ("WATER_WITHDRAWAL_KL", "Water withdrawal", ("WATER_WITHDRAWAL_KL",), "kL"),
               ("WASTE_TOTAL_T", "Waste generated", ("WASTE_TOTAL_T",), "t"))


async def site_paper(db: AsyncSession, partition: str, plant_id: str, fy: str, compare: str | None) -> dict:
    """The same split for one site: its production, and how efficiently it produced."""
    prior = compare if compare and compare != fy else prev_fy(fy)
    book = Book(db, partition, fy, prior)
    await book.load()
    prod = {f: (await book.production_by_site(f)).get(plant_id) for f in (prior, fy)}
    site = (await site_map(db, partition)).get(plant_id) or {}
    series = []
    for key, label, codes, unit in SITE_SERIES:
        vals = {}
        hashes = {}
        for f in (prior, fy):
            rows = [book.sites.get((c, f, plant_id)) for c in codes]
            ok = [r for r in rows if r is not None and r.computable and r.value is not None]
            vals[f] = sum(r.value for r in ok) if len(ok) == len(codes) else None
            run = book.run_of(f)
            hashes[f] = run.outputsHash if run else None
        row = {"key": key, "label": label, "unit": unit, "before": vals[prior], "after": vals[fy], "runs": hashes,
               "changePct": yoy(vals[fy], vals[prior]), "decomposition": None, "reason": None}
        if vals[prior] is None or vals[fy] is None:
            row["reason"] = f"{label} is not calculated for this site in both {prior} and {fy}."
        elif not prod[prior] or not prod[fy]:
            row["reason"] = "This site did not record production in both years, so the change cannot be split."
        else:
            row["decomposition"] = {**by_turnover(vals[prior], vals[fy], prod[prior], prod[fy]), **_labels(PRODUCTION)}
        series.append(row)
    return {"fy": fy, "compareFy": prior, "plantId": plant_id, "site": {"code": site.get("code"), "name": site.get("name")},
            "production": {"before": prod[prior], "after": prod[fy], "changePct": yoy(prod[fy], prod[prior]), "unit": "pieces"},
            "series": series}
