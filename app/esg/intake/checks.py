"""Deterministic checks on what was read, and the split of a billing period into months.

Nothing here calls a model. The same fields give the same checks and the same split.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, timedelta

from ..formatting import num

MAX_PERIOD_DAYS = 62
TARIFF_TOLERANCE = 0.15

OK, INFO, WARN, BLOCK = "ok", "info", "warn", "block"


def check(code: str, level: str, message: str, **detail) -> dict:
    return {"code": code, "level": level, "message": message, **({"detail": detail} if detail else {})}


@dataclass(frozen=True)
class Portion:
    month: date  # first day of the month
    start: date
    end: date
    days: int
    month_days: int
    value: float


def month_start(d: date) -> date:
    return d.replace(day=1)


def days_in(m: date) -> int:
    return calendar.monthrange(m.year, m.month)[1]


def split_by_month(start: date, end: date, value: float, places: int = 3) -> list[Portion]:
    """Share ``value`` over the months of [start, end] (both days included) by number of days.
    The last portion takes the rounding, so the portions add up to the value exactly."""
    if end < start:
        raise ValueError("The period ends before it starts")
    total = (end - start).days + 1
    out: list[Portion] = []
    cur, used = start, 0.0
    while cur <= end:
        m = month_start(cur)
        last = m.replace(day=days_in(m))
        stop = min(end, last)
        days = (stop - cur).days + 1
        share = round(value * days / total, places)
        out.append(Portion(m, cur, stop, days, days_in(m), share))
        used += share
        cur = stop + timedelta(days=1)
    if out:
        p = out[-1]
        out[-1] = Portion(p.month, p.start, p.end, p.days, p.month_days, round(value - (used - p.value), places))
    return out


def period_checks(start: date | None, end: date | None) -> list[dict]:
    if start is None or end is None:
        return [check("PERIOD_READ", BLOCK, "The billing period could not be read. Enter the first and last day of the period.")]
    if end < start:
        return [check("PERIOD_VALID", BLOCK, "The period ends before it starts. Check both dates.")]
    days = (end - start).days + 1
    out = [check("PERIOD_VALID", OK, f"Period of {days} days.", days=days)]
    if days > MAX_PERIOD_DAYS:
        out.append(check("PERIOD_LENGTH", BLOCK, f"The period is {days} days long; a bill covers at most {MAX_PERIOD_DAYS}. Check the dates.", days=days))
    return out


def tariff_check(units: float | None, tariff: float | None, charges: float | None) -> dict | None:
    """Units times the tariff should come close to the energy charges. Skipped when the bill prints no tariff."""
    if not units or not tariff or not charges:
        return None
    expected = units * tariff
    gap = abs(expected - charges) / charges
    if gap <= TARIFF_TOLERANCE:
        said = "matches the energy charges" if gap < 0.0005 else f"is within {num(gap * 100, 1)}% of the energy charges"
        return check("TARIFF_RECONCILES", OK, f"Units × tariff {said} (₹{num(charges, 2, trim=False)}).", gapPct=round(gap * 100, 1))
    return check("TARIFF_RECONCILES", WARN,
                 f"Units × tariff gives ₹{num(expected, 0)}, but the energy charges are ₹{num(charges, 0)} ({num(gap * 100, 1)}% apart). "
                 "Check the units consumed.", gapPct=round(gap * 100, 1))


def coverage(ranges: list[tuple[date, date]], month: date) -> tuple[int, int]:
    """Days of the month covered by these ranges, and days covered twice."""
    seen: dict[date, int] = {}
    for a, b in ranges:
        d = max(a, month)
        last = min(b, month.replace(day=days_in(month)))
        while d <= last:
            seen[d] = seen.get(d, 0) + 1
            d += timedelta(days=1)
    return len(seen), sum(1 for c in seen.values() if c > 1)
