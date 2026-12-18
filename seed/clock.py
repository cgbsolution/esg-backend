"""The seed's "today": every date in the sample data is placed relative to it.

The sample company always looks current: its last locked month, the month in review, the month being
entered, due dates, approvals, campaigns and corrective actions all sit where they would on this date.

    ESG_SEED_AS_OF=2026-12-18 python -m seed.esg_demo.generate ...   # a fixed date (recordings)
    ESG_SEED_AS_OF=2026-06-18 python -m seed.esg_demo.generate ...   # the integration tests' date
    python -m seed.esg_demo.generate ...                             # today

The integration tests name months (April 2026 in review, June 2026 receipts): seed their database
as of 2026-06-18, where ``shift`` changes nothing.

Indian financial years: FY 2026-27 runs from 1 April 2026 to 31 March 2027.
"""

from __future__ import annotations

import os
from datetime import date, datetime, time, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))
UTC = timezone.utc

# Years of history before the financial year that contains the as-of date.
HISTORY_YEARS = 3


def as_of() -> date:
    raw = os.environ.get("ESG_SEED_AS_OF", "").strip()
    return date.fromisoformat(raw) if raw else date.today()


def fy_start(d: date) -> date:
    return date(d.year if d.month >= 4 else d.year - 1, 4, 1)


def fy_label(d: date) -> str:
    """'FY 2026-27' for any date in that financial year."""
    y = fy_start(d).year
    return f"FY {y}-{str(y + 1)[-2:]}"


def fy_of_start_year(y: int) -> str:
    return f"FY {y}-{str(y + 1)[-2:]}"


def current_fy() -> str:
    return fy_label(as_of())


def last_complete_fy() -> str:
    """The reporting year: the last financial year that has ended."""
    return fy_of_start_year(fy_start(as_of()).year - 1)


def seed_start() -> date:
    """First month of sample data: April, HISTORY_YEARS before the current financial year."""
    return date(fy_start(as_of()).year - HISTORY_YEARS, 4, 1)


def month_add(d: date, k: int) -> date:
    y, m = divmod(d.year * 12 + d.month - 1 + k, 12)
    return date(y, m + 1, 1)


def months_through_as_of() -> int:
    """Months from seed_start() up to and including the as-of month."""
    s, a = seed_start(), as_of()
    return (a.year - s.year) * 12 + a.month - s.month + 1


def at(d: date, hour: int = 11, minute: int = 0) -> datetime:
    """A working-hours moment on that day in India, as an aware UTC datetime."""
    return datetime.combine(d, time(hour, minute), tzinfo=IST).astimezone(UTC)


def now() -> datetime:
    """The moment a seed step acts: on the as-of day, never later than the real time. For steps whose
    time is also written into text (seed/gap/timeline.py moves stored times, not sentences)."""
    return min(at(as_of(), 10, 0), datetime.now(UTC))


def days_ago(n: int, hour: int = 11, minute: int = 0) -> datetime:
    return at(as_of() - timedelta(days=n), hour, minute)


# The working months the follow-on seeds (seed/gap) were first written around: April 2026 in review,
# May being entered. shift() moves one of their dates by as many months as the working window has moved.
AUTHORED_REVIEW = date(2026, 4, 1)


def review_month() -> date:
    """The month in review: two before the as-of month (data for a month is entered and checked after it ends)."""
    return month_add(date(as_of().year, as_of().month, 1), -2)


def shift(d: date) -> date:
    """A date of the authored working window, moved to the same place in the current one."""
    r = review_month()
    k = (r.year - AUTHORED_REVIEW.year) * 12 + r.month - AUTHORED_REVIEW.month
    first = month_add(date(d.year, d.month, 1), k)
    last = (month_add(first, 1) - timedelta(days=1)).day
    return date(first.year, first.month, min(d.day, last))


def shift_dt(t: datetime) -> datetime:
    return datetime.combine(shift(t.date()), t.timetz())
