"""Scope 3 line-item engine (WS3): factor precedence, method, data-quality score,
allocation, GWP sets, missing-is-not-zero, parity with engine 1, and hashing."""

from __future__ import annotations

import random
from datetime import date

from app.esg.calc import FSet, Inputs, Override, Rec, compute_inputs, hash_inputs
from app.esg.calc_v2 import extras_hash
from app.esg.catalog import factor_rows
from app.esg.scope3 import engine as E
from app.esg.scope3 import gwp as G

FY = "FY 2024-25"
REF = date(2025, 3, 1)


def line(**kw) -> E.Line:
    base = dict(key="line:1", fy=FY, cat=1, at="spend.fabric", q=1_000_000.0, u="INR")
    return E.Line(**{**base, **kw})


def fac(id_, level="DEFAULT", **kw) -> E.Factor:
    base = dict(id=id_, label=id_, level=level, at="spend.fabric", au="INR", cat=1, region="IN", valid_from=date(2023, 4, 1), valid_to=None,
                source="EEIO", co2e=0.01, year=2024)
    return E.Factor(**{**base, **kw})


# ── precedence ──────────────────────────────────────────────────────────────
def test_precedence_supplier_then_site_then_national_then_default_then_set():
    ln = line(pid="P1", plant="S1")
    fs = [fac("set", "SET"), fac("def"), fac("nat", "NATIONAL"), fac("site", "SITE", plant="S1"), fac("sup", "SUPPLIER", pid="P1", at="*")]
    order = []
    while fs:
        f = E.select(ln, fs, REF)
        order.append(f.id)
        fs = [x for x in fs if x.id != f.id]
    assert order == ["sup", "site", "nat", "def", "set"]


def test_supplier_factor_needs_that_supplier_and_site_factor_that_site():
    assert E.select(line(pid="P2"), [fac("sup", "SUPPLIER", pid="P1", at="*")], REF) is None
    assert E.select(line(plant="S2"), [fac("site", "SITE", plant="S1")], REF) is None
    assert E.select(line(), [fac("sup", "SUPPLIER", pid="P1", at="*")], REF) is None


def test_supplier_matches_across_years_by_code():
    f = fac("sup", "SUPPLIER", pid="P-2024", at="*")
    assert E.select(line(pid="P-2025"), [f], REF) is None
    assert E.select(line(pid="P-2025"), [f], REF, {"P-2024": "VCP-7", "P-2025": "VCP-7"}).id == "sup"
    assert E.select(line(pid="P-2025"), [f], REF, {"P-2024": "VCP-7", "P-2025": "VCP-8"}) is None


def test_period_unit_category_and_activity_must_match():
    assert E.select(line(), [fac("old", valid_to=date(2024, 4, 1))], REF) is None  # ends before the year's last month
    assert E.select(line(), [fac("future", valid_from=date(2025, 4, 1))], REF) is None
    assert E.select(line(), [fac("kg", au="kg")], REF) is None
    assert E.select(line(), [fac("c4", cat=4)], REF) is None
    assert E.select(line(), [fac("yarn", at="spend.yarn")], REF) is None
    assert E.select(line(), [fac("any-cat", cat=None)], REF).id == "any-cat"


def test_within_a_level_region_then_latest_then_version_then_id():
    ka = fac("ka", region="IN-KA")
    india = fac("in", region="IN")
    glob = fac("gl", region="GLOBAL")
    gb = fac("gb", region="GB")
    assert E.select(line(region="IN-KA"), [glob, india, ka], REF).id == "ka"
    assert E.select(line(region="IN-TN"), [glob, india, ka], REF).id == "in"
    assert E.select(line(), [glob, gb], REF).id == "gl"
    assert E.select(line(), [gb], REF) is None
    newer = fac("newer", valid_from=date(2024, 4, 1))
    assert E.select(line(), [india, newer], REF).id == "newer"
    v2 = fac("v2", version=2)
    assert E.select(line(), [india, v2], REF).id == "v2"
    assert E.select(line(), [fac("b"), fac("a")], REF).id == "a"


def test_a_real_supplier_factor_wins_over_a_reported_total():
    reported = fac("partner:P1", "SUPPLIER", pid="P1", at="*", real=False)
    real = fac("sup", "SUPPLIER", pid="P1", at="*")
    assert E.select(line(pid="P1"), [reported, real], REF).id == "sup"


