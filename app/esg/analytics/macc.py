"""Marginal abatement cost curve (WS8A). Pure: no database, no clock.

Cost per unit abated is the net present cost of a project over its life divided
by what it abates over that life:

    NPV  = capex + sum(opex_delta / (1 + r)^t, t = 1..L)
    cost = NPV / (annual_abatement * L)

``opex_delta`` is the change in yearly running cost the project causes, so a
saving is negative and can make the cost per tonne negative (the project pays
for itself). Abatement is not discounted. Arithmetic is in Decimal and rounded
half up at the end, so the same inputs always give the same curve.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

UNITS = ("tCO2e", "kL", "GJ")


def _d(v) -> Decimal:
    return Decimal(str(v or 0))


def _q(v: Decimal, dp: int) -> float:
    return float(v.quantize(Decimal(1).scaleb(-dp), rounding=ROUND_HALF_UP))


def npv_cost(capex, opex_delta, lifetime: int, rate) -> Decimal:
    """Present cost of the project at the start: capex now, running-cost change at the end of each year."""
    r = _d(rate)
    if r <= -1:
        raise ValueError("The discount rate must be above -100%.")
    total, f = _d(capex), Decimal(1)
    for _ in range(max(int(lifetime), 0)):
        f = f / (1 + r)
        total += _d(opex_delta) * f
    return total


def cost_per_unit(capex, opex_delta, annual_abatement, lifetime: int, rate) -> Decimal | None:
    """NPV over lifetime abatement. None when the project abates nothing."""
    life_abatement = _d(annual_abatement) * int(lifetime)
    if life_abatement <= 0:
        return None
    return npv_cost(capex, opex_delta, lifetime, rate) / life_abatement


@dataclass(frozen=True)
class Bar:
    id: str
    name: str
    annual: float  # width: abatement per year
    cost: float  # height: cost per unit abated
    npv: float
    x0: float
    x1: float


def curve(projects: list[dict], rate, unit: str = "tCO2e") -> dict:
    """The curve for one unit of abatement: bars sorted cheapest first.

    Each project is a dict with id, name, capexInr, opexDeltaInr, annualAbatement,
    abatementUnit, lifetimeYears. Projects that abate nothing in this unit are
    listed separately, never drawn with a made-up cost."""
    priced, skipped = [], []
    for p in projects:
        if (p.get("abatementUnit") or "tCO2e") != unit:
            continue
        c = cost_per_unit(p.get("capexInr"), p.get("opexDeltaInr"), p.get("annualAbatement"), int(p.get("lifetimeYears") or 0), rate)
        if c is None:
            skipped.append(p["id"])
            continue
        priced.append((c, -_d(p.get("annualAbatement")), str(p["id"]), p))
    priced.sort(key=lambda x: (x[0], x[1], x[2]))
    bars, x = [], Decimal(0)
    for c, _, _, p in priced:
        w = _d(p.get("annualAbatement"))
        npv = npv_cost(p.get("capexInr"), p.get("opexDeltaInr"), int(p.get("lifetimeYears") or 0), rate)
        bars.append(Bar(id=str(p["id"]), name=p.get("name") or "", annual=_q(w, 3), cost=_q(c, 2), npv=_q(npv, 0),
                        x0=_q(x, 3), x1=_q(x + w, 3)))
        x += w
    negative = sum((_d(b.annual) for b in bars if b.cost < 0), Decimal(0))
    return {"unit": unit, "rate": float(_d(rate)), "bars": [b.__dict__ for b in bars], "skipped": skipped,
            "totalAnnual": _q(x, 3), "payingForItself": _q(negative, 3)}
