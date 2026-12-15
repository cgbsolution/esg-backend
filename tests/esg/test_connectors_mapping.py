"""The connector mapping on its own (WS2B): no database, no API."""

from __future__ import annotations

from datetime import date

import pytest

from app.esg.connectors import mapping as MP
from app.esg.connectors.library import LIBRARY, sample_rows

SITES = {
    "p1": {"id": "p1", "code": "KTW-S01", "name": "Unit 01", "siteType": "FACTORY"},
    "p2": {"id": "p2", "code": "KTW-S02", "name": "Unit 02", "siteType": "FACTORY"},
    "co": {"id": "co", "code": "KTW-CO", "name": "Corporate office", "siteType": "OFFICE"},
}
LK = MP.Lookups(SITES, meters={"bm7731042": ("p2", "ELECTRICITY"), "wb-1": ("p1", "WATER")}, closed={date(2026, 3, 1)}, today=date(2026, 7, 10))
GRN = {**LIBRARY["erp_fuel_grn"]["spec"], "site": {"by": "code", "map": {"1001": "KTW-S01", "1002": "KTW-S02", "1050": None}}}


def grn(**kw) -> dict:
    return {"GRN No": "1", "Plant": "1001", "Posting Date": "04.06.2026", "Material": "HSD", "Quantity": "1,640", "UoM": "LTR", **kw}


@pytest.mark.parametrize("raw, want", [
    ("1,23,456.50", 123456.5), ("123456.5", 123456.5), ("(12.5)", -12.5), ("12.5-", -12.5), (" 3 300 ", 3300.0), (7, 7.0),
    ("", None), ("abc", None), ("1.2.3", None), (True, None), (float("nan"), None),
])
def test_numbers_as_erp_systems_write_them(raw, want):
    assert MP.parse_number(raw) == want


@pytest.mark.parametrize("raw, fmt, want", [
    ("04.06.2026", "DD.MM.YYYY", date(2026, 6, 4)), ("04/06/2026", "auto", date(2026, 6, 4)), ("2026-06-04", "DD.MM.YYYY", date(2026, 6, 4)),
    ("Jun-2026", "auto", date(2026, 6, 1)), ("2026-06-30T23:30:00Z", "auto", date(2026, 7, 1)),  # 05:00 IST on 1 July
    ("06/04/2026", "MM/DD/YYYY", date(2026, 6, 4)), ("31.02.2026", "DD.MM.YYYY", None), ("", "auto", None),
])
def test_dates_are_day_first_and_in_india_time(raw, fmt, want):
    assert MP.parse_date(raw, fmt) == want


def test_units_resolve_through_the_map_and_common_spellings():
    assert MP.resolve_unit("LTR", "L") == "L" and MP.resolve_unit("Litres", "L") == "L"
    assert MP.resolve_unit("KL", "L", {"KL": "kL"}) == "kL"
    assert MP.resolve_unit("GAL", "L") is None and MP.resolve_unit("kg", "L") is None


def test_conversion_notes_use_indian_grouping_and_never_exponents():
    from app.esg.units import to_canonical
    assert to_canonical(3.1, "kL", "L").note == "3.1 kL × 1,000 = 3,100 L"
    assert to_canonical(1500, "kL", "L").note == "1,500 kL × 1,000 = 15,00,000 L"
    assert to_canonical(250, "mL", "L").note == "250 mL × 0.001 = 0.25 L"
    assert to_canonical(0.5, "MWh", "kWh").note == "0.5 MWh × 1,000 = 500 kWh"


def test_entry_months_follow_the_metric_frequency():
    assert MP.entry_month("DG_DIESEL_L", date(2026, 6, 4)) == date(2026, 6, 1)
    assert MP.entry_month("HC_EMP_PERM_F", date(2026, 6, 4)) == date(2027, 3, 1)  # FY 2026-27
    assert MP.entry_month("HC_EMP_PERM_F", date(2026, 2, 4)) == date(2026, 3, 1)
    assert MP.period_label("HC_EMP_PERM_F", date(2027, 3, 1)) == "FY 2026-27"
    assert MP.period_label("DG_DIESEL_L", date(2026, 6, 1)) == "Jun 2026"