# ── method and data quality ─────────────────────────────────────────────────
def test_method_ladder():
    assert E.method_of(line(reported=12.0), None) == "SUPPLIER_SPECIFIC"
    assert E.method_of(line(pid="P1"), fac("s", "SUPPLIER", pid="P1")) == "SUPPLIER_SPECIFIC"
    assert E.method_of(line(hint="HYBRID", u="kg"), fac("d")) == "HYBRID"
    assert E.method_of(line(pid="P1", u="kg", src="supplier_portal"), fac("d")) == "HYBRID"
    assert E.method_of(line(pid="P1", u="kg", src="manual"), fac("d")) == "AVERAGE_DATA"
    assert E.method_of(line(), fac("d")) == "SPEND"
    assert E.method_of(line(u="tkm", at="freight.road"), fac("d")) == "AVERAGE_DATA"


def test_dqi_scores_each_indicator():
    score, parts = E.dqi(line(compl=1), fac("sup", "SUPPLIER", pid="P1", verified=True, year=2025), "SUPPLIER_SPECIFIC")
    assert parts == {"technology": 1, "temporal": 1, "geographical": 1, "completeness": 1, "reliability": 1} and score == 1.0
    score, parts = E.dqi(line(src="manual"), fac("set", "SET", source="SET", year=2015), "SPEND")
    assert parts == {"technology": 4, "temporal": 4, "geographical": 3, "completeness": 3, "reliability": 4} and score == 3.6
    _, parts = E.dqi(line(), fac("gl", region="GLOBAL", source="DEFRA", year=2010), "AVERAGE_DATA")
    assert parts["geographical"] == 4 and parts["temporal"] == 5 and parts["reliability"] == 2 and parts["completeness"] == 2
    score, parts = E.dqi(line(reported=5.0), None, "SUPPLIER_SPECIFIC")
    assert parts["reliability"] == 3 and score == 1.6


# ── calculation ─────────────────────────────────────────────────────────────
def test_allocation_spreads_facility_share_over_the_suppliers_lines():
    f = fac("alloc", "SUPPLIER", pid="P1", at="*", kind="ALLOCATION", co2e=None, facility=1000.0, share=20.0)
    lines = [line(key="line:a", pid="P1", q=300.0), line(key="line:b", pid="P1", q=100.0)]
    outs = E.compute_lines(FY, lines, [f], "AR5")
    assert [o.t for o in outs] == [150.0, 50.0]
    assert all(o.method == "SUPPLIER_SPECIFIC" for o in outs)


def test_gas_factor_follows_the_gwp_set():
    f = fac("diesel", at="freight.road", au="tkm", cat=4, co2e=None, gases=(("CH4", 1.0), ("CO2", 100.0), ("N2O", 0.1)))
    ln = line(at="freight.road", u="tkm", cat=4, q=1000.0)
    ar5 = E.compute_lines(FY, [ln], [f], "AR5")[0].t
    ar6 = E.compute_lines(FY, [ln], [f], "AR6")[0].t
    assert ar5 == round(1000 * (100 + 28 + 26.5) / 1000, 6)
    assert ar6 == round(1000 * (100 + 27 + 27.3) / 1000, 6)


def test_a_gas_without_a_gwp_in_the_set_is_not_zero():
    kg, why = G.co2e({"HFC-32": 1.0}, "AR6")
    assert kg is None and "AR6" in why
    f = fac("r32", at="spend.fabric", co2e=None, gases=(("HFC-32", 1.0),))
    o = E.compute_lines(FY, [line()], [f], "AR6")[0]
    assert o.t is None and "AR6" in o.note
    assert G.co2e({"HFC-32": 0.5, "HFC-125": 0.5}, "AR5") == (1923.5, None)


def test_missing_is_not_zero():
    outs = E.compute_lines(FY, [line(key="line:a"), line(key="line:b", at="spend.yarn")], [fac("fab")], "AR5")
    res = {r.code: r for r in E.category_results(FY, outs, {})}
    assert res["GHG_S3_C1"].value is None
    assert "1 of 2 lines" in res["GHG_S3_C1"].note and "spend.yarn" in res["GHG_S3_C1"].note
    assert res["GHG_S3_TOTAL"].value is None
    assert res["GHG_S3_C2"].value is None and "not been decided" in res["GHG_S3_C2"].note
    res = {r.code: r for r in E.category_results(FY, [], {"8": ["NOT_RELEVANT", "Under operational control."]})}
    assert res["GHG_S3_C8"].note == "Not relevant: Under operational control."


