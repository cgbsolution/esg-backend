"""BRSR Core breakdowns (engine 5-8): they add results, and leave every base result exactly as it was."""

from __future__ import annotations

from datetime import date

import pytest

from app.esg import calc
from app.esg.catalog import CORE_ATTRIBUTES, RESULTS

FY = "FY 2025-26"
M1, M2 = date(2025, 4, 1), date(2025, 5, 1)
FACTORS = {"GRID_ELEC_IN": ("f-grid", 0.675), "DIESEL": ("f-dsl", 2.68), "LPG": ("f-lpg", 2.98), "PNG": ("f-png", 2.1),
           "FURNACE_OIL": ("f-fo", 3.1), "R410A": ("f-r410", 2088.0), "PPA_RENEWABLE": ("f-ppa", 0.0),
           "NCV_ELEC": ("f-ncv-e", 0.0036), "NCV_DIESEL": ("f-ncv-d", 0.0358), "NCV_LPG": ("f-ncv-l", 0.0473)}
SET = calc.FSet("set-1", "IN", 1, date(2023, 4, 1), None, FACTORS)


def _recs() -> list[calc.Rec]:
    rows = [
        ("P1", M1, "ELEC_GRID_KWH", 300_000), ("P1", M1, "ELEC_SOLAR_KWH", 20_000), ("P1", M1, "ELEC_PPA_KWH", 10_000),
        ("P1", M1, "DG_DIESEL_L", 4_000), ("P1", M1, "LPG_KG", 500), ("P1", M1, "REFRIGERANT_KG", 2),
        ("P1", M1, "PRODUCTION_PIECES", 200_000), ("P1", M1, "WATER_DISCHARGE_KL", 900),
        ("P1", M1, "WASTE_FABRIC_T", 10), ("P1", M1, "WASTE_PLASTIC_T", 2), ("P1", M1, "WASTE_EWASTE_T", 0.5),
        ("P1", M1, "WASTE_RECYCLED_T", 8), ("P1", M1, "WASTE_REUSED_T", 1.5), ("P1", M1, "WASTE_LANDFILL_T", 2),
        ("P1", M1, "WASTE_OTHER_DISPOSAL_T", 1),
        ("P2", M2, "ELEC_GRID_KWH", 100_000), ("P2", M2, "WATER_DISCHARGE_KL", 400), ("P2", M2, "WASTE_BATTERY_T", 0.2),
        ("P2", M2, "PRODUCTION_PIECES", 50_000), ("P2", M2, "WASTE_INCINERATED_T", 0.2),
    ]
    return [calc.Rec(f"r{i:03d}", p, m, c, float(v)) for i, (p, m, c, v) in enumerate(rows)]


def _run(engine: int, core: dict | None = None) -> dict[str, calc.Result]:
    inp = calc.Inputs(records=_recs(), sets=[SET], overrides=[], site_types={"P1": "MANUFACTURING", "P2": "MANUFACTURING"},
                      fys=[FY], engine=engine, extras={"core": core} if core is not None else {})
    return {r.code: r for r in calc.compute_inputs(inp) if r.plant is None and r.month is None}


CORE = {"version": 1, "discharge": {"P1": ["THIRD_PARTY", "TERTIARY"], "P2": ["SURFACE", None]}}


def test_engine_numbers():
    assert calc.engine_for(False, False, True) == 5
    assert calc.engine_for(True, True, True) == 8
    assert calc.engine_for(True, False) == 2
    assert set(calc.CORE_ENGINES) <= set(calc.ENGINES)


def test_base_engine_unchanged_by_new_streams():
    """Engine 1 ignores the new waste streams, as it always did, so old runs still verify."""
    base = _run(1)
    assert base["WASTE_TOTAL_T"].value == pytest.approx(10.5)  # fabric + e-waste only
    assert "WASTE_CAT_A_T" not in base and "ELEC_RENEWABLE_PCT" not in base


def test_core_totals_and_breakdowns_add_up():
    r = _run(5, CORE)
    assert r["WASTE_TOTAL_T"].value == pytest.approx(12.7)
    cats = sum(r[f"WASTE_CAT_{k}_T"].value for k in "ABCDEFGH")
    assert cats == pytest.approx(r["WASTE_TOTAL_T"].value)
    assert r["WASTE_CAT_A_T"].value == pytest.approx(2) and r["WASTE_CAT_E_T"].value == pytest.approx(0.2)
    rec = r["WASTE_REC_RECYCLED_T"].value + r["WASTE_REC_REUSED_T"].value + r["WASTE_REC_OTHER_T"].value
    assert rec == pytest.approx(r["WASTE_RECOVERED_T"].value) == pytest.approx(9.5)
    dis = r["WASTE_DIS_INCINERATION_T"].value + r["WASTE_DIS_LANDFILL_T"].value + r["WASTE_DIS_OTHER_T"].value
    assert dis == pytest.approx(r["WASTE_DISPOSED_T"].value) == pytest.approx(3.2)