def test_a_good_receipt_is_accepted_and_converted():
    m = MP.map_row(grn(), GRN, LK)
    assert (m.status, m.siteCode, m.metricCode, m.month, m.value, m.unit) == ("ACCEPTED", "KTW-S01", "DG_DIESEL_L", date(2026, 6, 1), 1640, "L")
    kl = MP.map_row(grn(Quantity="3.28", UoM="KL"), GRN, LK)
    assert (kl.status, kl.value, kl.unit, kl.sourceValue, kl.sourceUnit) == ("ACCEPTED", 3280, "L", 3.28, "kL")


@pytest.mark.parametrize("change, code", [
    ({"UoM": "GAL"}, "BAD_UNIT"), ({"Plant": "9999"}, "UNKNOWN_SITE"), ({"Posting Date": "2026-06-04x"}, "BAD_DATE"),
    ({"Posting Date": "11.07.2026"}, "FUTURE_DATE"), ({"Posting Date": "15.03.2026"}, "PERIOD_CLOSED"), ({"Quantity": "n/a"}, "NOT_NUMERIC"),
    ({"Quantity": "(40)"}, "NEGATIVE"), ({"Material": "Kerosene"}, "UNMAPPED_METRIC"),
])
def test_each_bad_row_says_why(change, code):
    m = MP.map_row(grn(**change), GRN, LK)
    assert m.status == "REJECTED" and code in [e["code"] for e in m.errors] and all(e["message"] for e in m.errors)


def test_rows_mapped_to_nothing_are_skipped_not_rejected():
    assert MP.map_row(grn(Material="Petrol"), GRN, LK).status == "SKIPPED"
    assert MP.map_row(grn(Plant="1050"), GRN, LK).status == "SKIPPED"
    only = {**GRN, "filters": [{"column": "Material", "op": "in", "values": ["hsd"]}]}  # keep only these
    assert MP.map_row(grn(), only, LK).status == "ACCEPTED" and MP.map_row(grn(Material="FO"), only, LK).status == "SKIPPED"
    drop = {**GRN, "filters": [{"column": "Material", "op": "not_in", "values": ["HSD"]}]}  # leave these out
    assert MP.map_row(grn(), drop, LK).status == "SKIPPED" and MP.map_row(grn(Material="FO"), drop, LK).status == "ACCEPTED"


def test_sign_flip_and_scale():
    spec = {**GRN, "sign": "flip", "scale": 1000}
    m = MP.map_row(grn(Quantity="-1.64", UoM="L"), spec, LK)
    assert (m.status, m.value) == ("ACCEPTED", 1640)


def test_company_wide_values_go_to_the_corporate_office():
    spec = LIBRARY["erp_spend"]["spec"]
    m = MP.map_row({"Material Group": "Fabric", "Posting Date": "05.06.2026", "Amount": "2,50,000.00", "Currency": "INR"}, spec, LK)
    assert (m.status, m.siteCode, m.metricCode, m.month, m.value) == ("ACCEPTED", "KTW-CO", "S3_C1_FABRIC_INR", date(2027, 3, 1), 250000)
    no_co = MP.Lookups({k: v for k, v in SITES.items() if k != "co"}, today=date(2026, 7, 10))
    assert "NO_CORPORATE_SITE" in [e["code"] for e in MP.map_row({"Material Group": "Fabric", "Posting Date": "05.06.2026",
                                                                  "Amount": "1", "Currency": "INR"}, spec, no_co).errors]


