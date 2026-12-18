"""Scenarios (WS8B): Scope 1, 2 and 3, energy and intensities, year by year, from one issued run.

Pure and deterministic: ``Decimal`` arithmetic, no clock, no database, no AI. Each figure is the
base year's issued figure times the ratio of its drivers, so when nothing changes the ratio is
exactly one and the figure is the issued one. The series without projects is the baseline; a
scenario with no projects is that baseline, digit for digit.

Drivers, per financial year *n* years after the base year:

* production grows by ``productionGrowthPct`` a year: Scope 1, electricity, energy and pieces;
* turnover grows by ``turnoverGrowthPct`` a year: Scope 3 and revenue;
* the renewable share of electricity moves to the targets given (straight line between them, held
  after the last); new renewable power keeps the base year's mix of rooftop solar and PPA;
* the grid factor stays flat, moves by a percentage a year, or follows the values given;
* each selected project takes its annual abatement off its scope from its start year for its
  lifetime. A year cannot go below zero; when it would, the year is marked as capped.

Water projects (kL) are listed but not modelled: no water figure is projected here.
"""

from __future__ import annotations

import hashlib
import json
from decimal import ROUND_HALF_EVEN, Decimal

from ..formatting import noun

ENGINE_VERSION = 1
D = Decimal
ZERO, ONE, HUNDRED = D(0), D(1), D(100)
KWH_GJ = D("0.0036")
CRORE = D(10_000_000)
Q3 = D("0.001")

# The figures read from the run, by the result code the engine wrote.
BASE_CODES = {
    "S1": "GHG_S1_TCO2E", "S2_LB": "GHG_S2_LB_TCO2E", "S2_MB": "GHG_S2_MB_TCO2E", "S3": "GHG_S3_TOTAL",
    "ENERGY_GJ": "ENERGY_TOTAL_GJ", "RE_GJ": "ENERGY_RENEWABLE_GJ", "REVENUE_INR": "REVENUE_INR", "PIECES": "PRODUCTION_PIECES",
}
SERIES = ("S1", "S2_LB", "S2_MB", "S3", "S12_LB", "S12_MB", "S123_MB", "ENERGY_GJ", "RE_PCT_ELEC", "RE_PCT_ENERGY",
          "REVENUE_INR", "PIECES", "INTENSITY_REV", "INTENSITY_REV_MB", "PER_PIECE")
LABELS = {
    "S1": ("Scope 1", "tCO2e"), "S2_LB": ("Scope 2, location-based", "tCO2e"), "S2_MB": ("Scope 2, market-based", "tCO2e"),
    "S3": ("Scope 3", "tCO2e"), "S12_LB": ("Scope 1+2, location-based", "tCO2e"), "S12_MB": ("Scope 1+2, market-based", "tCO2e"),
    "S123_MB": ("Scope 1+2+3, market-based", "tCO2e"), "ENERGY_GJ": ("Energy", "GJ"),
    "RE_PCT_ELEC": ("Renewable share of electricity", "%"), "RE_PCT_ENERGY": ("Renewable share of energy", "%"),
    "REVENUE_INR": ("Revenue", "INR"), "PIECES": ("Production", "pcs"),
    "INTENSITY_REV": ("Scope 1+2 (location-based) per ₹ crore", "tCO2e/₹ crore"),
    "INTENSITY_REV_MB": ("Scope 1+2 (market-based) per ₹ crore", "tCO2e/₹ crore"), "PER_PIECE": ("Scope 1+2 per piece", "kgCO2e/piece"),
}


class ScenarioError(ValueError):
    pass


def dec(v) -> Decimal | None:
    if v is None:
        return None
    if isinstance(v, Decimal):
        return v
    return D(str(v))


def fy_label(start: int) -> str:
    return f"FY {start}-{str(start + 1)[2:]}"


def fy_start(fy: str) -> int:
    return int(fy.split()[1][:4])


def _q(v: Decimal | None) -> Decimal | None:
    return None if v is None else v.quantize(Q3, rounding=ROUND_HALF_EVEN)


def _pow(base: Decimal, n: int) -> Decimal:
    out = ONE
    for _ in range(n):
        out *= base
    return out


