"""Scope 3 by line item. Pure and deterministic, like ``calc.compute``: the same
lines, factors and settings always give the same figures. No clock, no AI.

Each line (an approved import line, or an entry the ledger already holds) gets
one factor, chosen by a fixed precedence:

    supplier-specific > site-specific > national (e.g. CEA for the period)
    > published defaults (IPCC, DEFRA, EEIO) > the published factor set

matched on activity, category, unit, region and the period the year ends in.
Within a level the more specific region wins, then the latest valid-from date,
then the highest version, then the id. A factor nobody has approved is never a
candidate.

The method follows from what was used (supplier-specific, hybrid, average-data,
spend-based), and each line gets a GHG Protocol data-quality score from five
indicators (technology, temporal, geographical, completeness, reliability; 1
best, 5 worst). A category's score is the emission-weighted mean of its lines.

A category with a line that cannot be calculated has no total, and says which
lines and why: missing is never zero.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date

from ..access import fy_bounds, fy_of
from . import gwp as G
from .catalog import CATEGORIES, EOL_ROUTES, LEDGER_LINES, METHOD_KEYS, METHOD_LABEL, METHOD_SHORT, SET_FACTORS

LEVEL_RANK = {"SUPPLIER": 0, "SITE": 1, "NATIONAL": 2, "DEFAULT": 3, "SET": 4}
TECHNOLOGY = {"SUPPLIER_SPECIFIC": 1, "HYBRID": 2, "AVERAGE_DATA": 3, "SPEND": 4}
RELIABILITY = {"CEA": 2, "IPCC": 2, "DEFRA": 2, "GHG_PROTOCOL": 2, "EEIO": 3, "CUSTOM": 4, "SET": 4}
SUPPLIER_SOURCES = ("supplier_portal", "higg_import")


@dataclass(frozen=True)
class Line:
    key: str
    fy: str
    cat: int
    at: str | None
    q: float
    u: str
    desc: str | None = None
    mg: str | None = None
    pid: str | None = None
    sup: str | None = None
    plant: str | None = None
    region: str = "IN"
    src: str = "ledger"
    hint: str | None = None
    compl: int | None = None
    records: tuple[str, ...] = ()
    reported: float | None = None  # tCO2e the supplier reported for this spend
    verified: bool = False  # the reported figure was verified by a third party (e.g. a verified Higg FEM)


@dataclass(frozen=True)
class Factor:
    id: str
    label: str
    level: str
    at: str
    au: str
    cat: int | None
    region: str
    valid_from: date
    valid_to: date | None
    version: int = 1
    source: str = "CUSTOM"
    pid: str | None = None
    plant: str | None = None
    kind: str = "PER_UNIT"
    co2e: float | None = None  # kg CO2e per unit
    gases: tuple[tuple[str, float], ...] = ()
    facility: float | None = None
    share: float | None = None
    year: int | None = None
    verified: bool = False
    real: bool = True  # False for a supplier's reported total standing in as a factor


@dataclass
class LineOut:
    line: Line
    factor: Factor | None = None
    method: str | None = None
    t: float | None = None
    dqi: float | None = None
    parts: dict = field(default_factory=dict)
    note: str | None = None


def _country(region: str | None) -> str:
    return (region or "IN").split("-")[0]


def _region_rank(f: Factor, line: Line) -> int | None:
    if f.region == line.region:
        return 0
    if f.region == _country(line.region):
        return 1
    if f.region == "GLOBAL":
        return 2
    return None


def same_supplier(a: str | None, b: str | None, codes: dict[str, str] | None) -> bool:
    """A supplier has one record per year; its code ties them together."""
    if not a or not b:
        return False
    if a == b:
        return True
    return bool(codes) and codes.get(a) is not None and codes.get(a) == codes.get(b)


def select(line: Line, factors: list[Factor], ref: date, codes: dict[str, str] | None = None) -> Factor | None:
    """The factor this line uses: deterministic precedence, see the module docstring."""
    best, best_key = None, None
    for f in factors:
        if f.level == "SUPPLIER":
            if not same_supplier(f.pid, line.pid, codes):
                continue
            if f.at != "*" and f.at != line.at:
                continue
        elif f.at != line.at:
            continue
        if f.cat is not None and f.cat != line.cat:
            continue
        if f.kind == "PER_UNIT" and f.au != line.u:
            continue
        if f.level == "SITE" and (not f.plant or f.plant != line.plant):
            continue
        if not (f.valid_from <= ref and (f.valid_to is None or ref < f.valid_to)):
            continue
        rr = _region_rank(f, line)
        if rr is None:
            continue
        k = (LEVEL_RANK[f.level], 0 if f.real else 1, rr, 0 if f.kind == "PER_UNIT" else 1, -f.valid_from.toordinal(), -f.version, f.id)
        if best_key is None or k < best_key:
            best, best_key = f, k
    return best


def factor_kg(f: Factor, gwp_set: str) -> tuple[float | None, str | None]:
    if f.co2e is not None:
        return f.co2e, None
    if f.gases:
        return G.co2e(dict(f.gases), gwp_set)
    return None, f"{f.label} has no value."


def method_of(line: Line, f: Factor | None) -> str:
    if line.reported is not None or (f is not None and f.level == "SUPPLIER"):
        return "SUPPLIER_SPECIFIC"
    if line.hint == "HYBRID" or (line.pid and line.u != "INR" and line.src in SUPPLIER_SOURCES):
        return "HYBRID"
    return "SPEND" if line.u == "INR" else "AVERAGE_DATA"


def _temporal(year: int | None, fy: str) -> int:
    if year is None:
        return 4
    d = fy_bounds(fy)[1].year - year
    return 1 if d <= 1 else 2 if d <= 3 else 3 if d <= 6 else 4 if d <= 10 else 5


def dqi(line: Line, f: Factor | None, method: str) -> tuple[float, dict]:
    if line.reported is not None:
        # Verified data ranks above self-assessed (WS4): reliability 1 against 3.
        parts = {"technology": 1, "temporal": 1, "geographical": 1, "completeness": line.compl or 2, "reliability": 1 if line.verified else 3}
    else:
        assert f is not None
        rr = _region_rank(f, line)
        geo = 3 if f.level == "SET" else {0: 1, 1: 2, 2: 4}.get(rr if rr is not None else 2, 4)
        if f.level == "SUPPLIER":
            rel = 1 if f.verified else 3
        else:
            rel = RELIABILITY.get(f.source, 4)
        parts = {"technology": TECHNOLOGY[method], "temporal": _temporal(f.year, line.fy), "geographical": geo,
                 "completeness": line.compl or (2 if line.src == "ledger" else 3), "reliability": rel}
    return round(sum(parts.values()) / 5, 2), parts


def ledger_lines(fy: str, records, overrides, partner_fy: dict | None = None) -> list[Line]:
    """What the ledger already holds for the year, as lines. Supplier totals reported in the
    value-chain survey replace the spend-based estimate for that supplier's share of the spend."""
    by_metric: dict[str, list] = defaultdict(list)
    for r in records:
        if r.metric in LEDGER_LINES and fy_of(r.month) == fy:
            by_metric[r.metric].append(r)
    out: list[Line] = []
    for metric in sorted(by_metric):
        rs = sorted(by_metric[metric], key=lambda r: r.id)
        cat, at, mg = LEDGER_LINES[metric]
        unit = "INR" if metric.endswith("_INR") else ("L" if metric == "DG_DIESEL_L" else "kWh" if metric == "ELEC_GRID_KWH"
                                                     else "tkm" if metric.endswith("_TKM") else "pkm" if metric.endswith("_PKM") else "t")
        total = sum(r.value for r in rs)
        ids = tuple(r.id for r in rs)
        ovs = sorted((o for o in overrides if o.category_metric == metric and (partner_fy or {}).get(o.partner_id, fy) == fy),
                     key=lambda o: o.partner_id) if cat == 1 else []
        for o in ovs:
            verified, src = getattr(o, "verified", False), getattr(o, "source", "supplier_portal")
            out.append(Line(key=f"partner:{o.partner_id}:{metric}", fy=fy, cat=cat, at=at, q=o.spend_inr, u="INR", mg=mg, pid=o.partner_id,
                            src=src, reported=o.tco2e, verified=verified,
                            desc=("Supplier emissions from its Higg FEM" if src == "higg_import" else "Supplier-reported emissions")
                            + (" (verified)" if verified else "") + " for its share of the spend"))
        rest = max(total - sum(o.spend_inr for o in ovs), 0) if ovs else total
        out.append(Line(key=f"rec:{metric}", fy=fy, cat=cat, at=at, q=rest, u=unit, mg=mg, records=ids,
                        desc="From approved entries" + (" (less the suppliers that reported their own figure)" if ovs else "")))
    return out


