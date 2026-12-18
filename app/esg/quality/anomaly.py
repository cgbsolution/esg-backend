"""Anomaly rules for one submitted entry. Pure and deterministic: every input is
passed in (no database, no clock), so the same entry and history always give the
same findings. ``service.py`` gathers the inputs and stores the results.

Each finding carries a plain-English explanation a reviewer can act on, and a
unit-error suggestion when multiplying or dividing by 1,000 would put the value
back inside its usual range.
"""

from __future__ import annotations

import calendar
import hashlib
import json
import statistics
from dataclasses import dataclass, field
from datetime import date

from ..formatting import month as month_label
from ..formatting import num
from ..intake.doctypes import field_label

ENGINE_VERSION = "2"  # 2: a field a person ticked as checked counts as checked; metricValue from bill reading
BLOCK, WARN = "BLOCK", "WARN"


@dataclass(frozen=True)
class RuleSpec:
    code: str
    title: str
    severity: str
    threshold: float | None
    unit: str = ""  # what the threshold is measured in, for the settings screen
    help: str = ""


RULES: dict[str, RuleSpec] = {r.code: r for r in [
    RuleSpec("ZERO_WHERE_HISTORY", "Zero where there is history", BLOCK, None, help="The value is 0 but the last 6 months' median is above 0."),
    RuleSpec("NEGATIVE", "Negative value", BLOCK, None, help="Below zero for a measure that cannot be negative."),
    RuleSpec("PHYSICAL_BOUND", "Physically impossible", BLOCK, None, help="More run-hours than hours in the month, a percentage over 100, or a fraction of a person."),
    RuleSpec("MOM_SPIKE", "Change vs last month", WARN, 40.0, "%", "Change from last month larger than this."),
    RuleSpec("YOY_SAME_MONTH", "Change vs same month last year", WARN, 35.0, "%", "Change from the same month last year larger than this."),
    RuleSpec("ZSCORE_HISTORY", "Unusual for this site", WARN, 3.5, "robust z", "Distance from the site's 12-month median, in robust standard deviations (median and MAD). Only raised when the value is also at least 20% from the median."),
    RuleSpec("PEER_SITE_OUTLIER", "Unusual among similar sites", WARN, 3.0, "robust z", "Per 1,000 pieces produced (or absolute when production is missing), compared with sites of the same type. Only raised when the value is also at least 20% from their median."),
    RuleSpec("ORDER_OF_MAGNITUDE", "Order of magnitude off", BLOCK, 10.0, "× median", "The value is this many times above or below the site's 12-month median."),
    RuleSpec("UNIT_MISMATCH", "Unit does not fit the measure", BLOCK, None, help="The unit entered is not a unit of the measure's kind (energy, volume, mass…)."),
    RuleSpec("DUPLICATE_EVIDENCE", "Evidence used twice", BLOCK, None, help="The same file or bill number is attached to another entry."),
    RuleSpec("EVIDENCE_MISSING", "Evidence missing", WARN, None, help="The measure needs a bill or invoice and none is attached."),
    RuleSpec("OCR_LOW_CONFIDENCE", "Bill reading uncertain", WARN, 0.85, "confidence", "A key field read from the bill has confidence below this and nobody checked it."),
    RuleSpec("EVIDENCE_VALUE_MISMATCH", "Differs from the bill", BLOCK, 1.0, "%", "The value entered differs from the value read from the bill by more than this."),
]}

# Which bill field holds the figure an entry should match.
OCR_VALUE_FIELD = {"ELEC_GRID_KWH": "unitsKwh", "ELEC_PPA_KWH": "unitsKwh", "ELEC_SOLAR_KWH": "unitsKwh",
                   "DG_DIESEL_L": "quantityL", "WATER_MUNICIPAL_KL": "quantityKl", "WATER_TANKER_KL": "quantityKl"}
# Bill reading (WS2A) writes ``metricValue``: what the bills say for this measure and month, after splitting the period.
OCR_KEY_FIELDS = {"unitsKwh", "billingPeriod", "consumerNo", "quantityL", "quantityKl", "amountInr", "billNo", "metricValue",
                  "periodStart", "periodEnd", "invoiceNo", "invoiceDate", "quantityKg", "volumeScm", "volumeKl", "runHours", "quantityT"}