def _path(points: list[tuple[int, Decimal]], start: tuple[int, Decimal], year: int) -> Decimal:
    """Straight line from the base year through the points given; held after the last one."""
    pts = [start, *sorted(p for p in points if p[0] > start[0])]
    if year <= pts[0][0]:
        return pts[0][1]
    for (y0, v0), (y1, v1) in zip(pts, pts[1:]):
        if year <= y1:
            return v0 + (v1 - v0) * D(year - y0) / D(y1 - y0)
    return pts[-1][1]


def normalise(assumptions: dict) -> dict:
    """The assumptions in one canonical form, so that equal choices hash equally."""
    a = assumptions or {}
    horizon = int(a.get("horizonYear") or 2030)
    if horizon not in (2030, 2035):
        raise ScenarioError("The horizon is 2030 or 2035.")
    grid = a.get("gridFactor") or {}
    mode = (grid.get("mode") or "FLAT").upper()
    if mode not in ("FLAT", "TREND", "PATH"):
        raise ScenarioError("The grid factor is FLAT, TREND or PATH.")
    out_grid: dict = {"mode": mode}
    if mode == "TREND":
        out_grid["trendPct"] = str(dec(grid.get("trendPct") or 0))
    if mode == "PATH":
        pts = sorted({int(p["year"]): str(dec(p["value"])) for p in grid.get("path") or []}.items())
        if not pts:
            raise ScenarioError("Give at least one grid factor for the path.")
        if any(D(v) < 0 for _, v in pts):
            raise ScenarioError("A grid factor cannot be negative.")
        out_grid["path"] = [{"year": y, "value": v} for y, v in pts]
    re = sorted({int(p["year"]): str(dec(p["pct"])) for p in a.get("reShare") or []}.items())
    if any(not (ZERO <= D(v) <= HUNDRED) for _, v in re):
        raise ScenarioError("A renewable share is between 0 and 100%.")
    for k in ("productionGrowthPct", "turnoverGrowthPct"):
        if dec(a.get(k) or 0) <= -100:
            raise ScenarioError("Growth must be above −100% a year.")
    return {
        "horizonYear": horizon,
        "productionGrowthPct": str(dec(a.get("productionGrowthPct") or 0)),
        "turnoverGrowthPct": str(dec(a.get("turnoverGrowthPct") or 0)),
        "gridFactor": out_grid,
        "reShare": [{"year": y, "pct": v} for y, v in re],
        "projectIds": sorted(set(a.get("projectIds") or [])),
    }


def canonical(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str, ensure_ascii=False)


def digest(obj) -> str:
    return hashlib.sha256(canonical(obj).encode()).hexdigest()


def _active(p: dict, start_year: int) -> bool:
    return int(p["startYear"]) <= start_year < int(p["startYear"]) + int(p["lifetimeYears"])