def _eol_split(lines: list[Line], eol: dict | None) -> list[Line]:
    """Category 12: tonnes sold split over the company's end-of-life routes, when it has set them."""
    if not eol:
        return lines
    shares = {k: float(v) for k, v in sorted(eol.items()) if k in EOL_ROUTES and float(v) > 0}
    if not shares:
        return lines
    out = []
    for ln in lines:
        if ln.cat != 12 or ln.at != "eol.textile":
            out.append(ln)
            continue
        tot = sum(shares.values())
        for route, s in shares.items():
            out.append(Line(**{**ln.__dict__, "key": f"{ln.key}:{route}", "at": EOL_ROUTES[route], "q": ln.q * s / tot,
                               "desc": f"{ln.desc or 'Product sold'}: {round(s * 100 / tot, 1)}% {route} (company assumption)"}))
    return out


def set_factors(sets, fy: str) -> list[Factor]:
    """The published factor set in force in the year's last month, as the last fallback."""
    from ..calc import resolve_set

    fs = resolve_set(sets, fy_bounds(fy)[1])
    if fs is None:
        return []
    out = []
    per_activity: dict[str, int] = defaultdict(int)
    for at, _cat in SET_FACTORS.values():
        per_activity[at] += 1
    for code, (at, cat) in sorted(SET_FACTORS.items()):
        if code in fs.factors:
            fid, v = fs.factors[code]
            au = {"spend": "INR", "wtt": "L", "td_loss": "kWh", "freight": "tkm", "waste": "t", "travel": "pkm", "commute": "pkm", "eol": "t"}[at.split(".")[0]]
            # The set's only factor for an activity serves every category using it (waste in 5, and in 12
            # once the end-of-life split is set); an activity with one factor per category keeps them apart.
            cat = cat if per_activity[at] > 1 else None
            out.append(Factor(id=fid, label=f"{fs.code} v{fs.version} {code}", level="SET", at=at, au=au, cat=cat, region="IN",
                              valid_from=fs.effective_from, valid_to=fs.effective_to, version=fs.version, source="SET", co2e=v,
                              year=fs.effective_from.year))
    return out


