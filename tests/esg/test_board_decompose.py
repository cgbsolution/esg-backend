"""WS5 decomposition and headline, pure: the effects add up to the change, the headline is written from
the facts only, and a reworded headline with a number that is not one of the facts' is rejected."""

from __future__ import annotations

import random

import pytest

from app.esg.board import narrative as N
from app.esg.board.decompose import DecompositionError, by_site, by_turnover


def _sum(effects: dict) -> float:
    return sum(v for v in effects.values() if v is not None)


def test_turnover_split_of_the_seed_year_adds_up_within_a_hundredth_of_a_percent():
    # Scope 1+2 and turnover (₹ crore) of the KTW seed, FY 2024-25 → FY 2025-26
    d = by_turnover(53252.00364, 55156.068838, 5239.2, 5732.39)
    assert d["changePct"] == 3.6 and d["intensityChangePct"] == -5.3
    e = d["effects"]
    assert e["activity"] > 0 > e["intensity"] and e["mix"] is None and e["other"] is None
    assert abs(_sum(e) - d["change"]) <= abs(d["change"]) * 0.0001
    assert abs(d["residual"]) < 1e-6
    assert round(e["activity"] + e["intensity"], 3) == d["change"] == round(55156.068838 - 53252.00364, 3)


def test_site_split_has_activity_mix_and_intensity_and_puts_the_rest_in_other():
    sites = {"A": (100.0, 120.0, 1000.0, 1300.0), "B": (300.0, 280.0, 1500.0, 1400.0), "W": (5.0, 9.0, 0.0, 0.0), "N": (0.0, 7.0, 0.0, 50.0)}
    company0, company1 = 410.0, 420.0  # the company holds 5 (before) and 4 (after) that no site carries
    d = by_site(sites, company0, company1)
    assert d["sites"] == {"inBoth": 2, "other": ["N", "W"]}
    e = d["effects"]
    assert set(e) == {"activity", "mix", "intensity", "other"}
    assert e["activity"] > 0  # more pieces in all
    assert e["mix"] < 0  # production moved to A, whose pieces are cleaner than B's
    assert round(_sum(e), 3) == d["change"] == 10.0
    # what the two sites did not carry: (420 − 400) − (410 − 400); the sites themselves did not move in all
    assert abs(e["other"] - 10.0) <= 0.002 and abs(e["activity"] + e["mix"] + e["intensity"]) <= 0.002


def test_effects_always_add_up_to_the_rounded_change():
    rng = random.Random(7)
    for _ in range(300):
        k0, k1 = rng.uniform(1, 1e6), rng.uniform(1, 1e6)
        a0, a1 = rng.uniform(1, 1e5), rng.uniform(1, 1e5)
        d = by_turnover(k0, k1, a0, a1)
        assert round(_sum(d["effects"]), 3) == d["change"]
        assert abs(d["residual"]) <= abs(d["change"]) * 0.0001 + 1e-6
        sites = {str(i): (rng.uniform(0, 500), rng.uniform(0, 500), rng.uniform(1, 900), rng.uniform(1, 900)) for i in range(rng.randint(1, 8))}
        c0 = sum(v[0] for v in sites.values()) + rng.uniform(0, 50)
        c1 = sum(v[1] for v in sites.values()) + rng.uniform(0, 50)
        s = by_site(sites, c0, c1)
        assert round(_sum(s["effects"]), 3) == s["change"]


def test_no_activity_cannot_be_split():
    with pytest.raises(DecompositionError):
        by_turnover(10, 12, 0, 5)
    with pytest.raises(DecompositionError):
        by_site({"A": (1, 2, 0, 5)}, 1, 2)


def facts() -> dict:
    d = by_turnover(53252.00364, 55156.068838, 5239.2, 5732.39)
    return {"company": "Demo Co", "fy": "FY 2025-26", "compareFy": "FY 2024-25", "basis": "TURNOVER",
            "headline": {"kpi": "Scope 1+2 emissions", "unit": "tCO2e", "before": d["before"], "after": d["after"], "change": d["change"],
                         "changePct": d["changePct"], "intensityChangePct": d["intensityChangePct"], "intensityLabel": "per ₹ crore of turnover",
                         "activityLabel": "turnover", "activityChangePct": d["activityChangePct"],
                         "effects": {k: v for k, v in d["effects"].items() if v is not None}},
            "missions": {"total": 9, "GREEN": 1, "AMBER": 2, "RED": 5, "NOT_TRACKED": 1, "asOf": "FY 2025-26"},
            "close": {"label": "Apr 2026", "completenessPct": 97, "openBlockers": 12}, "assurance": {"openQueries": 3}}


def test_headline_says_absolute_up_and_intensity_down_from_the_facts():
    f = facts()
    text = N.template(f)
    assert text == N.template(f)  # same facts, same words
    assert text.startswith("Scope 1+2 emissions rose 3.6 % to 55,156.1 tCO2e in FY 2025-26, while intensity per ₹ crore of turnover fell 5.3 %.")
    assert "Growth in turnover added 4,875.9 tCO2e and lower intensity removed 2,971.8 tCO2e." in text
    assert "3 assurance queries are open." in text
    ok, unknown, _ = N.check(text, f, template_text=text)  # also checks three to five sentences
    assert ok and unknown == []


def test_a_reworded_headline_with_a_number_not_in_the_facts_is_rejected():
    f = facts()
    tmpl = N.template(f)
    # a rewording that keeps every number passes
    good = N._offline({"facts": f, "draft": tmpl})["text"]
    assert good != tmpl and N.check(good, f, template_text=tmpl)[0]
    # one changed figure
    ok, unknown, reason = N.check(tmpl.replace("4,875.9", "4,900"), f, template_text=tmpl)
    assert not ok and unknown == ["4,900"] and "not in the facts" in reason
    # a forecast nobody gave
    ok, unknown, _ = N.check(tmpl + " Emissions will fall 17 % next year.", f, template_text=tmpl)
    assert not ok and unknown == ["17"]
    # Indian or western grouping of a fact is the same number
    assert N.check(tmpl.replace("55,156.1", "55156.1"), f, template_text=tmpl)[0]
    # too short, or empty
    assert N.check("Scope 1+2 emissions rose 3.6 %.", f, template_text=tmpl)[0] is False
    assert N.check("", f, template_text=tmpl)[0] is False


def test_the_prompt_carries_the_facts_and_the_draft_as_json():
    f = facts()
    import json

    body = json.loads(N.prompt_text(f, "draft"))
    assert body == {"facts": f, "draft": "draft"}
    assert "Every number you write must appear in the facts" in N.POLISH.system and N.POLISH.fast