def test_category_shares_and_weighted_dqi():
    sup = fac("sup", "SUPPLIER", pid="P1", at="*", verified=True, co2e=0.005, year=2025)
    lines = [line(key="line:a", pid="P1", q=1_000_000.0, compl=1), line(key="line:b", q=1_000_000.0, compl=1)]
    outs = E.compute_lines(FY, lines, [sup, fac("eeio", co2e=0.015)], "AR5")
    res = {r.code: r.value for r in E.category_results(FY, outs, {})}
    assert res["GHG_S3_C1"] == 20.0
    assert res["S3_SHARE_SUPPLIER_C1"] == 25.0 and res["S3_SHARE_SPEND_C1"] == 75.0
    a, b = outs[0].dqi, outs[1].dqi
    assert res["S3_DQI_C1"] == round((a * 5 + b * 15) / 20, 2)
    assert res["S3_DQI_TOTAL"] == res["S3_DQI_C1"] and res["S3_SHARE_SUPPLIER_TOTAL"] == 25.0


def test_imported_lines_replace_ledger_lines_of_the_same_activity():
    recs = [Rec("r1", "S1", date(2024, 6, 1), "S3_C1_FABRIC_INR", 2_000_000.0), Rec("r2", "S1", date(2024, 6, 1), "S3_C1_YARN_INR", 1_000_000.0)]
    sets = [FSet("set", "IN-GENERIC", 1, date(2023, 4, 1), None, {r["factorCode"]: (f"f-{r['factorCode']}", r["value"]) for r in factor_rows(1)})]
    s3 = {"lines": [{"id": "x", "fy": FY, "cat": 1, "at": "spend.fabric", "q": 500_000.0, "u": "INR"}]}
    _res, outs = E.compute([FY], recs, sets, [], s3)
    keys = sorted(o.line.key for o in outs if o.line.cat == 1)
    assert keys == ["line:x", "rec:S3_C1_YARN_INR"]


def test_import_line_takes_its_activity_from_the_mapping_table():
    lines = E.import_lines([{"id": "1", "fy": FY, "cat": 1, "mg": " Fabric ", "q": 1.0, "u": "INR"},
                            {"id": "2", "fy": FY, "cat": 4, "mg": "Fabric", "q": 1.0, "u": "INR"}], {"1": {"fabric": "spend.fabric"}})
    assert [ln.at for ln in lines] == ["spend.fabric", None]


def test_end_of_life_split_uses_the_set_waste_factors_in_category_12():
    recs = [Rec("r1", "S1", date(2024, 6, 1), "S3_C12_PRODUCT_T", 100.0)]
    sets = [FSet("set", "IN-GENERIC", 1, date(2023, 4, 1), None, {r["factorCode"]: (f"f-{r['factorCode']}", r["value"]) for r in factor_rows(1)})]
    whole, _ = E.compute([FY], recs, sets, [], {})
    split, outs = E.compute([FY], recs, sets, [], {"eol": {"landfill": 60, "incineration": 30, "recycling": 10}})
    w = {r.code: r.value for r in whole}
    s = {r.code: r.value for r in split}
    f = {r["factorCode"]: r["value"] for r in factor_rows(1)}
    assert w["GHG_S3_C12"] == round(100 * f["S3_EOL_TEXTILE"] / 1000, 6)
    assert s["GHG_S3_C12"] == round((60 * f["S3_WASTE_LANDFILL"] + 30 * f["S3_WASTE_INCINERATE"] + 10 * f["S3_WASTE_RECYCLE"]) / 1000, 6)
    assert sorted(o.line.at for o in outs if o.line.cat == 12) == ["waste.incineration", "waste.landfill", "waste.recycling"]