def library_factors(rows: list[dict]) -> list[Factor]:
    out = []
    for f in rows:
        out.append(Factor(id=f["id"], label=f"{f['name']} (v{f['version']})", level=f["level"], at=f["at"], au=f["au"], cat=f.get("cat"),
                          region=f.get("region") or "IN", valid_from=date.fromisoformat(f["from"]),
                          valid_to=date.fromisoformat(f["to"]) if f.get("to") else None, version=f.get("version", 1), source=f.get("source", "CUSTOM"),
                          pid=f.get("pid"), plant=f.get("plant"), kind=f.get("kind", "PER_UNIT"), co2e=f.get("co2e"),
                          gases=tuple(sorted((f.get("gases") or {}).items())), facility=f.get("facility"), share=f.get("share"),
                          year=f.get("year"), verified=bool(f.get("verified"))))
    return out


def import_lines(rows: list[dict], mappings: dict) -> list[Line]:
    out = []
    for x in rows:
        at = x.get("at") or (mappings.get(str(x["cat"]), {}).get((x.get("mg") or "").strip().lower()) if x.get("mg") else None)
        out.append(Line(key=f"line:{x['id']}", fy=x["fy"], cat=int(x["cat"]), at=at, q=float(x["q"]), u=x["u"], desc=x.get("desc"),
                        mg=x.get("mg"), pid=x.get("pid"), sup=x.get("sup"), plant=x.get("plant"), region=x.get("region") or "IN",
                        src=x.get("src") or "manual", hint=x.get("hint"), compl=x.get("compl")))
    return out