def project(base: dict, assumptions: dict, projects: list[dict], targets: list[dict] | None = None) -> dict:
    """The scenario, year by year. ``base`` holds the base year's figures as the run issued them:
    ``fy``, ``values`` (by the keys of BASE_CODES) and ``electricity`` (grid, PPA, solar kWh)."""
    a = normalise(assumptions)
    fy0 = base["fy"]
    y0 = fy_start(fy0)
    last = a["horizonYear"] - 1
    if last <= y0:
        raise ScenarioError(f"The base year {fy0} is already at or past the horizon.")
    v = {k: dec(base["values"].get(k)) for k in BASE_CODES}
    for k in ("S1", "S2_LB", "S2_MB"):
        if v[k] is None:
            raise ScenarioError(f"The base year has no {LABELS[k][0]} figure; it cannot be projected.")
    el = {k: dec(base["electricity"].get(k)) or ZERO for k in ("grid", "ppa", "solar")}
    e_b = el["grid"] + el["ppa"] + el["solar"]
    re_b = el["ppa"] + el["solar"]
    r_b = (re_b / e_b) if e_b else ZERO
    solar_mix = (el["solar"] / re_b) if re_b else ZERO
    lb_kwh_b = el["grid"] + el["ppa"]
    f_b = (v["S2_LB"] * 1000 / lb_kwh_b) if lb_kwh_b else None  # the base year's average grid factor, kg/kWh

    gp, gt = ONE + D(a["productionGrowthPct"]) / HUNDRED, ONE + D(a["turnoverGrowthPct"]) / HUNDRED
    re_pts = [(p["year"] - 1, D(p["pct"]) / HUNDRED) for p in a["reShare"]]  # targets name the year a FY ends
    grid = a["gridFactor"]
    if grid["mode"] == "PATH" and f_b is None:
        raise ScenarioError("The base year bought no grid power, so a grid factor path has nothing to scale.")
    chosen = [p for p in projects if p["id"] in set(a["projectIds"])]
    missing = sorted(set(a["projectIds"]) - {p["id"] for p in chosen})
    if missing:
        raise ScenarioError(f"Unknown {noun(len(missing), 'project')}: {', '.join(missing)}.")

    def factor_ratio(n: int, year: int) -> Decimal:
        if grid["mode"] == "TREND":
            return _pow(ONE + D(grid["trendPct"]) / HUNDRED, n)
        if grid["mode"] == "PATH":
            pts = [(int(p["year"]) - 1, D(p["value"])) for p in grid["path"]]
            value = _path(pts, (y0, f_b), year)
            return ONE if value == f_b else value / f_b
        return ONE

    def share(year: int) -> Decimal:
        return _path(re_pts, (y0, r_b), year) if re_pts else r_b

    def one_year(year: int, with_projects: bool) -> tuple[dict, dict, list[str]]:
        n = year - y0
        g_p, g_t = _pow(gp, n), _pow(gt, n)
        r = share(year)
        fr = factor_ratio(n, year)
        if r == r_b:
            grid_ratio, lb_ratio, re_ratio = g_p, g_p, g_p
        else:
            grid_ratio = g_p * (ONE - r) / (ONE - r_b) if r_b != ONE else ZERO
            lb_ratio = g_p * (ONE - r * solar_mix) / (ONE - r_b * solar_mix) if r_b * solar_mix != ONE else g_p
            re_ratio = g_p * r / r_b if r_b else None
        cut = {"S1": ZERO, "S2": ZERO, "S3": ZERO, "GJ": ZERO}
        if with_projects:
            for p in chosen:
                if not _active(p, year):
                    continue
                amount = dec(p["annualAbatement"])
                if p["abatementUnit"] == "tCO2e" and p.get("scope") in ("S1", "S2", "S3"):
                    cut[p["scope"]] += amount
                elif p["abatementUnit"] == "GJ":
                    cut["GJ"] += amount
        capped: list[str] = []

        def less(gross: Decimal | None, c: Decimal, key: str) -> Decimal | None:
            if gross is None:
                return None
            if c > gross:
                capped.append(key)
                return ZERO
            return gross - c

        s1 = less(v["S1"] * g_p, cut["S1"], "S1")
        s2_lb = less(v["S2_LB"] * lb_ratio * fr, cut["S2"], "S2_LB")
        s2_mb = less(v["S2_MB"] * grid_ratio * fr, cut["S2"], "S2_MB")
        s3 = less(v["S3"] * g_t, cut["S3"], "S3") if v["S3"] is not None else None
        energy = less(v["ENERGY_GJ"] * g_p, cut["GJ"], "ENERGY_GJ") if v["ENERGY_GJ"] is not None else None
        if v["RE_GJ"] is not None and re_ratio is not None:
            re_gj = v["RE_GJ"] * re_ratio
        else:
            re_gj = e_b * g_p * r * KWH_GJ
        rev = v["REVENUE_INR"] * g_t if v["REVENUE_INR"] is not None else None
        pcs = v["PIECES"] * g_p if v["PIECES"] is not None else None
        s12_lb, s12_mb = s1 + s2_lb, s1 + s2_mb
        out = {
            "S1": s1, "S2_LB": s2_lb, "S2_MB": s2_mb, "S3": s3, "S12_LB": s12_lb, "S12_MB": s12_mb,
            "S123_MB": s12_mb + s3 if s3 is not None else None, "ENERGY_GJ": energy,
            "RE_PCT_ELEC": r * HUNDRED if e_b else None,
            "RE_PCT_ENERGY": (re_gj / energy * HUNDRED) if (energy and re_gj is not None) else None,
            "REVENUE_INR": rev, "PIECES": pcs,
            "INTENSITY_REV": (s12_lb / (rev / CRORE)) if rev else None,
            "INTENSITY_REV_MB": (s12_mb / (rev / CRORE)) if rev else None,
            "PER_PIECE": (s12_lb * 1000 / pcs) if pcs else None,
        }
        return out, cut, capped

    def base_row() -> dict:
        s12_lb, s12_mb = v["S1"] + v["S2_LB"], v["S1"] + v["S2_MB"]
        rev, pcs = v["REVENUE_INR"], v["PIECES"]
        return {
            "S1": v["S1"], "S2_LB": v["S2_LB"], "S2_MB": v["S2_MB"], "S3": v["S3"], "S12_LB": s12_lb, "S12_MB": s12_mb,
            "S123_MB": s12_mb + v["S3"] if v["S3"] is not None else None, "ENERGY_GJ": v["ENERGY_GJ"],
            "RE_PCT_ELEC": r_b * HUNDRED if e_b else None,
            "RE_PCT_ENERGY": (v["RE_GJ"] / v["ENERGY_GJ"] * HUNDRED) if (v["ENERGY_GJ"] and v["RE_GJ"] is not None) else None,
            "REVENUE_INR": rev, "PIECES": pcs,
            "INTENSITY_REV": (s12_lb / (rev / CRORE)) if rev else None,
            "INTENSITY_REV_MB": (s12_mb / (rev / CRORE)) if rev else None,
            "PER_PIECE": (s12_lb * 1000 / pcs) if pcs else None,
        }

    def fmt(row: dict) -> dict:
        return {k: (float(_q(row[k])) if row.get(k) is not None else None) for k in SERIES}

    b0 = fmt(base_row())
    years = [{"fy": fy0, "year": y0 + 1, "isBase": True, "baseline": b0, "scenario": b0,
              "abated": {"S1": 0.0, "S2": 0.0, "S3": 0.0, "GJ": 0.0}, "capped": []}]
    for year in range(y0 + 1, last + 1):
        bl, _, _ = one_year(year, False)
        sc, cut, capped = one_year(year, True)
        years.append({"fy": fy_label(year), "year": year + 1, "isBase": False, "baseline": fmt(bl), "scenario": fmt(sc),
                      "abated": {k: float(_q(x)) for k, x in cut.items()}, "capped": capped})

    tgt = []
    for t in targets or []:
        row = next((y for y in years if y["fy"] == t["fy"]), None)
        got = row["scenario"].get(t["metric"]) if row else None
        want = float(dec(t["value"]))
        tgt.append({**t, "value": want, "scenarioValue": got,
                    "gap": (float(_q(dec(got) - dec(want))) if got is not None else None),
                    "met": (got is not None and ((got <= want) if t.get("direction", "DECREASE") == "DECREASE" else (got >= want)))})

    water = [p["id"] for p in chosen if p["abatementUnit"] == "kL"]
    return {
        "engineVersion": ENGINE_VERSION, "baseFy": fy0, "horizonYear": a["horizonYear"], "assumptions": a,
        "gridFactorBase": float(_q(f_b)) if f_b is not None else None,
        "reShareBase": float(_q(r_b * HUNDRED)) if e_b else None,
        "years": years, "targets": tgt, "notModelled": water,
        "labels": {k: {"label": LABELS[k][0], "unit": LABELS[k][1]} for k in SERIES},
    }


def inputs_of(base: dict, assumptions: dict, projects: list[dict], targets: list[dict]) -> dict:
    """Everything the result depends on, in the form that is hashed and stored."""
    a = normalise(assumptions)
    keep = ("id", "code", "name", "scope", "annualAbatement", "abatementUnit", "startYear", "lifetimeYears")
    used = sorted(({k: p.get(k) for k in keep} for p in projects if p["id"] in set(a["projectIds"])), key=lambda p: p["id"])
    return {"engineVersion": ENGINE_VERSION, "base": base, "assumptions": a, "projects": used, "targets": targets}


def run(inputs: dict) -> tuple[dict, str, str]:
    """Compute from stored inputs: the outputs and both hashes."""
    out = project(inputs["base"], inputs["assumptions"], inputs["projects"], inputs["targets"])
    return out, digest(inputs), digest(out)
