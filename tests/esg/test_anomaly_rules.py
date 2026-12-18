"""The anomaly rules on fixed fixtures: no database, same answer every time."""

from __future__ import annotations

from dataclasses import replace
from datetime import date

import pytest

from app.esg.models_quality import ANY, EsgQualityRule
from app.esg.quality.anomaly import (
    BLOCK,
    DEFAULTS,
    PER_THOUSAND,
    RULES,
    WARN,
    Entry,
    Evidence,
    Thresholds,
    evaluate,
    robust_z,
    worst,
)
from app.esg.quality.service import effective

MAY = date(2026, 5, 1)


def months_before(m: date, n: int) -> list[date]:
    out = []
    y, mo = m.year, m.month
    for _ in range(n):
        mo -= 1
        if mo == 0:
            y, mo = y - 1, 12
        out.append(date(y, mo, 1))
    return out


# 12 months of a grid meter around 3.74 lakh kWh, a little noisy
GRID = dict(zip(months_before(MAY, 12), [374210, 368900, 381200, 377400, 359800, 371000, 383900, 376100, 369500, 380200, 372600, 375800]))


def grid(value: float, **kw) -> Entry:
    base = dict(metric_code="ELEC_GRID_KWH", metric_name="Grid electricity", month=MAY, value=value, canonical_unit="kWh",
                entered_unit="kWh", evidence_required=True, site_type="MANUFACTURING", history=dict(GRID),
                evidence=[Evidence("a" * 64)])
    base.update(kw)
    return Entry(**base)


def codes(found) -> set[str]:
    return {f.rule for f in found}


def test_a_normal_month_is_clean():
    assert evaluate(grid(376000)) == []


def test_mwh_keyed_as_kwh_blocks_and_offers_times_1000():
    found = evaluate(grid(382.4))
    oom = next(f for f in found if f.rule == "ORDER_OF_MAGNITUDE")
    assert oom.severity == BLOCK and worst(found) == BLOCK
    assert oom.suggestion["factor"] == 1000 and oom.suggestion["value"] == pytest.approx(382400)
    assert oom.explanation.startswith("382.4 kWh is 99.9% below this site's 12-month median (3,75,005 kWh).")
    assert "MWh entered as kWh?" in oom.explanation and "3,82,400 kWh" in oom.explanation


def test_a_ten_times_spike_blocks_without_a_unit_fix():
    found = evaluate(grid(3750050))  # exactly 10× the median (3,75,005)
    oom = next(f for f in found if f.rule == "ORDER_OF_MAGNITUDE")
    assert oom.severity == BLOCK and oom.suggestion is None and "10 times" in oom.explanation
    assert {"MOM_SPIKE", "YOY_SAME_MONTH", "ZSCORE_HISTORY"} <= codes(found)


def test_kwh_keyed_as_mwh_offers_divide_by_1000():
    oom = next(f for f in evaluate(grid(376_000_000)) if f.rule == "ORDER_OF_MAGNITUDE")
    assert oom.suggestion["factor"] == 0.001 and oom.suggestion["value"] == pytest.approx(376000)


def test_zero_where_the_site_always_reports_blocks():
    hist = dict(zip(months_before(MAY, 6), [182, 190, 176, 201, 185, 179]))
    e = Entry(metric_code="DG_RUN_HOURS", metric_name="DG set run-hours", month=MAY, value=0, canonical_unit="h", entered_unit="h", history=hist)
    found = evaluate(e)
    z = next(f for f in found if f.rule == "ZERO_WHERE_HISTORY")
    assert z.severity == BLOCK and "median over the last 6 months is 183.5 h" in z.explanation


def test_a_month_without_injuries_is_not_a_missed_reading():
    """Zero recordable injuries after months with some is good news, not a meter left unread."""
    hist = dict(zip(months_before(MAY, 6), [1, 2, 1, 0, 1, 1]))
    e = Entry(metric_code="RECORDABLE_COUNT", metric_name="Recordable injuries", month=MAY, value=0, canonical_unit="count", entered_unit="count",
              is_count=True, event_count=True, history=hist)
    assert "ZERO_WHERE_HISTORY" not in codes(evaluate(e))
    hours = Entry(metric_code="MANHOURS_H", metric_name="Man-hours worked", month=MAY, value=0, canonical_unit="h", entered_unit="h",
                  history=dict(zip(months_before(MAY, 6), [9e4] * 6)))
    assert "ZERO_WHERE_HISTORY" in codes(evaluate(hours))  # no hours worked at all still needs a look


