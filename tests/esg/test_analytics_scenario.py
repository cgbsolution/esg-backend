"""WS8B: the scenario engine is deterministic, and with no projects it is the baseline exactly."""

import pytest

from app.esg.analytics.scenario import ScenarioError, digest, inputs_of, project, run

BASE = {
    "fy": "FY 2025-26",
    "values": {"S1": "1200.5", "S2_LB": "3600", "S2_MB": "3240", "S3": "15000", "ENERGY_GJ": "40000", "RE_GJ": "1800",
               "REVENUE_INR": "8000000000", "PIECES": "24000000"},
    # 5,00,000 kWh solar of 50,00,000: a 10 % renewable share, all of it rooftop solar, no PPA
    "electricity": {"grid": "4500000", "ppa": "0", "solar": "500000"},
}
PROJECTS = [
    {"id": "p1", "code": "P-001", "name": "Boiler on biomass", "scope": "S1", "annualAbatement": 400, "abatementUnit": "tCO2e",
     "startYear": 2027, "lifetimeYears": 2},
    {"id": "p2", "code": "P-002", "name": "VFD on compressors", "scope": "S2", "annualAbatement": 100, "abatementUnit": "tCO2e",
     "startYear": 2026, "lifetimeYears": 10},
    {"id": "p3", "code": "P-003", "name": "Condensate recovery", "scope": None, "annualAbatement": 500, "abatementUnit": "GJ",
     "startYear": 2026, "lifetimeYears": 10},
    {"id": "p4", "code": "P-004", "name": "Rainwater harvesting", "scope": None, "annualAbatement": 900, "abatementUnit": "kL",
     "startYear": 2026, "lifetimeYears": 10},
]


def test_no_projects_is_the_baseline_and_no_change_is_the_issued_year():
    out = project(BASE, {"horizonYear": 2030}, PROJECTS)
    assert [y["fy"] for y in out["years"]] == ["FY 2025-26", "FY 2026-27", "FY 2027-28", "FY 2028-29", "FY 2029-30"]
    base = out["years"][0]["scenario"]
    assert base["S1"] == 1200.5 and base["S2_LB"] == 3600 and base["S12_LB"] == 4800.5 and base["RE_PCT_ELEC"] == 10.0
    for y in out["years"]:
        assert y["scenario"] == y["baseline"]          # no projects chosen: the baseline exactly
        assert y["scenario"] == base                   # no growth, flat grid, no new target: the issued figures exactly
    assert out["gridFactorBase"] == 0.8                # 3600 t over 45,00,000 kWh


def test_same_inputs_same_hashes():
    a = {"horizonYear": 2035, "productionGrowthPct": 4, "turnoverGrowthPct": 9.5, "projectIds": ["p2", "p1"],
         "gridFactor": {"mode": "TREND", "trendPct": -1.5}, "reShare": [{"year": 2030, "pct": 40}, {"year": 2035, "pct": 70}]}
    i1, i2 = inputs_of(BASE, a, PROJECTS, []), inputs_of(BASE, {**a, "projectIds": ["p1", "p2", "p1"]}, PROJECTS, [])
    assert digest(i1) == digest(i2)
    o1, ih1, oh1 = run(i1)
    o2, ih2, oh2 = run(i2)
    assert (ih1, oh1) == (ih2, oh2) and o1 == o2


def test_projects_cut_their_scope_for_their_lifetime_only():
    out = project(BASE, {"horizonYear": 2030, "projectIds": ["p1", "p2", "p3", "p4"]}, PROJECTS)
    by = {y["fy"]: y for y in out["years"]}
    assert by["FY 2026-27"]["scenario"]["S1"] == 1200.5                  # p1 starts in FY 2027-28
    assert by["FY 2027-28"]["scenario"]["S1"] == 800.5
    assert by["FY 2028-29"]["scenario"]["S1"] == 800.5
    assert by["FY 2029-30"]["scenario"]["S1"] == 1200.5                  # two years of life, then gone
    assert by["FY 2026-27"]["scenario"]["S2_MB"] == 3140 and by["FY 2026-27"]["scenario"]["S2_LB"] == 3500
    assert by["FY 2026-27"]["scenario"]["ENERGY_GJ"] == 39500
    assert by["FY 2026-27"]["baseline"]["S2_MB"] == 3240                 # the baseline never has projects
    assert out["notModelled"] == ["p4"]


def test_renewable_target_and_grid_path():
    out = project(BASE, {"horizonYear": 2030, "reShare": [{"year": 2030, "pct": 55}],
                         "gridFactor": {"mode": "PATH", "path": [{"year": 2030, "value": 0.6}]}}, [])
    last = out["years"][-1]["scenario"]
    assert last["RE_PCT_ELEC"] == 55.0
    # grid power falls from 90 % to 45 % of the same electricity, and the factor from 0.8 to 0.6
    assert last["S2_MB"] == pytest.approx(3240 * 0.5 * 0.75, abs=0.001)
    # location-based counts PPA but not rooftop solar: all the new renewable power is solar here
    assert last["S2_LB"] == pytest.approx(3600 * 0.5 * 0.75, abs=0.001)
    mid = out["years"][2]["scenario"]                                    # FY 2027-28: halfway along both lines
    assert mid["RE_PCT_ELEC"] == pytest.approx(32.5, abs=0.001)


def test_growth_drives_intensity_and_targets_are_compared():
    t = [{"code": "T1", "label": "Scope 1+2 −42 %", "metric": "S12_LB", "fy": "FY 2029-30", "value": 2784.29, "direction": "DECREASE"}]
    out = project(BASE, {"horizonYear": 2030, "productionGrowthPct": 5, "turnoverGrowthPct": 10}, [], t)
    y1 = out["years"][1]["scenario"]
    assert y1["S1"] == pytest.approx(1200.5 * 1.05, abs=0.001) and y1["S3"] == pytest.approx(15000 * 1.1, abs=0.001)
    assert y1["INTENSITY_REV"] == pytest.approx((1200.5 + 3600) * 1.05 / (800 * 1.1), abs=0.001)
    assert out["targets"][0]["met"] is False and out["targets"][0]["gap"] > 0


def test_a_cut_larger_than_the_year_is_capped_at_zero():
    big = [{**PROJECTS[0], "annualAbatement": 5000, "startYear": 2026, "lifetimeYears": 1}]
    out = project(BASE, {"horizonYear": 2030, "projectIds": ["p1"]}, big)
    assert out["years"][1]["scenario"]["S1"] == 0 and out["years"][1]["capped"] == ["S1"]


def test_bad_assumptions_are_refused():
    with pytest.raises(ScenarioError):
        project(BASE, {"horizonYear": 2040}, [])
    with pytest.raises(ScenarioError):
        project(BASE, {"projectIds": ["nope"]}, PROJECTS)
    with pytest.raises(ScenarioError):
        project(BASE, {"reShare": [{"year": 2030, "pct": 120}]}, [])
    with pytest.raises(ScenarioError):
        project({**BASE, "values": {**BASE["values"], "S1": None}}, {}, [])