# Units a thousand times larger and smaller, for the unit-error suggestion.
BIGGER = {"kWh": "MWh", "L": "kL", "kg": "t", "kL": "ML", "t": "kt", "scm": "thousand scm", "h": None, "pcs": None}
SMALLER = {"kWh": "Wh", "L": "mL", "kg": "g", "kL": "L", "t": "kg", "MWh": "kWh"}


PER_THOUSAND = "per 1,000 pieces"


@dataclass
class Evidence:
    sha256: str
    bill_no: str | None = None


@dataclass
class Entry:
    """One submitted value and everything the rules need to judge it."""

    metric_code: str
    metric_name: str
    month: date
    value: float  # in the measure's canonical unit
    canonical_unit: str
    entered_unit: str
    unit_family_ok: bool = True
    allow_negative: bool = False
    evidence_required: bool = False
    is_count: bool = False
    # a count of events (injuries, incidents): a month with none is the usual case, not a missed reading
    event_count: bool = False
    site_type: str | None = None
    # month (first day) -> value, earlier months only, same site and measure
    history: dict[date, float] = field(default_factory=dict)
    # other sites of the same type, same month: per piece produced when both sides have production
    peers: list[float] = field(default_factory=list)
    own_per_unit: float | None = None
    peer_basis: str = "absolute"  # PER_THOUSAND when production is known: own_per_unit and peers are per 1,000 pieces
    evidence: list[Evidence] = field(default_factory=list)
    # sha or bill number -> the other entry that already uses it (described for the reviewer)
    evidence_elsewhere: dict[str, str] = field(default_factory=dict)
    ocr: bool = False
    ocr_fields: dict[str, dict] = field(default_factory=dict)  # name -> {value, confidence, corrected}


@dataclass
class Finding:
    rule: str
    severity: str
    observed: float | None
    expected_low: float | None
    expected_high: float | None
    explanation: str
    suggestion: dict | None = None

    def as_dict(self) -> dict:
        return {"rule": self.rule, "severity": self.severity, "observed": self.observed, "expectedLow": self.expected_low,
                "expectedHigh": self.expected_high, "explanation": self.explanation, "suggestion": self.suggestion}


@dataclass(frozen=True)
class Thresholds:
    """Effective settings for one entry: rule -> (enabled, severity, threshold)."""

    values: dict[str, tuple[bool, str, float | None]]

    def get(self, code: str) -> tuple[bool, str, float | None]:
        return self.values.get(code) or (True, RULES[code].severity, RULES[code].threshold)

    def version(self) -> str:
        blob = json.dumps(sorted((k, list(v)) for k, v in self.values.items()), separators=(",", ":"))
        return f"anomaly-{ENGINE_VERSION}:{hashlib.sha1(blob.encode()).hexdigest()[:8]}"


DEFAULTS = Thresholds({c: (True, r.severity, r.threshold) for c, r in RULES.items()})


def _shift(d: date, months: int) -> date:
    y, m = divmod(d.year * 12 + d.month - 1 + months, 12)
    return date(y, m + 1, 1)


# A robust z-score on a tight cluster calls a 5% difference "unusual". Below this
# relative distance from the median a value is not worth a reviewer's time.
MIN_RELATIVE = 0.2


def _material(x: float, med: float) -> bool:
    return med == 0 or abs(x - med) / abs(med) >= MIN_RELATIVE


def _trailing(e: Entry, n: int) -> list[float]:
    return [e.history[_shift(e.month, -k)] for k in range(1, n + 1) if _shift(e.month, -k) in e.history]


def robust_z(x: float, sample: list[float]) -> float | None:
    """0.6745 × (x − median) / MAD. None when the sample has no spread."""
    if len(sample) < 3:
        return None
    med = statistics.median(sample)
    mad = statistics.median(abs(v - med) for v in sample)
    if mad == 0:
        return None
    return 0.6745 * (x - med) / mad


def _v(x: float, unit: str) -> str:
    return f"{num(x, 2)} {unit}".strip()