def test_negative_and_physical_bounds_block():
    assert codes(evaluate(grid(-5))) >= {"NEGATIVE"}
    hours = Entry(metric_code="DG_RUN_HOURS", metric_name="DG set run-hours", month=MAY, value=745, canonical_unit="h", entered_unit="h")
    assert [f.rule for f in evaluate(hours)] == ["PHYSICAL_BOUND"]  # May has 744 hours
    pct = Entry(metric_code="RENEWABLE_SHARE", metric_name="Renewable share", month=MAY, value=104, canonical_unit="%", entered_unit="%")
    assert codes(evaluate(pct)) == {"PHYSICAL_BOUND"}
    heads = Entry(metric_code="LTI_COUNT", metric_name="Lost-time injuries", month=MAY, value=2.5, canonical_unit="count", entered_unit="count", is_count=True)
    assert codes(evaluate(heads)) == {"PHYSICAL_BOUND"}


def test_month_and_year_changes_warn():
    e = grid(376000 * 1.45)
    found = evaluate(e)
    assert {"MOM_SPIKE", "YOY_SAME_MONTH"} <= codes(found) and all(f.severity == WARN for f in found if f.rule != "ORDER_OF_MAGNITUDE")
    mom = next(f for f in found if f.rule == "MOM_SPIKE")
    assert mom.explanation.startswith("Up ") and "on last month (3,74,210 kWh)" in mom.explanation


def test_a_tight_history_does_not_raise_small_differences():
    """Robust z on a tight cluster is huge for a 5% move; the 20% floor keeps it quiet."""
    flat = {m: 100.0 + (i % 2) * 0.5 for i, m in enumerate(months_before(MAY, 12))}
    assert robust_z(105, list(flat.values())) > 3.5
    assert "ZSCORE_HISTORY" not in codes(evaluate(grid(105, history=flat)))
    assert "ZSCORE_HISTORY" in codes(evaluate(grid(130, history=flat)))


def test_peer_sites_per_thousand_pieces():
    peers = [0.62, 0.65, 0.61, 0.66, 0.64, 0.63]
    e = grid(376000, peers=peers, own_per_unit=1.9, peer_basis=PER_THOUSAND)
    p = next(f for f in evaluate(e) if f.rule == "PEER_SITE_OUTLIER")
    assert p.severity == WARN and "kWh per 1,000 pieces" in p.explanation and "6 similar manufacturing sites" in p.explanation
    assert "PEER_SITE_OUTLIER" not in codes(evaluate(replace(e, own_per_unit=0.67)))
    assert "PEER_SITE_OUTLIER" not in codes(evaluate(replace(e, peers=peers[:3])))  # too few to compare


def test_evidence_rules():
    assert codes(evaluate(grid(376000, evidence=[]))) == {"EVIDENCE_MISSING"}
    dup = evaluate(grid(376000, evidence_elsewhere={"a" * 64: "Grid electricity at Unit 02, Apr 2026", "bill 42": "elsewhere"}))
    assert [f.rule for f in dup] == ["DUPLICATE_EVIDENCE"] and dup[0].severity == BLOCK
    assert dup[0].explanation == "The same file is already attached to Grid electricity at Unit 02, Apr 2026."
    only_bill = evaluate(grid(376000, evidence_elsewhere={"bill 42": "Grid electricity at Unit 03, Apr 2026"}))
    assert "same bill number" in only_bill[0].explanation
    assert codes(evaluate(grid(376000, evidence=[], evidence_required=False))) == set()


def test_unit_mismatch_blocks():
    assert codes(evaluate(grid(376000, entered_unit="kL", unit_family_ok=False))) == {"UNIT_MISMATCH"}


