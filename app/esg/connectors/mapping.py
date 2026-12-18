"""Mapping a source row onto a portal entry. Pure functions: no database, no clock.

A mapping template version holds a *spec*::

    {
      "columns":  {"site": "Plant", "date": "Posting Date", "value": "Quantity", "unit": "UoM", "metric": ["Material"]},
      "metric":   {"by": "map", "fixed": null, "map": {"HSD": "DG_DIESEL_L", "PETROL": null}},
      "site":     {"by": "map", "map": {"P101": "KTW-S01"}},
      "date":     {"format": "DD.MM.YYYY"},
      "unit":     {"fixed": null, "map": {"LTR": "L"}},
      "sign":     "as_is",          # or "flip": a goods issue exported as a negative quantity
      "scale":    1,                # e.g. 1000 when the source reports thousands
      "aggregate": "sum",           # how rows of one site, metric and period make one entry: sum | avg | last
      "aggregateBy": {"HC_EMP_PERM_M": "last"},  # per metric, for stocks such as headcount among flows
      "filters":  [{"column": "Movement Type", "op": "in", "values": ["101"]}]
    }

``metric.map`` and ``site.map`` keys match without case or extra spaces. A
metric mapped to ``null`` is a row the portal does not track: it is skipped,
not rejected. Several metric columns are joined with " / " before the lookup
("Permanent employee / Male").

Rows of a corporate metric (headcount, purchases) go to the company's
corporate site whatever site the row names; annual metrics are filed for the
financial year (April to March) in March, quarterly ones in the quarter's last
month, as the rest of the portal keeps them.
"""

from __future__ import annotations

import calendar
import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from statistics import fmean

from ..catalog import METRIC_BY_CODE
from ..formatting import IST, noun
from ..units import UnitError, allowed_units, to_canonical

AGGREGATES = ("sum", "avg", "last")
SITE_BY = ("code", "name", "map", "meter")
METRIC_BY = ("fixed", "map", "meter")
SIGNS = ("as_is", "flip")
FILTER_OPS = ("in", "not_in")
DATE_FORMATS = {
    "auto": None, "DD-MM-YYYY": "%d-%m-%Y", "DD.MM.YYYY": "%d.%m.%Y", "DD/MM/YYYY": "%d/%m/%Y", "MM/DD/YYYY": "%m/%d/%Y",
    "YYYY-MM-DD": "%Y-%m-%d", "YYYYMMDD": "%Y%m%d", "DD-MMM-YYYY": "%d-%b-%Y", "MMM-YYYY": "%b-%Y", "MM-YYYY": "%m-%Y",
}
# Day first, as Indian systems write dates. Month-only forms are the first of the month.
_AUTO = ("%Y-%m-%d", "%d-%m-%Y", "%d.%m.%Y", "%d/%m/%Y", "%d-%b-%Y", "%d %b %Y", "%d-%b-%y", "%Y%m%d", "%b-%Y", "%b %Y", "%B %Y", "%Y-%m", "%m-%Y")
# What an Excel date cell becomes when the workbook is read (see routers.assurance._read_table).
_CELL = ("%Y-%m-%d", "%b-%Y")
METER_METRIC = {"ELECTRICITY": "ELEC_GRID_KWH", "OPEN_ACCESS": "ELEC_PPA_KWH", "WATER": "WATER_MUNICIPAL_KL", "GAS": "PNG_SCM"}
FIELDS = ("site", "date", "value", "unit", "metric")