def unit_suggestion(e: Entry, low: float, high: float) -> dict | None:
    """×1000 or ÷1000 lands inside the usual range: say which unit was probably meant."""
    if e.value == 0:
        return None
    for factor, table, word in ((1000, BIGGER, "entered as"), (0.001, SMALLER, "entered as")):
        cand = e.value * factor
        if low <= cand <= high:
            other = table.get(e.canonical_unit)
            if factor == 1000:
                note = f"{other} {word} {e.canonical_unit}?" if other else "entered in thousands?"
            else:
                note = f"{other} {word} {e.canonical_unit}?" if other else "1,000 times too large?"
            return {"factor": factor, "value": cand, "unit": e.canonical_unit,
                    "text": f"Possible unit error ({note}) × {num(factor, 3)} gives {_v(cand, e.canonical_unit)}, inside the usual range."}
    return None


def evaluate(e: Entry, th: Thresholds = DEFAULTS) -> list[Finding]:
    out: list[Finding] = []
    u = e.canonical_unit
    hist12 = _trailing(e, 12)
    med12 = statistics.median(hist12) if hist12 else None
    usual = (0.5 * min(hist12), 1.5 * max(hist12)) if len(hist12) >= 3 else None

    def on(code: str) -> tuple[bool, str, float | None]:
        return th.get(code)

    def add(code: str, observed, low, high, text, suggestion=None):
        enabled, sev, _ = on(code)
        if enabled:
            out.append(Finding(code, sev, observed, low, high, text, suggestion))

    # ── impossible values ──
    if not e.unit_family_ok:
        add("UNIT_MISMATCH", e.value, None, None, f"{e.entered_unit} is not a unit of {e.metric_name.lower()} (expected {u}).")
    if e.value < 0 and not e.allow_negative:
        add("NEGATIVE", e.value, 0, None, f"{_v(e.value, u)} is below zero; {e.metric_name.lower()} cannot be negative.")
    hours = calendar.monthrange(e.month.year, e.month.month)[1] * 24
    if "RUN_HOURS" in e.metric_code and e.value > hours:
        add("PHYSICAL_BOUND", e.value, 0, hours, f"{_v(e.value, u)} is more than the {num(hours, 0)} hours in {month_label(e.month)}.")
    elif u == "%" and e.value > 100:
        add("PHYSICAL_BOUND", e.value, 0, 100, f"{num(e.value, 1)}% is more than 100%.")
    elif e.is_count and e.value != int(e.value):
        add("PHYSICAL_BOUND", e.value, None, None, f"{num(e.value, 2)} is a fraction; {e.metric_name.lower()} is counted in whole numbers.")

    # ── against this site's own history ──
    trail6 = _trailing(e, 6)
    if e.value == 0 and trail6 and statistics.median(trail6) > 0 and not e.event_count:
        m6 = statistics.median(trail6)
        add("ZERO_WHERE_HISTORY", 0, None, None,
            f"0 {u} reported, but this site's median over the last 6 months is {_v(m6, u)}. Check the reading was taken and the meter was not replaced.")

    value_findings: list[Finding] = []
    enabled, _, t = on("ORDER_OF_MAGNITUDE")
    if enabled and med12 and med12 > 0 and e.value > 0 and len(hist12) >= 3:
        ratio = e.value / med12
        t = t or 10.0
        if ratio >= t or ratio <= 1 / t:
            pct = abs(1 - ratio) * 100
            direction = "below" if ratio < 1 else "above"
            text = (f"{_v(e.value, u)} is {num(pct, 1)}% {direction} this site's 12-month median ({_v(med12, u)})." if ratio < 1
                    else f"{_v(e.value, u)} is {num(ratio, 1)} times this site's 12-month median ({_v(med12, u)}).")
            add("ORDER_OF_MAGNITUDE", e.value, med12 / t, med12 * t, text)
            value_findings.append(out[-1])

    enabled, _, t = on("MOM_SPIKE")
    last = e.history.get(_shift(e.month, -1))
    if enabled and last and last > 0 and not e.is_count:
        pct = (e.value - last) * 100 / last
        if abs(pct) > (t or 40.0):
            add("MOM_SPIKE", e.value, None, None, f"{'Up' if pct > 0 else 'Down'} {num(abs(pct), 1)}% on last month ({_v(last, u)}).")
            value_findings.append(out[-1])

    enabled, _, t = on("YOY_SAME_MONTH")
    ly = e.history.get(_shift(e.month, -12))
    if enabled and ly and ly > 0 and not e.is_count:
        pct = (e.value - ly) * 100 / ly
        if abs(pct) > (t or 35.0):
            add("YOY_SAME_MONTH", e.value, None, None,
                f"{'Up' if pct > 0 else 'Down'} {num(abs(pct), 1)}% on {month_label(_shift(e.month, -12))} ({_v(ly, u)}).")
            value_findings.append(out[-1])

    enabled, _, t = on("ZSCORE_HISTORY")
    if enabled and len(hist12) >= 6 and not e.is_count:
        z = robust_z(e.value, hist12)
        if z is not None and abs(z) > (t or 3.5) and _material(e.value, med12):
            add("ZSCORE_HISTORY", e.value, min(hist12), max(hist12),
                f"{_v(e.value, u)} is {num(abs(z), 1)} robust deviations {'above' if z > 0 else 'below'} this site's 12-month median ({_v(med12, u)}).")
            value_findings.append(out[-1])

    # ── against similar sites ──
    enabled, _, t = on("PEER_SITE_OUTLIER")
    own = e.own_per_unit if e.own_per_unit is not None else e.value
    if enabled and len(e.peers) >= 4 and not e.is_count:
        z = robust_z(own, e.peers)
        pm = statistics.median(e.peers)
        if z is not None and abs(z) > (t or 3.0) and _material(own, pm):
            basis = f"{u} per 1,000 pieces" if e.peer_basis == PER_THOUSAND else u
            add("PEER_SITE_OUTLIER", own, min(e.peers), max(e.peers),
                f"{num(own, 2)} {basis} is {num(abs(z), 1)} robust deviations "
                f"{'above' if z > 0 else 'below'} the median of {len(e.peers)} similar {(e.site_type or 'other').lower()} sites ({num(pm, 2)} {basis}).")

    # A unit error explains most value findings: offer the fix on the first one.
    if value_findings and usual:
        s = unit_suggestion(e, *usual)
        if s:
            f0 = value_findings[0]
            f0.suggestion = s
            f0.explanation = f"{f0.explanation} {s['text']}"

    # ── evidence ──
    if e.evidence_required and not e.evidence:
        add("EVIDENCE_MISSING", None, None, None, f"{e.metric_name} needs a bill or invoice and none is attached.")
    for key, where in sorted(e.evidence_elsewhere.items()):
        add("DUPLICATE_EVIDENCE", None, None, None, f"The same {'bill number' if not _is_sha(key) else 'file'} is already attached to {where}.")
        break  # one finding per entry is enough to stop it
    if e.ocr:
        enabled, _, t = on("OCR_LOW_CONFIDENCE")
        weak = sorted(k for k, f in e.ocr_fields.items()
                      if k in OCR_KEY_FIELDS and not (f.get("corrected") or f.get("checked")) and f.get("confidence") is not None and f["confidence"] < (t or 0.85))
        if enabled and weak:
            add("OCR_LOW_CONFIDENCE", min(e.ocr_fields[k]["confidence"] for k in weak), t, 1.0,
                f"Read from the bill with low confidence and not checked by a person: {', '.join(field_label(k) for k in weak)}.")
        enabled, _, t = on("EVIDENCE_VALUE_MISMATCH")
        fld = e.ocr_fields.get("metricValue") or e.ocr_fields.get(OCR_VALUE_FIELD.get(e.metric_code, ""))
        read = fld.get("value") if fld else None
        if enabled and isinstance(read, (int, float)) and read > 0:
            pct = abs(e.value - read) * 100 / read
            if pct > (t or 1.0):
                add("EVIDENCE_VALUE_MISMATCH", e.value, read, read,
                    f"{_v(e.value, u)} entered, but the bill says {_v(read, u)} ({num(pct, 1)}% apart).")
    return out


def _is_sha(key: str) -> bool:
    return len(key) == 64 and all(c in "0123456789abcdef" for c in key)


def worst(findings: list[Finding] | list[dict]) -> str | None:
    sev = {f.severity if isinstance(f, Finding) else f["severity"] for f in findings}
    return BLOCK if BLOCK in sev else WARN if WARN in sev else None