def test_bill_reading_rules_only_for_read_bills():
    fields = {"unitsKwh": {"value": 376000, "confidence": 0.62, "corrected": False}, "billNo": {"value": "B1", "confidence": 0.97}}
    assert codes(evaluate(grid(376000, ocr_fields=fields))) == set()  # typed in: no reading to check
    found = evaluate(grid(376000, ocr=True, ocr_fields=fields))
    assert codes(found) == {"OCR_LOW_CONFIDENCE"} and "Units (kWh)" in found[0].explanation
    assert "unitsKwh" not in found[0].explanation  # the field's name as printed on the bill, not its key
    fields["unitsKwh"]["corrected"] = True
    assert codes(evaluate(grid(376000, ocr=True, ocr_fields=fields))) == set()
    found = evaluate(grid(380000, ocr=True, ocr_fields={"unitsKwh": {"value": 376000, "confidence": 0.97}}))
    mm = next(f for f in found if f.rule == "EVIDENCE_VALUE_MISMATCH")
    assert mm.severity == BLOCK and "the bill says 3,76,000 kWh (1.1% apart)" in mm.explanation
    assert codes(evaluate(grid(376500, ocr=True, ocr_fields={"unitsKwh": {"value": 376000, "confidence": 0.97}}))) == set()


def test_same_input_same_findings():
    e = grid(382.4, peers=[0.62, 0.65, 0.61, 0.66], own_per_unit=0.001, peer_basis=PER_THOUSAND, evidence=[])
    runs = [[f.as_dict() for f in evaluate(e)] for _ in range(5)]
    assert all(r == runs[0] for r in runs) and len(runs[0]) >= 5
    assert DEFAULTS.version() == Thresholds(dict(DEFAULTS.values)).version()


def test_thresholds_change_the_answer_and_the_version():
    looser = Thresholds({**DEFAULTS.values, "MOM_SPIKE": (True, WARN, 60.0)})
    e = grid(376000 * 1.45)
    assert "MOM_SPIKE" in codes(evaluate(e)) and "MOM_SPIKE" not in codes(evaluate(e, looser))
    assert looser.version() != DEFAULTS.version()
    off = Thresholds({**DEFAULTS.values, "ORDER_OF_MAGNITUDE": (False, BLOCK, 10.0)})
    assert "ORDER_OF_MAGNITUDE" not in codes(evaluate(grid(382.4), off))


def test_most_specific_threshold_wins():
    def row(metric, site, t):
        return EsgQualityRule(partition="X", ruleCode="MOM_SPIKE", metricCode=metric, siteType=site, enabled=True, severity=WARN, threshold=t)
    rows = [row("ELEC_GRID_KWH", "MANUFACTURING", 80.0), row(ANY, ANY, 50.0), row("ELEC_GRID_KWH", ANY, 70.0), row(ANY, "MANUFACTURING", 60.0)]
    assert effective(rows, "ELEC_GRID_KWH", "MANUFACTURING").get("MOM_SPIKE")[2] == 80.0
    assert effective(rows, "ELEC_GRID_KWH", "OFFICE").get("MOM_SPIKE")[2] == 70.0
    assert effective(rows, "WATER_MUNICIPAL_KL", "MANUFACTURING").get("MOM_SPIKE")[2] == 60.0
    assert effective(rows, "WATER_MUNICIPAL_KL", "OFFICE").get("MOM_SPIKE")[2] == 50.0
    assert effective([], "WATER_MUNICIPAL_KL", "OFFICE").get("MOM_SPIKE") == DEFAULTS.get("MOM_SPIKE")


def test_every_rule_in_the_brief_exists():
    assert set(RULES) == {"ZERO_WHERE_HISTORY", "NEGATIVE", "PHYSICAL_BOUND", "MOM_SPIKE", "YOY_SAME_MONTH", "ZSCORE_HISTORY",
                          "PEER_SITE_OUTLIER", "ORDER_OF_MAGNITUDE", "UNIT_MISMATCH", "DUPLICATE_EVIDENCE", "EVIDENCE_MISSING",
                          "OCR_LOW_CONFIDENCE", "EVIDENCE_VALUE_MISMATCH"}
    assert {c for c, r in RULES.items() if r.severity == BLOCK} == {
        "ZERO_WHERE_HISTORY", "NEGATIVE", "PHYSICAL_BOUND", "ORDER_OF_MAGNITUDE", "UNIT_MISMATCH", "DUPLICATE_EVIDENCE", "EVIDENCE_VALUE_MISMATCH"}