# A unit as ERP, HR and meter systems write it -> the portal's unit.
UNIT_ALIASES = {"litre": "L", "litres": "L", "liter": "L", "liters": "L", "ltr": "L", "ltrs": "L", "lit": "L", "l": "L",
                "kilolitre": "kL", "kilolitres": "kL", "kl": "kL", "cum": "m3", "cu m": "m3", "m³": "m3", "m3": "m3",
                "tonne": "t", "tonnes": "t", "ton": "t", "tons": "t", "mt": "MT", "kgs": "kg", "kilogram": "kg", "kg": "kg",
                "unit": "kWh", "units": "kWh", "kwhr": "kWh", "kwh": "kWh", "mwh": "MWh", "hrs": "h", "hours": "h", "hour": "h",
                "nos": "nos", "no": "nos", "number": "count", "count": "count", "headcount": "count", "pax": "count",
                "rs": "INR", "inr": "INR", "₹": "INR", "scm": "scm", "sm3": "scm"}


def norm(s: object) -> str:
    return re.sub(r"\s+", " ", str(s if s is not None else "").strip()).casefold()


def row_hash(raw: dict) -> str:
    """The same source row always gives the same hash, whatever order its columns came in."""
    body = json.dumps({str(k): "" if v is None else str(v).strip() for k, v in raw.items()}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(body.encode()).hexdigest()


# ── the spec ────────────────────────────────────────────────────────────────
def normalise(spec: dict | None) -> dict:
    """A spec with every key present, so the rest of the code need not check."""
    s = dict(spec or {})
    cols = dict(s.get("columns") or {})
    mc = cols.get("metric")
    cols["metric"] = [c for c in ([mc] if isinstance(mc, str) else (mc or [])) if c]
    for f in ("site", "date", "value", "unit"):
        cols[f] = (cols.get(f) or None)
    metric = {"by": "fixed", "fixed": None, "map": {}, **(s.get("metric") or {})}
    site = {"by": "code", "map": {}, **(s.get("site") or {})}
    unit = {"fixed": None, "map": {}, **(s.get("unit") or {})}
    return {
        "columns": cols, "metric": metric, "site": site, "unit": unit,
        "date": {"format": "auto", **(s.get("date") or {})},
        "sign": s.get("sign") or "as_is", "scale": s.get("scale") if s.get("scale") not in (None, "") else 1,
        "aggregate": s.get("aggregate") or "sum",
        "aggregateBy": {k: v for k, v in (s.get("aggregateBy") or {}).items() if k and v},
        "filters": [f for f in (s.get("filters") or []) if f and f.get("column")],
    }


def spec_hash(spec: dict | None) -> str:
    """Identifies a mapping: a preview counts for publishing only while the mapping it was made with is unchanged."""
    return hashlib.sha256(json.dumps(normalise(spec), sort_keys=True, default=str).encode()).hexdigest()


def target_metrics(spec: dict) -> set[str]:
    s = normalise(spec)
    if s["metric"]["by"] == "fixed":
        return {s["metric"]["fixed"]} if s["metric"]["fixed"] else set()
    if s["metric"]["by"] == "meter":
        return set(METER_METRIC.values())
    return {v for v in s["metric"]["map"].values() if v}


def check(spec: dict, columns: list[str] | None = None) -> list[str]:
    """What is wrong with a spec, in words; empty when it can be used. With ``columns``,
    also that every column it names is in the file."""
    s, out = normalise(spec), []
    cols, m, site = s["columns"], s["metric"], s["site"]
    if not cols["value"]:
        out.append("Choose the column that holds the value.")
    if not cols["date"]:
        out.append("Choose the column that holds the date or month.")
    if m["by"] not in METRIC_BY:
        out.append(f"Metric lookup must be one of: {', '.join(METRIC_BY)}.")
    elif m["by"] == "fixed":
        if not m["fixed"]:
            out.append("Choose the metric every row is for.")
        elif m["fixed"] not in METRIC_BY_CODE:
            out.append(f"Unknown metric code {m['fixed']}.")
    elif m["by"] == "map":
        if not cols["metric"]:
            out.append("Choose the column (or columns) that say which metric a row is.")
        bad = sorted({v for v in m["map"].values() if v and v not in METRIC_BY_CODE})
        if bad:
            out.append(f"Unknown metric {noun(len(bad), 'code')}: {', '.join(bad)}.")
        if not any(m["map"].values()):
            out.append("Map at least one source value to a metric.")
    elif m["by"] == "meter" and site["by"] != "meter":
        out.append("The metric can come from the meter only when sites are found by meter number.")
    if site["by"] not in SITE_BY:
        out.append(f"Site lookup must be one of: {', '.join(SITE_BY)}.")
    needs_site = any(METRIC_BY_CODE.get(c, {}).get("siteScope") != "CORPORATE" for c in target_metrics(spec))
    if needs_site and not cols["site"]:
        out.append("Choose the column that names the site (plant, location or meter).")
    if s["date"]["format"] not in DATE_FORMATS:
        out.append(f"Date format must be one of: {', '.join(DATE_FORMATS)}.")
    if s["sign"] not in SIGNS:
        out.append("Sign must be as_is or flip.")
    try:
        if float(s["scale"]) == 0:
            out.append("Scale cannot be zero.")
    except (TypeError, ValueError):
        out.append("Scale must be a number.")
    if s["aggregate"] not in AGGREGATES:
        out.append(f"Aggregation must be one of: {', '.join(AGGREGATES)}.")
    for code, how in s["aggregateBy"].items():
        if code not in METRIC_BY_CODE:
            out.append(f"Aggregation is set for an unknown metric code {code}.")
        elif how not in AGGREGATES:
            out.append(f"Aggregation for {code} must be one of: {', '.join(AGGREGATES)}.")
    for f in s["filters"]:
        if f.get("op", "in") not in FILTER_OPS:
            out.append(f"Filter on {f['column']}: the test must be one of {', '.join(FILTER_OPS)}.")
    if s["unit"]["fixed"] and not cols["unit"]:
        fixed = s["unit"]["fixed"]
        for code in target_metrics(spec):
            meta = METRIC_BY_CODE.get(code)
            if meta and resolve_unit(fixed, meta["unit"], s["unit"]["map"]) is None:
                out.append(f"Unit {fixed} cannot be converted to {meta['unit']} for {meta['name']}.")
    if columns is not None:
        have = set(columns)
        named = [c for c in (cols["site"], cols["date"], cols["value"], cols["unit"], *cols["metric"], *(f["column"] for f in s["filters"])) if c]
        missing = [c for c in dict.fromkeys(named) if c not in have]
        if missing:
            out.append(f"Not in the file: {', '.join(missing)}.")
    return out


# ── reading values ──────────────────────────────────────────────────────────
def parse_number(v: object) -> float | None:
    """1,23,456.50 and 123456.5 are the same number; (12.5) and 12.5- (as SAP writes it) are negative."""
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v) if v == v and v not in (float("inf"), float("-inf")) else None
    t = str(v or "").strip().replace(" ", "").replace(" ", "").replace(",", "")
    neg = False
    if t.startswith("(") and t.endswith(")"):
        neg, t = True, t[1:-1]
    if t.endswith("-") and len(t) > 1:
        neg, t = not neg, t[:-1]
    if not re.fullmatch(r"[+-]?(\d+(\.\d*)?|\.\d+)", t):
        return None
    out = float(t)
    return -out if neg else out


