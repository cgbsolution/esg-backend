"""The one place numbers and dates become text. Lakh and crore grouping, INR,
DD-MMM-YYYY, Asia/Kolkata. Full precision stays in storage, lineage and exports;
rounding here is display only. The web app mirrors this in lib/esg/format.ts.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

# Decimals shown per kind of figure. A tenant can override any of them in
# EsgTenantSetting.displayJson.
DISPLAY_DEFAULTS = {"tile": 2, "intensity": 2, "ltifr": 2, "percent": 1, "count": 0, "currency": 0}
_WHOLE_UNITS = {"count", "pcs", "nos", "INR"}


def display_rules(override: dict | None = None) -> dict[str, int]:
    return DISPLAY_DEFAULTS | {k: int(v) for k, v in (override or {}).items() if k in DISPLAY_DEFAULTS}


def group_in(digits: str) -> str:
    """'12345678' -> '1,23,45,678'."""
    if len(digits) <= 3:
        return digits
    head, tail = digits[:-3], digits[-3:]
    parts = []
    while len(head) > 2:
        parts.insert(0, head[-2:])
        head = head[:-2]
    return ",".join(([head] if head else []) + parts + [tail])


def num(v: float | int | None, dp: int = 2, *, trim: bool = True) -> str:
    """Grouped number with at most ``dp`` decimals; trailing zeros dropped unless ``trim`` is off."""
    if v is None:
        return "–"
    q = Decimal(str(v)).quantize(Decimal(1).scaleb(-dp), rounding=ROUND_HALF_UP)
    sign, text = ("-" if q < 0 else ""), f"{abs(q):f}"
    whole, _, frac = text.partition(".")
    frac = frac.rstrip("0") if trim else frac
    return f"{sign}{group_in(whole)}{'.' + frac if frac else ''}"


def kind_of(code: str | None, unit: str | None) -> str:
    if code == "LTIFR":
        return "ltifr"
    if unit == "%":
        return "percent"
    if unit in _WHOLE_UNITS:
        return "currency" if unit == "INR" else "count"
    return "intensity" if unit and "/" in unit else "tile"


def value(v: float | None, unit: str | None = None, *, code: str | None = None, rules: dict | None = None) -> str:
    """A figure as shown on a tile, in a narrative or in a report table."""
    if v is None:
        return "not available"
    kind = kind_of(code, unit)
    dp = display_rules(rules)[kind]
    if kind == "tile" and abs(v) >= 1000:
        dp = 0
    s = num(v, dp, trim=kind not in ("ltifr", "percent"))
    if unit == "INR":
        return f"₹{s}" if v >= 0 else f"-₹{s[1:]}"
    if unit == "%":
        return f"{s}%"
    return f"{s} {unit}" if unit and unit not in ("count", "nos") else s


def inr_compact(v: float | None) -> str:
    if v is None:
        return "not available"
    for size, word in ((1e7, "crore"), (1e5, "lakh")):
        if abs(v) >= size:
            return f"₹{num(v / size, 2)} {word}"
    return f"₹{num(v, 0)}"


def noun(n: int, one: str, many: str | None = None) -> str:
    """The word for n of a thing: "site-month" for 1, "site-months" otherwise."""
    return one if n == 1 else (many or one + "s")


def count(n: int, one: str, many: str | None = None) -> str:
    """"1 site-month", "3 site-months": a count with its word, never "site-month(s)"."""
    return f"{n} {noun(n, one, many)}"


def pct_change(v: float | None, dp: int = 1) -> str:
    return "–" if v is None else f"{'+' if v > 0 else ''}{num(v, dp, trim=False)}%"


def day(d: date | datetime | None) -> str:
    if d is None:
        return "–"
    if isinstance(d, datetime):
        d = d.astimezone(IST) if d.tzinfo else d
    return d.strftime("%d-%b-%Y")


def stamp(d: datetime | None) -> str:
    return "–" if d is None else d.astimezone(IST).strftime("%d-%b-%Y %H:%M IST")


def month(d: date | None) -> str:
    return "–" if d is None else d.strftime("%b %Y")


def month_short(d: date | None) -> str:
    """Axis label: 'Apr 26'."""
    return "–" if d is None else d.strftime("%b %y")
