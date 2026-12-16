"""Why a figure moved from one year to the next, split into effects that add up to the change.

Two ways of looking at it:

* **Turnover** (company level): ``KPI = turnover × (KPI ÷ turnover)``. The activity effect is what
  the change in turnover alone would have done; the intensity effect is the rest. This is the BRSR
  intensity per rupee of turnover.
* **Production** (by site): ``KPI = Σ production × (site's share of production) × (site's KPI per
  piece)``. Activity is the company's production, mix is production moving between sites with
  different intensities, intensity is each site getting more or less efficient. Sites that did not
  produce in both years, and any part of the company figure no site carries, are shown as one
  "other" effect, so the effects still add up to the company's change.

Both use LMDI-I (``analytics.lmdi``). Pure and deterministic: ``Decimal`` throughout, no database.
"""

from __future__ import annotations

from decimal import ROUND_HALF_EVEN, Decimal, localcontext

from ..analytics.lmdi import decompose

D = Decimal
ZERO = D(0)
EFFECTS = ("activity", "mix", "intensity", "other")


class DecompositionError(ValueError):
    pass


def _d(v) -> Decimal:
    return v if isinstance(v, Decimal) else D(str(v))


def _q(v: Decimal, dp: int) -> Decimal:
    return v.quantize(D(1).scaleb(-dp), rounding=ROUND_HALF_EVEN)


def _pct(before: Decimal, after: Decimal) -> float | None:
    if before == 0:
        return None
    return float(_q((after - before) * 100 / abs(before), 1)) + 0.0


def _settle(change: Decimal, effects: dict[str, Decimal | None], dp: int) -> dict[str, float | None]:
    """Round the effects and give the rounding gap to the largest, so the shown effects add up."""
    shown = {k: (_q(v, dp) if v is not None else None) for k, v in effects.items()}
    gap = _q(change, dp) - sum((v for v in shown.values() if v is not None), ZERO)
    if gap:
        big = max((k for k, v in shown.items() if v is not None), key=lambda k: (abs(shown[k]), k))
        shown[big] += gap
    return {k: (float(v) + 0.0 if v is not None else None) for k, v in shown.items()}


def by_turnover(kpi0, kpi1, act0, act1, dp: int = 3) -> dict:
    """Company level: the KPI over a single activity figure (turnover, or production)."""
    k0, k1, a0, a1 = _d(kpi0), _d(kpi1), _d(act0), _d(act1)
    if a0 <= 0 or a1 <= 0:
        raise DecompositionError("The activity figure is missing or zero in one of the years.")
    with localcontext() as c:
        c.prec = 40
        i0, i1 = k0 / a0, k1 / a1
    out = decompose([({"activity": a0, "intensity": i0}, {"activity": a1, "intensity": i1})], dp=12)
    effects = {"activity": D(str(out["effects"]["activity"])), "mix": None, "intensity": D(str(out["effects"]["intensity"])), "other": None}
    return _result(k0, k1, a0, a1, i0, i1, effects, dp)


def by_site(sites: dict[str, tuple], company0, company1, dp: int = 3) -> dict:
    """``sites``: site id -> (kpi before, kpi after, production before, production after).
    ``company0``/``company1``: the company figure, which may hold more than the sites carry."""
    k0, k1 = _d(company0), _d(company1)
    with localcontext() as c:
        c.prec = 40
        both = {s: tuple(_d(x) for x in v) for s, v in sites.items() if _d(v[2]) > 0 and _d(v[3]) > 0}
        if not both:
            raise DecompositionError("No site produced in both years.")
        q0 = sum((v[2] for v in both.values()), ZERO)
        q1 = sum((v[3] for v in both.values()), ZERO)
        items = []
        for s in sorted(both):
            e0, e1, p0, p1 = both[s]
            items.append(({"activity": q0, "mix": p0 / q0, "intensity": e0 / p0}, {"activity": q1, "mix": p1 / q1, "intensity": e1 / p1}))
        out = decompose(items, dp=12)
        covered0 = sum((v[0] for v in both.values()), ZERO)
        covered1 = sum((v[1] for v in both.values()), ZERO)
        other = (k1 - covered1) - (k0 - covered0)
        effects = {k: D(str(out["effects"][k])) for k in ("activity", "mix", "intensity")}
        effects["other"] = other
        i0, i1 = k0 / q0, k1 / q1
    res = _result(k0, k1, q0, q1, i0, i1, effects, dp)
    res["sites"] = {"inBoth": len(both), "other": sorted(set(sites) - set(both))}
    return res


def _result(k0, k1, a0, a1, i0, i1, effects: dict, dp: int) -> dict:
    change = k1 - k0
    shown = _settle(change, effects, dp)
    return {
        "before": float(_q(k0, dp)), "after": float(_q(k1, dp)), "change": float(_q(change, dp)) + 0.0, "changePct": _pct(k0, k1),
        "activityBefore": float(a0), "activityAfter": float(a1), "activityChangePct": _pct(a0, a1),
        "intensityBefore": float(_q(i0, 9)), "intensityAfter": float(_q(i1, 9)), "intensityChangePct": _pct(i0, i1),
        "effects": shown,
        # the unrounded sum against the change, for anyone checking the arithmetic
        "residual": float(_q(sum((v for v in effects.values() if v is not None), ZERO) - change, 9)) + 0.0,
    }