def parse_date(v: object, fmt: str = "auto") -> date | None:
    if isinstance(v, datetime):
        return (v.astimezone(IST) if v.tzinfo else v).date()
    if isinstance(v, date):
        return v
    t = str(v or "").strip()
    if not t:
        return None
    if "T" in t or re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}(:\d{2})?.*", t):
        try:
            d = datetime.fromisoformat(t.replace("Z", "+00:00"))
            return (d.astimezone(IST) if d.tzinfo else d).date()
        except ValueError:
            pass
    want = DATE_FORMATS.get(fmt)
    tries = ((want,) + _CELL) if want else _AUTO
    for f in tries:
        try:
            return datetime.strptime(t, f).date()
        except ValueError:
            continue
    return None


def resolve_unit(raw: str | None, canonical: str, unit_map: dict | None = None) -> str | None:
    u = (raw or "").strip()
    mapped = {norm(k): v for k, v in (unit_map or {}).items() if v}
    if norm(u) in mapped:
        u = str(mapped[norm(u)]).strip()
    allowed = allowed_units(canonical)
    if u in allowed:
        return u
    ci = [a for a in allowed if a.lower() == u.lower()]
    if len(ci) == 1:
        return ci[0]
    al = UNIT_ALIASES.get(u.lower())
    return al if al in allowed else None