def test_meters_give_the_site_and_the_metric():
    spec = LIBRARY["meter_interval"]["spec"]
    m = MP.map_row({"meter": "BM7731042", "start": "2026-06-01T00:00:00+05:30", "value": "412.5", "unit": "kWh"}, spec, LK)
    assert (m.status, m.siteCode, m.metricCode, m.value) == ("ACCEPTED", "KTW-S02", "ELEC_GRID_KWH", 412.5)
    w = MP.map_row({"meter": "WB-1", "start": "2026-06-01", "value": "12", "unit": "kL"}, spec, LK)
    assert (w.siteCode, w.metricCode) == ("KTW-S01", "WATER_MUNICIPAL_KL")
    assert "UNKNOWN_METER" in [e["code"] for e in MP.map_row({"meter": "X", "start": "2026-06-01", "value": "1", "unit": "kWh"}, spec, LK).errors]


def test_aggregation_sum_avg_last():
    rows = [(date(2026, 6, 30), 2, 410.0), (date(2026, 6, 1), 1, 400.0), (date(2026, 6, 30), 1, 405.0)]
    assert MP.aggregate("sum", rows) == 1215 and MP.aggregate("avg", rows) == 405 and MP.aggregate("last", rows) == 410
    hr = LIBRARY["hrms_workforce"]["spec"]
    assert MP.how_for(hr, "HC_EMP_PERM_F") == "last" and MP.how_for(hr, "TRAINING_HOURS_H") == "sum"


def test_a_spec_is_checked_before_use():
    assert MP.check(GRN, LIBRARY["erp_fuel_grn"]["columns"]) == []
    problems = MP.check({**GRN, "metric": {"by": "map", "map": {"HSD": "NOPE"}}}, ["Plant"])
    assert any("Unknown metric code" in p for p in problems) and any("Not in the file" in p for p in problems)
    assert MP.check({"columns": {"value": "v", "date": "d"}, "metric": {"by": "fixed", "fixed": "DG_DIESEL_L"}}) == [
        "Choose the column that names the site (plant, location or meter)."]
    assert MP.check({"columns": {"value": "v", "date": "d"}, "metric": {"by": "fixed", "fixed": "S3_C1_FABRIC_INR"}}) == []  # company-wide
    assert "Scale cannot be zero." in MP.check({**GRN, "scale": 0})


def test_preview_shows_fifty_rows_with_errors_and_totals():
    rows = [grn(**{"GRN No": str(i), "Quantity": "100"}) for i in range(60)] + [grn(UoM="GAL")]
    res = MP.preview(LIBRARY["erp_fuel_grn"]["columns"], rows, GRN, LK)
    assert res["ok"] and len(res["rows"]) == 50 and res["summary"] == {"rows": 50, "of": 61, "accepted": 50, "rejected": 0, "skipped": 0, "reasons": {}}
    assert res["groups"] == [{"siteCode": "KTW-S01", "metricCode": "DG_DIESEL_L", "metricName": res["groups"][0]["metricName"], "month": "2026-06-01",
                              "period": "Jun 2026", "rows": 50, "value": 5000.0, "unit": "L", "aggregate": "sum"}]
    bad = MP.preview(["Plant"], rows, GRN, LK)
    assert not bad["ok"] and bad["rows"] == []


def test_row_hash_ignores_column_order_and_spacing():
    assert MP.row_hash({"a": "1", "b": " 2"}) == MP.row_hash({"b": "2", "a": 1})
    assert MP.row_hash({"a": "1"}) != MP.row_hash({"a": "2"})


def test_spec_hash_changes_with_the_mapping():
    assert MP.spec_hash(GRN) == MP.spec_hash(MP.normalise(GRN))
    assert MP.spec_hash(GRN) != MP.spec_hash({**GRN, "aggregate": "last"})


def test_every_library_template_reads_its_own_sample():
    for key, lib in LIBRARY.items():
        assert MP.check(lib["spec"]) == [], key
        rows = sample_rows(key, ["KTW-S01"], date(2026, 6, 1))
        if key == "meter_interval":
            rows = [{**r, "meter": "BM7731042"} for r in rows]
        res = MP.preview(list(rows[0]), rows, lib["spec"], LK)
        assert res["ok"] and res["summary"]["accepted"] >= 1 and not res["summary"]["rejected"], (key, res["rows"])
