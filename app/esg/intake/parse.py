"""Numbers, dates and reference numbers as Indian bills print them."""

from __future__ import annotations

import re
from datetime import date

# 1,23,456.78 (Indian grouping), 123,456.78, 123456.78; a stray space or O inside a scanned number is handled by ``clean_digits``.
NUM = r"[-+]?(?:\d{1,3}(?:,\d{2,3})+|\d+)(?:\.\d+)?"
MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}
DATE = r"\d{1,2}[-/. ](?:\d{1,2}|[A-Za-z]{3,9})[-/. ](?:\d{4}|\d{2})"
REF = r"[A-Z0-9][A-Z0-9/\-]{3,}"


def clean_digits(s: str) -> tuple[str, bool]:
    """Undo the usual scanning slips inside a number: O for 0, l or I for 1, a space between digits.
    Says whether anything had to be undone, so the reading can be marked uncertain."""
    out = re.sub(r"(?<=\d)[Oo](?=[\d,.]|$)|(?<=[\d,.])[Oo]|^[Oo](?=\d)", "0", s)
    out = re.sub(r"(?<=\d)[lI](?=[\d,.]|$)|(?<=[\d,.])[lI]|^[lI](?=[\d,])", "1", out)
    out = re.sub(r"(?<=\d) (?=\d)", "", out)
    return out, out != s


def to_number(s: str | None) -> float | None:
    if s is None:
        return None
    t = re.sub(r"(?i)rs\.?|inr|₹|/-", "", str(s)).replace(",", "").strip()
    try:
        return float(t)
    except ValueError:
        return None


def to_date(s: str | None) -> date | None:
    if not s:
        return None
    m = re.fullmatch(r"\s*(\d{1,2})[-/. ](\d{1,2}|[A-Za-z]{3,9})[-/. ](\d{4}|\d{2})\s*", str(s))
    if not m:
        try:
            return date.fromisoformat(str(s).strip())
        except ValueError:
            return None
    d, mo, y = m.groups()
    month = int(mo) if mo.isdigit() else MONTHS.get(mo[:3].lower())
    year = int(y) + (2000 if len(y) == 2 else 0)
    try:
        return date(year, month, int(d)) if month else None
    except ValueError:
        return None


def norm_ref(s: object) -> str:
    """Reference numbers compare without case, spaces or dashes."""
    return re.sub(r"[\s\-/]", "", str(s or "")).upper()


def same(kind: str, a: object, b: object) -> bool:
    """Whether a read value matches the expected one: numbers within half a percent, dates exactly, text without spacing."""
    if a is None or b is None:
        return a is None and b is None
    if kind == "number":
        x, y = to_number(a), to_number(b)
        if x is None or y is None:
            return False
        return abs(x - y) <= max(abs(y) * 0.005, 0.005)
    if kind == "date":
        return to_date(str(a)) == to_date(str(b))
    return norm_ref(a) == norm_ref(b)


def as_text(kind: str, v: object) -> str | None:
    """A field value as stored for comparison: numbers without grouping, dates as ISO."""
    if v is None or v == "":
        return None
    if kind == "number":
        n = to_number(v)
        return None if n is None else (f"{n:.6f}".rstrip("0").rstrip("."))
    if kind == "date":
        d = to_date(str(v))
        return d.isoformat() if d else str(v)
    return str(v).strip()
