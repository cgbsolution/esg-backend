"""LMDI-I additive decomposition: how much of a change each driver explains.

A figure is written as a product of drivers, ``C = x1 × x2 × … × xk`` (for a group of sites, a
sum of such products). Each driver's effect is ``L(C1, C0) × ln(x1 / x0)``, with ``L`` the
logarithmic mean. The effects add up to the change exactly; the only gap is the rounding of the
shown digits, which goes to the largest effect so that the shown effects add up too.

Pure and deterministic: ``Decimal`` with a fixed precision, no clock, no database.
"""

from __future__ import annotations

from decimal import ROUND_HALF_EVEN, Decimal, localcontext

D = Decimal
ZERO = D(0)
TINY = D("1e-20")  # stands in for a zero driver (Ang and Liu, 2007), so the logarithm exists
PREC = 40


def _ln(x: Decimal) -> Decimal:
    return (x if x > 0 else TINY).ln()


def log_mean(a: Decimal, b: Decimal) -> Decimal:
    a, b = (a if a > 0 else TINY), (b if b > 0 else TINY)
    if a == b:
        return a
    return (a - b) / (a.ln() - b.ln())


def _product(xs: dict[str, Decimal]) -> Decimal:
    out = D(1)
    for v in xs.values():
        out *= v
    return out


def decompose(items: list[tuple[dict[str, Decimal], dict[str, Decimal]]], dp: int = 3) -> dict:
    """``items``: for each part of the whole, its drivers before and after (same keys, same order).
    Returns the totals, the change, and each driver's effect, all rounded to ``dp`` places."""
    if not items:
        raise ValueError("Nothing to decompose.")
    keys = list(items[0][0])
    with localcontext() as ctx:
        ctx.prec = PREC
        effects = {k: ZERO for k in keys}
        c0 = c1 = ZERO
        for before, after in items:
            if list(before) != keys or list(after) != keys:
                raise ValueError("Every part needs the same drivers.")
            b = {k: D(str(v)) for k, v in before.items()}
            a = {k: D(str(v)) for k, v in after.items()}
            p0, p1 = _product(b), _product(a)
            c0 += p0
            c1 += p1
            if p0 == 0 and p1 == 0:
                continue
            w = log_mean(p1, p0)
            for k in keys:
                effects[k] += w * (_ln(a[k]) - _ln(b[k]))
        q = D(1).scaleb(-dp)
        change = (c1 - c0).quantize(q, rounding=ROUND_HALF_EVEN)
        shown = {k: v.quantize(q, rounding=ROUND_HALF_EVEN) for k, v in effects.items()}
        gap = change - sum(shown.values(), ZERO)
        if gap and shown:
            big = max(keys, key=lambda k: (abs(shown[k]), k))
            shown[big] += gap
    return {"before": float(c0.quantize(q)), "after": float(c1.quantize(q)), "change": float(change),
            "effects": {k: float(v) for k, v in shown.items()}}