def compute_lines(fy: str, lines: list[Line], factors: list[Factor], gwp_set: str, codes: dict[str, str] | None = None) -> list[LineOut]:
    ref = fy_bounds(fy)[1]
    outs: list[LineOut] = []
    alloc: dict[str, list[LineOut]] = defaultdict(list)
    for ln in sorted(lines, key=lambda x: x.key):
        o = LineOut(ln)
        if ln.reported is not None:
            o.method = "SUPPLIER_SPECIFIC"
            o.t = round(ln.reported, 6)
            o.dqi, o.parts = dqi(ln, None, o.method)
            outs.append(o)
            continue
        if not ln.at:
            o.note = "No activity for this line: add its material group to the mapping table."
            outs.append(o)
            continue
        f = select(ln, factors, ref, codes)
        if f is None:
            o.note = f"No approved factor for {ln.at} in {ln.u} for {fy}."
            outs.append(o)
            continue
        o.factor, o.method = f, method_of(ln, f)
        o.dqi, o.parts = dqi(ln, f, o.method)
        if f.kind == "ALLOCATION":
            alloc[f.id].append(o)
        else:
            kg, why = factor_kg(f, gwp_set)
            if kg is None:
                o.note = why
            else:
                o.t = round(ln.q * kg / 1000.0, 6)
        outs.append(o)
    # A supplier's facility total × the company's share of its output, spread over its lines by quantity.
    for fid in sorted(alloc):
        group = alloc[fid]
        f = group[0].factor
        if f.facility is None or f.share is None:
            for o in group:
                o.note = f"{f.label} has no facility total or share."
            continue
        total_t = f.facility * f.share / 100.0
        qs = [o.line.q for o in group]
        same_unit = len({o.line.u for o in group}) == 1 and sum(qs) > 0
        for o in group:
            w = (o.line.q / sum(qs)) if same_unit else 1 / len(group)
            o.t = round(total_t * w, 6)
            o.note = f"{round(f.share, 2)}% of the supplier facility's {round(f.facility, 3)} tCO2e"
    return outs


def _cat_note(cat: int, rel: tuple[str, str | None] | None) -> str:
    r, j = rel or ("UNDECIDED", None)
    if r == "NOT_RELEVANT":
        return f"Not relevant: {j}" if j else "Not relevant."
    if r == "RELEVANT":
        return "Relevant, but no data yet."
    return "No data. Whether this category is relevant has not been decided."


def category_results(fy: str, outs: list[LineOut], relevance: dict) -> list:
    """Results per category and for Scope 3 as a whole."""
    from ..calc import Result

    res: list = []
    by_cat: dict[int, list[LineOut]] = defaultdict(list)
    for o in outs:
        by_cat[o.line.cat].append(o)
    tot_t, tot_w, tot_m = 0.0, 0.0, defaultdict(float)
    tot_inputs, tot_factors, calculated = set(), set(), 0
    for n in sorted(CATEGORIES):
        code = f"GHG_S3_C{n}"
        group = by_cat.get(n, [])
        rel = relevance.get(str(n))
        if not group:
            res.append(Result(code, None, None, fy, None, "tCO2e", "Σ lines", note=_cat_note(n, rel)))
            continue
        inputs = sorted({i for o in group for i in o.line.records} | {o.line.key for o in group if o.line.key.startswith("line:")})
        facs = sorted({o.factor.id for o in group if o.factor is not None and o.factor.real})
        bad = [o for o in group if o.t is None]
        if bad:
            why = sorted({o.note or "cannot be calculated" for o in bad})
            res.append(Result(code, None, None, fy, None, "tCO2e", "Σ line quantity × selected factor", inputs, facs,
                              f"Cannot be computed — {len(bad)} of {len(group)} lines: {'; '.join(why)[:400]}"))
            continue
        t = sum(o.t for o in group)
        by_m: dict[str, float] = defaultdict(float)
        for o in group:
            by_m[o.method] += o.t
        w = sum(o.dqi * o.t for o in group) / t if t > 0 else sum(o.dqi for o in group) / len(group)
        shares = {m: (by_m[m] * 100 / t if t > 0 else 0.0) for m in METHOD_KEYS}
        note = f"DQI {round(w, 1)} · " + " · ".join(f"{METHOD_LABEL[m].lower()} {round(shares[m], 1)}%" for m in METHOD_KEYS if shares[m])
        res.append(Result(code, None, None, fy, round(t, 6), "tCO2e", "Σ line quantity × selected factor; supplier totals as reported",
                          inputs, facs, note))
        res.append(Result(f"S3_DQI_C{n}", None, None, fy, round(w, 2), "score", "emission-weighted mean of line scores", inputs, facs))
        if t > 0:
            for m in METHOD_KEYS:
                res.append(Result(f"S3_SHARE_{METHOD_SHORT[m]}_C{n}", None, None, fy, round(shares[m], 1), "%",
                                  f"{METHOD_LABEL[m].lower()} tCO2e ÷ category tCO2e × 100", inputs, facs))
        calculated += 1
        tot_t += t
        tot_w += w * t
        for m, v in by_m.items():
            tot_m[m] += v
        tot_inputs |= set(inputs)
        tot_factors |= set(facs)
    relevant = sum(1 for v in relevance.values() if v and v[0] == "RELEVANT")
    note = f"{calculated} of 15 categories calculated; {relevant} marked relevant."
    ins, fs = sorted(tot_inputs), sorted(tot_factors)
    res.append(Result("GHG_S3_TOTAL", None, None, fy, round(tot_t, 6) if calculated else None, "tCO2e", "Σ categories calculated", ins, fs, note))
    if calculated and tot_t > 0:
        res.append(Result("S3_DQI_TOTAL", None, None, fy, round(tot_w / tot_t, 2), "score", "emission-weighted mean of category scores", ins, fs))
        for m in METHOD_KEYS:
            res.append(Result(f"S3_SHARE_{METHOD_SHORT[m]}_TOTAL", None, None, fy, round(tot_m[m] * 100 / tot_t, 1), "%",
                              f"{METHOD_LABEL[m].lower()} tCO2e ÷ Scope 3 tCO2e × 100", ins, fs))
    return res


