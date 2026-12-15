"""Bill reading without a database: Indian numbers and dates, the month split, the checks,
PII masking, and the offline reader against the golden set (tests/fixtures/bills)."""

from __future__ import annotations

import asyncio
from datetime import date

import pytest

from app.esg.intake import checks as C
from app.esg.intake.doctypes import DOC_TYPES, targets
from app.esg.intake.parse import clean_digits, norm_ref, same, to_date, to_number
from app.esg.intake.reader import mask, tidy_field


@pytest.mark.parametrize("raw,want", [("3,18,240", 318240), ("1,23,45,678.50", 12345678.5), ("26,57,304.00", 2657304), ("0.95", 0.95),
                                      ("Rs. 4,820", 4820), ("3 18 240", None), ("l,234", None), ("", None), ("n/a", None)])
def test_indian_numbers(raw, want):
    assert to_number(raw) == want


@pytest.mark.parametrize("raw,want", [("16-04-2026", date(2026, 4, 16)), ("16/04/2026", date(2026, 4, 16)), ("16.04.26", date(2026, 4, 16)),
                                      ("16 Apr 2026", date(2026, 4, 16)), ("16-APR-2026", date(2026, 4, 16)), ("2026-04-16", date(2026, 4, 16)),
                                      ("15-06-2O26", None), ("31-02-2026", None)])
def test_dates_in_the_ways_bills_print_them(raw, want):
    assert to_date(raw) == want


def test_scanning_slips_are_repaired_and_reported():
    """The parsers never guess; the reader repairs a slip on purpose and marks the field uncertain."""
    fixed, repaired = clean_digits("2O26")
    assert (fixed, repaired) == ("2026", True)
    assert to_date(clean_digits("15-06-2O26")[0]) == date(2026, 6, 15)
    assert to_number(clean_digits("l,234")[0]) == 1234 and to_number(clean_digits("3 18 240")[0]) == 318240
    assert clean_digits("2026") == ("2026", False)
    assert norm_ref("htb-58213") == norm_ref("HTB 58213") == "HTB58213"
    assert same("number", 318240.0, 318241) and not same("number", 318240, 330150)


def test_a_bill_across_two_months_is_shared_by_days():
    parts = C.split_by_month(date(2026, 4, 16), date(2026, 5, 15), 318240)
    assert [(p.month, p.days, p.month_days, p.value) for p in parts] == [(date(2026, 4, 1), 15, 30, 159120.0), (date(2026, 5, 1), 15, 31, 159120.0)]
    may = C.split_by_month(date(2026, 5, 16), date(2026, 6, 15), 330150)
    assert [p.days for p in may] == [16, 15] and sum(p.value for p in may) == 330150
    odd = C.split_by_month(date(2026, 1, 1), date(2026, 3, 1), 100)  # rounding goes to the last month
    assert round(sum(p.value for p in odd), 3) == 100 and len(odd) == 3
    assert C.coverage([(date(2026, 4, 16), date(2026, 5, 15)), (date(2026, 5, 16), date(2026, 6, 15))], date(2026, 5, 1)) == (31, 0)
    assert C.coverage([(date(2026, 5, 1), date(2026, 5, 20)), (date(2026, 5, 10), date(2026, 5, 31))], date(2026, 5, 1)) == (31, 11)
    with pytest.raises(ValueError):
        C.split_by_month(date(2026, 5, 2), date(2026, 5, 1), 1)


def test_period_and_tariff_checks():
    assert [c["code"] for c in C.period_checks(None, date(2026, 5, 1))] == ["PERIOD_READ"]
    assert C.period_checks(date(2026, 5, 2), date(2026, 5, 1))[0]["level"] == C.BLOCK
    long = C.period_checks(date(2026, 3, 1), date(2026, 5, 15))
    assert any(c["code"] == "PERIOD_LENGTH" and c["level"] == C.BLOCK for c in long)
    assert all(c["level"] == C.OK for c in C.period_checks(date(2026, 4, 1), date(2026, 5, 31)))  # bi-monthly: 61 days is fine
    assert C.tariff_check(318240, 8.35, 2657304)["level"] == C.OK
    off = C.tariff_check(31824, 8.35, 2657304)  # a digit dropped from the units
    assert off["level"] == C.WARN and "Check the units" in off["message"]
    assert C.tariff_check(318240, None, 2657304) is None


def test_targets_per_document_type():
    f = lambda **kv: {k: {"value": v, "confidence": 0.97} for k, v in kv.items()}  # noqa: E731
    elec = targets("ELECTRICITY_BILL", f(unitsKwh=318240, periodStart="2026-04-16", periodEnd="2026-05-15"))
    assert [(t.metric_code, t.value, t.unit) for t in elec] == [("ELEC_GRID_KWH", 318240, "kWh")]
    waste = targets("WASTE_MANIFEST", f(quantityKg=2460, wasteDescription="Fabric cuttings", disposalRoute="Recycling", documentDate="2026-05-20"))
    assert sorted((t.metric_code, t.value) for t in waste) == [("WASTE_FABRIC_T", 2.46), ("WASTE_RECYCLED_T", 2.46)]
    assert targets("FUEL_CARD", f(quantityL=210, periodStart="2026-05-01", periodEnd="2026-05-31")) == [] and DOC_TYPES["FUEL_CARD"].note


def test_personal_details_are_masked_and_boxes_kept_on_the_page():
    out = mask({"consumerName": "A Person", "address": "1 Road", "unitsKwh": {"value": 1}, "rows": [{"mobile": "98"}]})
    assert out == {"consumerName": "[masked]", "address": "[masked]", "unitsKwh": {"value": 1}, "rows": [{"mobile": "[masked]"}]}
    t = tidy_field("number", "kWh", {"value": "3,18,240", "confidence": 1.4, "page": 1, "bbox": [0.9, 0.5, 0.3, 0.02]}, 1)
    assert t["value"] == 318240 and t["confidence"] == 1.0 and t["bbox"] == [0.9, 0.5, 0.1, 0.02]
    assert tidy_field("number", "kWh", {"value": None, "confidence": 0.9}, 1) is None
    assert tidy_field("number", "kWh", {"value": 5, "confidence": 0.9, "page": 7, "bbox": [0, 0, 1, 1]}, 2)["bbox"] is None


def test_golden_set_offline(monkeypatch):
    """The offline reader on all 18 synthetic bills: right type, units and period on every electricity bill."""
    from app.esg.ai import client
    from scripts.eval_ocr import TARGET, evaluate

    async def no_record(**_kw):
        return "test"
    monkeypatch.setattr(client, "record", no_record)
    res = asyncio.run(evaluate("mock"))
    assert res["docs"] >= 12 and res["typeOk"] == res["docs"]
    assert res["units"]["ok"] / res["units"]["n"] >= TARGET and res["period"]["ok"] / res["period"]["n"] >= TARGET
    wrong = [(f, m) for f, _, m in res["rows"] if m]
    assert not wrong, wrong