# ── engine 2 against engine 1 ───────────────────────────────────────────────
def _inputs(engine: int, extras: dict | None = None) -> Inputs:
    m = date(2024, 6, 1)
    recs = [Rec("a", "S1", m, "S3_C1_FABRIC_INR", 10_000_000.0), Rec("b", "S1", m, "S3_C1_YARN_INR", 4_000_000.0),
            Rec("c", "S1", m, "S3_C4_TKM", 20_000.0), Rec("d", "S1", m, "WASTE_LANDFILL_T", 3.0), Rec("e", "S1", m, "DG_DIESEL_L", 1_000.0),
            Rec("f", "S1", m, "ELEC_GRID_KWH", 50_000.0), Rec("g", "S1", m, "S3_C6_AIR_PKM", 10_000.0)]
    sets = [FSet("set", "IN-GENERIC", 1, date(2023, 4, 1), None, {r["factorCode"]: (f"f-{r['factorCode']}", r["value"]) for r in factor_rows(1)})]
    ovs = [Override("P1", "S3_C1_FABRIC_INR", 2_000_000.0, 12.5)]
    return Inputs(records=recs, sets=sets, overrides=ovs, site_types={"S1": "MANUFACTURING"}, fys=[FY], engine=engine,
                  extras={"s3": extras or {}} if engine == 2 else {})


def test_engine_2_agrees_with_engine_1_on_the_ledger_and_leaves_other_scopes_alone():
    one = {(r.code, r.plant, r.month): r.value for r in compute_inputs(_inputs(1))}
    two = {(r.code, r.plant, r.month): r.value for r in compute_inputs(_inputs(2))}
    for code in ("GHG_S3_C1", "GHG_S3_C3", "GHG_S3_C4", "GHG_S3_C5", "GHG_S3_C6", "GHG_S3_TOTAL"):
        assert two[(code, None, None)] == one[(code, None, None)], code
    assert {k: v for k, v in one.items() if not k[0].startswith("GHG_S3_")} == {k: v for k, v in two.items() if not k[0].startswith(("GHG_S3_", "S3_"))}
    assert two[("S3_SHARE_SUPPLIER_C1", None, None)] > 0
    assert one[("GHG_S3_C7", None, None)] is None and two[("GHG_S3_C7", None, None)] is None


def test_engine_2_overrides_count_only_in_their_own_year():
    inp = _inputs(2, {"partnerFy": {"P1": "FY 2023-24"}})
    res = {r.code: r.value for r in compute_inputs(inp) if r.plant is None and r.month is None}
    f = {r["factorCode"]: r["value"] for r in factor_rows(1)}
    assert res["GHG_S3_C1"] == round((10_000_000 * f["S3_FABRIC_SPEND"] + 4_000_000 * f["S3_YARN_SPEND"]) / 1000, 6)
    assert res["S3_SHARE_SUPPLIER_C1"] == 0.0


def test_engine_2_hash_differs_from_engine_1_and_ignores_order():
    lines = [{"id": str(i), "fy": FY, "cat": 1, "at": "spend.fabric", "q": float(i), "u": "INR"} for i in range(30)]
    facs = [{"id": f"f{i}", "name": "x", "version": 1, "level": "DEFAULT", "at": "spend.fabric", "au": "INR", "from": "2023-04-01",
             "gases": {"CO2": 1.0, "CH4": 0.1}} for i in range(5)]
    a = _inputs(2, {"lines": lines, "factors": facs, "relevance": {FY: {"1": ["RELEVANT", "why"]}}})
    shuffled = lines[:]
    random.Random(7).shuffle(shuffled)
    b = _inputs(2, {"factors": list(reversed(facs)), "relevance": {FY: {"1": ["RELEVANT", "why"]}}, "lines": shuffled})
    assert hash_inputs(a) == hash_inputs(b)
    assert hash_inputs(a) != hash_inputs(_inputs(1))
    c = _inputs(2, {"lines": lines[:-1], "factors": facs, "relevance": {FY: {"1": ["RELEVANT", "why"]}}})
    assert hash_inputs(c) != hash_inputs(a)
    assert extras_hash("h", a) != extras_hash("other", a)


def test_engine_2_is_deterministic():
    lines = [{"id": str(i), "fy": FY, "cat": 1, "mg": "Fabric", "pid": f"P{i % 3}", "q": 1000.0 * i, "u": "INR"} for i in range(1, 20)]
    s3 = {"lines": lines, "mappings": {"1": {"fabric": "spend.fabric"}}}
    first = [(r.code, r.value, r.note) for r in compute_inputs(_inputs(2, s3))]
    for _ in range(3):
        assert [(r.code, r.value, r.note) for r in compute_inputs(_inputs(2, s3))] == first