def _reported_label(o) -> str:
    """What a supplier's own figure is, for the line it prices (unchanged for survey figures as before WS4)."""
    src, verified = getattr(o, "source", "supplier_portal"), getattr(o, "verified", False)
    base = "Supplier's Higg FEM, accepted in review" if src == "higg_import" else "Reported by the supplier in the value-chain survey"
    return base + (" (verified)" if verified else "")


def compute(fys: list[str], records, sets, overrides, s3: dict) -> tuple[list, list[LineOut]]:
    """All Scope 3 results for ``fys`` and the line-level breakdown behind them."""
    gwp_set = s3.get("gwp") or "AR5"
    lib = library_factors(s3.get("factors") or [])
    partner_fy = s3.get("partnerFy") or {}

    def reported(fy: str) -> list[Factor]:
        # A supplier's survey total, as kg CO2e per rupee of its spend, for lines that name that supplier.
        return [Factor(id=f"partner:{o.partner_id}", label=_reported_label(o), level="SUPPLIER", at="*",
                       au="INR", cat=1, region="IN", valid_from=fy_bounds(fy)[0], valid_to=None, source="SUPPLIER", pid=o.partner_id,
                       co2e=o.tco2e * 1000 / o.spend_inr, year=fy_bounds(fy)[1].year, verified=getattr(o, "verified", False), real=False)
                for o in sorted(overrides, key=lambda o: o.partner_id) if o.spend_inr > 0 and partner_fy.get(o.partner_id, fy) == fy]

    mappings = {str(k): {kk.strip().lower(): vv for kk, vv in v.items()} for k, v in (s3.get("mappings") or {}).items()}
    all_res, all_out = [], []
    for fy in fys:
        imported = import_lines([x for x in (s3.get("lines") or []) if x["fy"] == fy], mappings)
        covered = {(ln.cat, ln.at) for ln in imported if ln.at}
        ledger = [ln for ln in ledger_lines(fy, records, overrides, partner_fy) if (ln.cat, ln.at) not in covered]
        lines = _eol_split(ledger + imported, s3.get("eol"))
        factors = lib + set_factors(sets, fy) + reported(fy)
        outs = compute_lines(fy, lines, factors, gwp_set, s3.get("partnerCode") or {})
        all_out += outs
        all_res += category_results(fy, outs, (s3.get("relevance") or {}).get(fy) or {})
    return all_res, all_out