def test_scope1_by_gas_adds_to_scope1():
    r = _run(5, CORE)
    gases = sum(r[f"GHG_S1_{g}_TCO2E"].value for g in calc.GASES)
    assert gases == pytest.approx(r["GHG_S1_TCO2E"].value, rel=1e-6)
    assert r["GHG_S1_HFC_TCO2E"].value == pytest.approx(2 * 2088 / 1000, rel=1e-6)
    assert r["GHG_S1_CO2_TCO2E"].value > 0.99 * (r["GHG_S1_TCO2E"].value - r["GHG_S1_HFC_TCO2E"].value)


def test_renewable_share_of_electricity_and_per_piece():
    r = _run(5, CORE)
    assert r["ELEC_RENEWABLE_PCT"].value == pytest.approx(round(30_000 / 430_000 * 100, 1))
    assert r["WASTE_PER_PIECE"].value == pytest.approx(12.7 * 1_000_000 / 250_000, rel=1e-6)
    assert r["ENERGY_PER_PIECE"].value == pytest.approx(r["ENERGY_TOTAL_GJ"].value * 1000 / 250_000, rel=1e-4)


def test_per_piece_cannot_be_computed_without_its_factor():
    """A missing NCV makes energy per piece "cannot be computed", never zero."""
    bare = calc.FSet("set-2", "IN", 1, date(2023, 4, 1), None, {k: v for k, v in FACTORS.items() if not k.startswith("NCV_")})
    inp = calc.Inputs(records=_recs(), sets=[bare], overrides=[], site_types={}, fys=[FY], engine=5, extras={"core": CORE})
    r = {x.code: x for x in calc.compute_inputs(inp) if x.plant is None and x.month is None}
    assert r["ENERGY_PER_PIECE"].value is None and r["ENERGY_PER_PIECE"].note


def test_water_discharge_by_destination_and_treatment():
    r = _run(5, CORE)
    assert r["WATER_DIS_THIRD_T_KL"].value == pytest.approx(900)
    assert "tertiary treatment" in r["WATER_DIS_THIRD_T_KL"].formula
    assert r["WATER_DIS_SURFACE_NT_KL"].value == pytest.approx(400)
    total = sum(r[f"WATER_DIS_{d}_{t}_KL"].value for d in ("SURFACE", "GROUND", "SEA", "THIRD", "OTHER") for t in ("NT", "T"))
    assert total == pytest.approx(r["WATER_DISCHARGE_KL"].value)


def test_base_results_identical_between_engine_1_and_5_without_new_streams():
    """With no new-stream records, every result engine 1 makes is the same in engine 5."""
    recs = [x for x in _recs() if x.metric not in calc.WASTE_GEN_CORE[len(calc.WASTE_GEN_BASE):] + ("WASTE_REUSED_T", "WASTE_OTHER_DISPOSAL_T")]
    common = dict(records=recs, sets=[SET], overrides=[], site_types={"P1": "MANUFACTURING", "P2": "MANUFACTURING"}, fys=[FY])
    one = {(r.code, r.plant, r.month): r.value for r in calc.compute_inputs(calc.Inputs(**common, engine=1))}
    five = {(r.code, r.plant, r.month): r.value for r in calc.compute_inputs(calc.Inputs(**common, engine=5, extras={"core": CORE}))}
    assert {k: five[k] for k in one} == one


def test_hash_pins_core_inputs():
    a = calc.Inputs(records=_recs(), sets=[SET], overrides=[], site_types={}, fys=[FY], engine=5, extras={"core": CORE})
    b = calc.Inputs(records=_recs(), sets=[SET], overrides=[], site_types={}, fys=[FY], engine=5,
                    extras={"core": {"version": 1, "discharge": {"P1": ["SEA", "NONE"]}}})
    assert calc.hash_inputs(a) != calc.hash_inputs(b)


def test_every_core_attribute_result_is_catalogued():
    for _n, (_title, codes) in CORE_ATTRIBUTES.items():
        for c in codes:
            assert c in RESULTS, c