def entry_month(metric_code: str, d: date) -> date:
    """The month an entry for this date is kept in: the month itself, the quarter's last
    month, or March of the financial year."""
    freq = METRIC_BY_CODE[metric_code].get("frequency", "MONTHLY")
    if freq == "ANNUAL":
        return date(d.year + 1 if d.month >= 4 else d.year, 3, 1)
    if freq == "QUARTERLY":
        return date(d.year, (d.month - 1) // 3 * 3 + 3, 1)
    return date(d.year, d.month, 1)


def period_label(metric_code: str, month: date) -> str:
    freq = METRIC_BY_CODE[metric_code].get("frequency", "MONTHLY")
    if freq == "ANNUAL":
        return f"FY {month.year - 1}-{str(month.year)[2:]}"
    if freq == "QUARTERLY":
        q = {6: 1, 9: 2, 12: 3, 3: 4}[month.month]
        fy = month.year if month.month == 3 else month.year + 1
        return f"Q{q} FY {fy - 1}-{str(fy)[2:]}"
    return month.strftime("%b %Y")


def period_end(month: date) -> date:
    return date(month.year, month.month, calendar.monthrange(month.year, month.month)[1])


# ── one row ─────────────────────────────────────────────────────────────────
@dataclass
class Lookups:
    """What a row is checked against: the company's sites, its meters, the closed months and today."""

    sites: dict[str, dict]  # plantId -> {"id", "code", "name", "siteType"}
    meters: dict[str, tuple[str, str]] = field(default_factory=dict)  # meter or account number (normalised) -> (plantId, kind)
    closed: set[date] = field(default_factory=set)
    today: date = field(default_factory=date.today)

    def __post_init__(self) -> None:
        self.by_code = {norm(s["code"]): s for s in self.sites.values()}
        self.by_name = {norm(s["name"]): s for s in self.sites.values()}
        corp = [s for s in self.sites.values() if s.get("siteType") == "OFFICE"]
        self.corporate = sorted(corp, key=lambda s: s["code"])[0] if corp else None


@dataclass
class Mapped:
    status: str  # ACCEPTED | REJECTED | SKIPPED
    errors: list[dict] = field(default_factory=list)
    note: str | None = None
    plantId: str | None = None
    siteCode: str | None = None
    metricCode: str | None = None
    month: date | None = None
    observedOn: date | None = None
    value: float | None = None
    unit: str | None = None
    sourceValue: float | None = None
    sourceUnit: str | None = None
    conversionNote: str | None = None

    def out(self) -> dict:
        return {"status": self.status, "errors": self.errors, "note": self.note, "siteCode": self.siteCode, "metricCode": self.metricCode,
                "metricName": METRIC_BY_CODE[self.metricCode]["name"] if self.metricCode in METRIC_BY_CODE else None,
                "period": period_label(self.metricCode, self.month) if self.metricCode in METRIC_BY_CODE and self.month else None,
                "month": self.month.isoformat() if self.month else None, "date": self.observedOn.isoformat() if self.observedOn else None,
                "value": self.value, "unit": self.unit, "sourceValue": self.sourceValue, "sourceUnit": self.sourceUnit,
                "conversionNote": self.conversionNote}


def _err(field_: str, code: str, message: str) -> dict:
    return {"field": field_, "code": code, "message": message}


def _cell(raw: dict, col: str | None) -> str:
    if not col:
        return ""
    v = raw.get(col)
    return "" if v is None else str(v).strip()


def _lookup(m: dict, key: str) -> tuple[bool, str | None]:
    """(found, value) in a map whose keys match without case or spacing."""
    table = {norm(k): v for k, v in (m or {}).items()}
    k = norm(key)
    return (k in table, table.get(k))


def map_row(raw: dict, spec: dict, lk: Lookups) -> Mapped:
    s = normalise(spec)
    cols = s["columns"]
    for f in s["filters"]:
        v = norm(_cell(raw, f["column"]))
        hit = v in {norm(x) for x in f.get("values") or []}
        if hit != (f.get("op", "in") == "in"):
            return Mapped("SKIPPED", note=f"Filtered out: {f['column']} is '{_cell(raw, f['column'])}'.")
    errors: list[dict] = []

    # site (and, for meters, the metric)
    site, meter_kind = None, None
    site_raw = _cell(raw, cols["site"])
    if cols["site"]:
        found, mapped_code = _lookup(s["site"]["map"], site_raw)
        if found and not mapped_code:
            return Mapped("SKIPPED", note=f"Site '{site_raw}' is not one the portal reports on.")
        if found:
            site = lk.by_code.get(norm(mapped_code))
        elif s["site"]["by"] == "name":
            site = lk.by_name.get(norm(site_raw))
        elif s["site"]["by"] == "meter":
            hit = lk.meters.get(norm(site_raw))
            if hit:
                site, meter_kind = lk.sites.get(hit[0]), hit[1]
        elif s["site"]["by"] == "code":
            site = lk.by_code.get(norm(site_raw))

    # metric
    metric = None
    if s["metric"]["by"] == "fixed":
        metric = s["metric"]["fixed"]
    elif s["metric"]["by"] == "meter":
        metric = METER_METRIC.get(meter_kind or "")
    else:
        label = " / ".join(_cell(raw, c) for c in cols["metric"])
        found, metric = _lookup(s["metric"]["map"], label)
        if found and not metric:
            return Mapped("SKIPPED", note=f"'{label}' is not something the portal tracks.")
        if not found:
            errors.append(_err("metric", "UNMAPPED_METRIC", f"'{label}' is not mapped to a portal metric."))
    meta = METRIC_BY_CODE.get(metric) if metric else None
    if metric and not meta:
        errors.append(_err("metric", "UNMAPPED_METRIC", f"Unknown metric {metric}."))
    corporate = bool(meta and meta.get("siteScope") == "CORPORATE")
    if corporate:
        site = lk.corporate
        if site is None:
            errors.append(_err("site", "NO_CORPORATE_SITE", "The company has no corporate office site to file company-wide values against."))
    elif not site:
        if s["site"]["by"] == "meter":
            errors.append(_err("site", "UNKNOWN_METER", f"Meter '{site_raw}' is not registered to a site. Add it under Bill reading → Site meters."))
        else:
            errors.append(_err("site", "UNKNOWN_SITE", f"Site '{site_raw}' does not match any site." if site_raw else "The row names no site."))

    # date
    d_raw = _cell(raw, cols["date"])
    d = parse_date(raw.get(cols["date"]) if cols["date"] else None, s["date"]["format"])
    month = None
    if d is None:
        errors.append(_err("date", "BAD_DATE", f"'{d_raw}' is not a date in the {s['date']['format']} format." if d_raw else "The row has no date."))
    elif d > lk.today:
        errors.append(_err("date", "FUTURE_DATE", f"{d:%d-%b-%Y} is in the future."))
    elif meta:
        month = entry_month(metric, d)
        if month in lk.closed:
            errors.append(_err("date", "PERIOD_CLOSED", f"{period_label(metric, month)} is locked; locked periods change only through a restatement."))

    # value
    v_raw = _cell(raw, cols["value"])
    num = parse_number(raw.get(cols["value"]) if cols["value"] else None)
    value = None
    if num is None:
        errors.append(_err("value", "NOT_NUMERIC", f"'{v_raw}' is not a number." if v_raw else "The row has no value."))
    else:
        value = num * float(s["scale"]) * (-1 if s["sign"] == "flip" else 1)
        if value < 0 and meta and not meta.get("allowNegative"):
            errors.append(_err("value", "NEGATIVE", f"{value:g} is negative; {meta['name']} cannot be."))

    # unit
    unit_raw = _cell(raw, cols["unit"]) if cols["unit"] else (s["unit"]["fixed"] or (meta["unit"] if meta else ""))
    unit = conv = None
    if meta:
        unit = resolve_unit(unit_raw, meta["unit"], s["unit"]["map"])
        if unit is None:
            errors.append(_err("unit", "BAD_UNIT", f"Unit '{unit_raw}' cannot be converted to {meta['unit']} "
                                                   f"(allowed: {', '.join(allowed_units(meta['unit']))})."))
        elif value is not None:
            try:
                conv = to_canonical(value, unit, meta["unit"])
            except UnitError as e:
                errors.append(_err("unit", "BAD_UNIT", str(e)))

    out = Mapped("REJECTED" if errors else "ACCEPTED", errors=errors, plantId=site["id"] if site else None, siteCode=site["code"] if site else None,
                 metricCode=metric if meta else None, month=month, observedOn=d, sourceValue=value, sourceUnit=unit or unit_raw or None)
    if conv is not None:
        out.value, out.unit, out.conversionNote = conv.value, conv.unit, conv.note
    return out


def how_for(spec: dict, metric_code: str) -> str:
    s = normalise(spec)
    return s["aggregateBy"].get(metric_code) or s["aggregate"]


def aggregate(how: str, rows: list[tuple[date | None, object, float]]) -> float:
    """``rows`` are (date, order, value); ``order`` breaks ties between rows of one date (any comparable value).
    ``last`` takes the latest date, then the latest row."""
    vals = [v for _, _, v in rows]
    if how == "avg":
        return fmean(vals)
    if how == "last":
        return max(rows, key=lambda r: (r[0] or date.min, r[1]))[2]
    return sum(vals)


def preview(columns: list[str], rows: list[dict], spec: dict, lk: Lookups, limit: int = 50) -> dict:
    """The first ``limit`` rows as the template reads them, with every error, and the totals they would make."""
    problems = check(spec, columns)
    if problems:
        return {"ok": False, "problems": problems, "rows": [], "summary": None, "groups": []}
    shown, counts, reasons = [], {"ACCEPTED": 0, "REJECTED": 0, "SKIPPED": 0}, {}
    groups: dict[tuple, list] = {}
    for i, raw in enumerate(rows[:limit], start=1):
        m = map_row(raw, spec, lk)
        counts[m.status] += 1
        for e in m.errors:
            reasons[e["code"]] = reasons.get(e["code"], 0) + 1
        if m.status == "ACCEPTED":
            groups.setdefault((m.siteCode, m.metricCode, m.month), []).append((m.observedOn, i, m.value))
        shown.append({"rowNo": i, "raw": raw, **m.out()})
    out_groups = [{"siteCode": sc, "metricCode": mc, "metricName": METRIC_BY_CODE[mc]["name"], "month": mo.isoformat(),
                   "period": period_label(mc, mo), "rows": len(g), "value": aggregate(how_for(spec, mc), g), "unit": METRIC_BY_CODE[mc]["unit"],
                   "aggregate": how_for(spec, mc)}
                  for (sc, mc, mo), g in sorted(groups.items(), key=lambda kv: (kv[0][2], kv[0][0] or "", kv[0][1]))]  # noqa: E501
    return {"ok": True, "problems": [], "rows": shown, "groups": out_groups,
            "summary": {"rows": len(shown), "of": len(rows), "accepted": counts["ACCEPTED"], "rejected": counts["REJECTED"],
                        "skipped": counts["SKIPPED"], "reasons": reasons}}
