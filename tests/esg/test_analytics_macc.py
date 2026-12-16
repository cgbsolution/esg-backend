"""MACC arithmetic (WS8A): pure, worked by hand."""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.esg.analytics import macc as M


def test_npv_cost_by_hand():
    # 1 crore now, 5 lakh saved a year for 10 years at 10 %: annuity factor 6.1445671
    assert round(M.npv_cost(10_000_000, -500_000, 10, 0.10), 2) == Decimal("6927716.45")
    assert M.npv_cost(100, 0, 5, 0.10) == 100  # no running-cost change: just capex
    assert M.npv_cost(0, 10, 2, 0) == 20  # undiscounted at 0 %


def test_cost_per_tonne_and_paying_projects():
    assert round(M.cost_per_unit(10_000_000, -500_000, 500, 10, 0.10), 2) == Decimal("1385.54")
    assert M.cost_per_unit(200_000, -100_000, 40, 8, 0.10) < 0  # pays for itself
    assert M.cost_per_unit(100, 0, 0, 10, 0.10) is None  # abates nothing: no made-up cost
    assert M.cost_per_unit(100, 0, 10, 0, 0.10) is None  # no lifetime
    with pytest.raises(ValueError):
        M.npv_cost(1, 1, 1, -1)


def test_curve_orders_cheapest_first_and_stacks_widths():
    ps = [
        {"id": "solar", "name": "Rooftop solar", "capexInr": 10_000_000, "opexDeltaInr": -500_000, "annualAbatement": 500, "lifetimeYears": 10},
        {"id": "led", "name": "LED", "capexInr": 200_000, "opexDeltaInr": -100_000, "annualAbatement": 40, "lifetimeYears": 8},
        {"id": "vfd", "name": "Compressor VFD", "capexInr": 600_000, "opexDeltaInr": -50_000, "annualAbatement": 60, "lifetimeYears": 10},
        {"id": "none", "name": "Study", "capexInr": 50_000, "opexDeltaInr": 0, "annualAbatement": 0, "lifetimeYears": 5},
        {"id": "rwh", "name": "Rainwater", "capexInr": 900_000, "opexDeltaInr": 0, "annualAbatement": 3000, "abatementUnit": "kL", "lifetimeYears": 15},
    ]
    c = M.curve(ps, 0.10)
    assert [b["id"] for b in c["bars"]] == ["led", "vfd", "solar"]
    costs = [b["cost"] for b in c["bars"]]
    assert costs == sorted(costs)
    assert [(b["x0"], b["x1"]) for b in c["bars"]] == [(0.0, 40.0), (40.0, 100.0), (100.0, 600.0)]
    assert c["skipped"] == ["none"] and c["totalAnnual"] == 600.0 and c["payingForItself"] == 40.0
    water = M.curve(ps, 0.10, unit="kL")
    assert [b["id"] for b in water["bars"]] == ["rwh"] and water["bars"][0]["cost"] == 20.0  # 9 lakh / 45,000 kL
    assert M.curve(list(reversed(ps)), 0.10) == c  # order of input does not matter


def test_ties_break_on_size_then_id():
    same = {"capexInr": 1000, "opexDeltaInr": 0, "lifetimeYears": 10}
    c = M.curve([{"id": "b", "annualAbatement": 1, **same, "capexInr": 100}, {"id": "a", "annualAbatement": 1, **same, "capexInr": 100},
                 {"id": "c", "annualAbatement": 2, **same, "capexInr": 200}], 0.05)
    assert [b["id"] for b in c["bars"]] == ["c", "a", "b"]
