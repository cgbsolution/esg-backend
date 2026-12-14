"""F11 missions, F13 double materiality, F14 climate — live API tests
(http://127.0.0.1:8021) plus a pure test of the pathway function.

Run (env sourced so the app package imports cleanly):
    .venv/Scripts/python.exe -m pytest tests/esg/test_strategy.py -q

Re-runnable against the shared demo DB: nothing here validates a benefit; the
materiality assessment is left in SCORING (reopened after the approval test)
and the climate target is restored to its starting values.
"""

from __future__ import annotations

import os

import httpx
import pytest

BASE = os.environ.get("ESG_API", "http://127.0.0.1:8021")
PW = "demo123"
LEAD = "sustainability.lead@kaveri.demo"
ADMIN = "esg.admin@kaveri.demo"
EXEC = "cfo@kaveri.demo"
MAKER = "contributor.s01@kaveri.demo"


@pytest.fixture(scope="module")
def c():
    with httpx.Client(base_url=BASE, timeout=180) as cl:
        yield cl


_tok: dict[str, dict] = {}


def auth(c: httpx.Client, email: str) -> dict:
    if email not in _tok:
        r = c.post("/api/auth/login", json={"email": email, "password": PW})
        assert r.status_code == 200, r.text
        _tok[email] = {"Authorization": f"Bearer {r.json()['access_token']}"}
    return _tok[email]


def _objective(c, code: str, who: str = LEAD) -> dict:
    ms = c.get("/api/esg/missions", headers=auth(c, who)).json()
    oid = next(o["id"] for m in ms["missions"] for o in m["objectives"] if o["code"] == code)
    r = c.get(f"/api/esg/missions/objectives/{oid}", headers=auth(c, who))
    assert r.status_code == 200, r.text
    return r.json()


# ── F11 ─────────────────────────────────────────────────────────────────────
def test_missions_9_and_28_objectives(c):
    r = c.get("/api/esg/missions", headers=auth(c, EXEC))
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["summary"]["missions"] == 9
    assert d["summary"]["objectives"] == 28
    assert sum(len(m["objectives"]) for m in d["missions"]) == 28
    for m in d["missions"]:
        assert m["rag"] in ("GREEN", "AMBER", "RED", "NOT_TRACKED")


def test_only_validated_benefits_count(c):
    d = _objective(c, "M2.1")
    assert d["progressBasis"] == "VALIDATED_BENEFITS"
    rows = d["benefits"]
    assert d["hiddenOutOfScope"] == 0
    statuses = {b["status"] for b in rows}
    assert {"VALIDATED", "REJECTED"} <= statuses
    validated = sum(b["recordedRealised"] for b in rows if b["status"] == "VALIDATED")
    claimed = sum(b["claimed"] for b in rows)
    assert d["validatedTotal"] == pytest.approx(validated)
    assert d["claimedTotal"] == pytest.approx(claimed)
    assert d["validatedTotal"] < d["claimedTotal"]
    # pending / rejected never contribute a validated figure
    for b in rows:
        if b["status"] != "VALIDATED":
            assert b["validated"] is None and b["countsTowardProgress"] is False
    # rejected claims carry their reason
    assert d["rejected"] and all(b["rejectionReason"] for b in d["rejected"])
    # progress = validated (same unit) / |target - baseline|
    span = abs(d["targetValue"] - d["baselineValue"])
    assert d["progressPct"] == pytest.approx(round(validated * d["conversionFactor"] / span * 100, 1))


def test_glide_path_runs_baseline_to_target(c):
    d = _objective(c, "M2.1")
    gp = d["glidePath"]
    assert gp[0]["fy"] == d["baselineYear"] and gp[-1]["fy"] == d["targetYear"]
    assert gp[0]["target"] == pytest.approx(d["baselineValue"])
    assert gp[-1]["target"] == pytest.approx(d["targetValue"])
    assert any(g["actual"] is not None for g in gp)


def test_recorder_cannot_validate_own_benefit(c):
    """The contributor who recorded a saving is refused (403), and their own
    view says why."""
    d = _objective(c, "M2.1")
    pend = [b for b in d["benefits"] if b["status"] == "PENDING_VALIDATION"]
    if not pend:
        pytest.skip("no pending benefit left on M2.1 (re-seed restores them)")
    b = pend[0]
    email = f"contributor.{b['siteCode'][-3:].lower()}@kaveri.demo"  # the seed's project owner for that unit
    r = c.post(f"/api/esg/benefits/{b['benefitId']}/validate", headers=auth(c, email), json={"accept": True, "realizedValue": 10})
    assert r.status_code == 403, r.text
    # the recorder's own view shows the separation-of-duties blocker
    mine = _objective(c, "M2.1", email)
    row = next(x for x in mine["benefits"] if x["benefitId"] == b["benefitId"])
    assert any("recorded it" in m for m in row["validationBlockers"])
    # and status is unchanged
    again = _objective(c, "M2.1")
    assert next(x for x in again["benefits"] if x["benefitId"] == b["benefitId"])["status"] == "PENDING_VALIDATION"


def test_rejected_benefit_cannot_be_validated(c):
    d = _objective(c, "M2.1")
    rej = d["rejected"][0]
    r = c.post(f"/api/esg/benefits/{rej['benefitId']}/validate", headers=auth(c, LEAD), json={"accept": True, "realizedValue": 1})
    assert r.status_code == 403 and "rejected" in r.text.lower()


# ── F13 ─────────────────────────────────────────────────────────────────────
def test_survey_invalid_token_404(c):
    assert c.get("/api/esg/portal/survey/not-a-real-token").status_code == 404
    r = c.post("/api/esg/portal/survey/not-a-real-token", json={"stakeholderGroup": "Investors", "ratings": {"GHG": 5}})
    assert r.status_code == 404


def test_survey_public_get_and_validation(c):
    r = c.get("/api/esg/portal/survey/demo-survey-external")  # no Authorization header
    assert r.status_code == 200, r.text
    s = r.json()
    assert s["audience"] == "EXTERNAL" and len(s["topics"]) >= 10
    codes = [t["code"] for t in s["topics"]]
    # wrong group for the audience
    bad = c.post("/api/esg/portal/survey/demo-survey-external", json={"stakeholderGroup": "Employees", "ratings": {k: 3 for k in codes}})
    assert bad.status_code == 422
    # missing ratings
    part = c.post("/api/esg/portal/survey/demo-survey-external", json={"stakeholderGroup": "Investors", "ratings": {codes[0]: 3}})
    assert part.status_code == 422
    # out-of-range rating
    rng = c.post("/api/esg/portal/survey/demo-survey-external", json={"stakeholderGroup": "Investors", "ratings": {**{k: 3 for k in codes}, codes[0]: 9}})
    assert rng.status_code == 422


def test_materiality_needs_strategy_permission(c):
    assert c.get("/api/esg/materiality", headers=auth(c, MAKER)).status_code == 403


def _assessment(c, who=LEAD) -> dict:
    r = c.get("/api/esg/materiality", headers=auth(c, who))
    assert r.status_code == 200, r.text
    return r.json()


def test_score_is_mean_by_audience(c):
    d = _assessment(c)
    a = d["assessment"]
    if a["status"] == "APPROVED":
        assert c.post(f"/api/esg/materiality/{a['id']}/reopen", headers=auth(c, ADMIN)).status_code == 200
    r = c.post(f"/api/esg/materiality/{a['id']}/score", headers=auth(c, LEAD))
    assert r.status_code == 200, r.text
    d = _assessment(c)
    t = d["assessment"]["impactThreshold"]
    for s in d["scores"]:
        assert s["impact"] == s["computedImpact"] and s["financial"] == s["computedFinancial"]
        assert s["material"] == ((s["impact"] or 0) >= t or (s["financial"] or 0) >= d["assessment"]["financialThreshold"])
        assert s["impactN"] > 0 and s["financialN"] > 0


def test_approve_requires_different_user_and_feeds_p4(c):
    d = _assessment(c)
    a = d["assessment"]
    if a["status"] == "APPROVED":
        assert c.post(f"/api/esg/materiality/{a['id']}/reopen", headers=auth(c, ADMIN)).status_code == 200
    # lead adjusts a topic (reason required), so the lead is the last scorer
    code = d["scores"][0]["code"] if d.get("scores") else None
    if code is None:
        assert c.post(f"/api/esg/materiality/{a['id']}/score", headers=auth(c, LEAD)).status_code == 200
        code = _assessment(c)["scores"][0]["code"]
    no_reason = c.patch(f"/api/esg/materiality/{a['id']}/scores", headers=auth(c, LEAD), json={"topicCode": code, "impact": 4.5, "reason": ""})
    assert no_reason.status_code == 422
    adj = c.patch(f"/api/esg/materiality/{a['id']}/scores", headers=auth(c, LEAD),
                  json={"topicCode": code, "impact": 4.5, "reason": "pytest: regulator consultation raised this topic"})
    assert adj.status_code == 200, adj.text
    # same person cannot approve
    r = c.post(f"/api/esg/materiality/{a['id']}/approve", headers=auth(c, LEAD))
    assert r.status_code == 403, r.text
    # a different ESG.STRATEGY holder can
    r = c.post(f"/api/esg/materiality/{a['id']}/approve", headers=auth(c, ADMIN))
    assert r.status_code == 200, r.text
    mats = r.json()["materialTopics"]
    assert code in mats
    # NARR.P4 draft lists the material topics
    narr = c.get("/api/esg/narratives", params={"fy": a["fy"]}, headers=auth(c, LEAD)).json()
    p4 = next(n for n in narr if n["slotKey"] == "NARR.P4")
    assert p4["status"] == "DRAFT"
    d2 = _assessment(c)
    for s in d2["materialTopics"]:
        assert s["name"] in p4["text"]
    # approved → scoring is frozen
    assert c.post(f"/api/esg/materiality/{a['id']}/score", headers=auth(c, LEAD)).status_code == 409
    # leave the shared demo in SCORING
    assert c.post(f"/api/esg/materiality/{a['id']}/reopen", headers=auth(c, ADMIN)).status_code == 200


# ── F14 ─────────────────────────────────────────────────────────────────────
def test_pathway_pure_function_deterministic():
    from app.esg.routers.strategy import build_pathway, lever_abatement

    assert lever_abatement(2026, 2028, 300, 2025) == 0
    assert lever_abatement(2026, 2028, 300, 2026) == 100
    assert lever_abatement(2026, 2028, 300, 2027) == 200
    assert lever_abatement(2026, 2028, 300, 2040) == 300
    kw = dict(base_year=2024, base_value=1000.0, near_year=2030, near_pct=42.0, net_zero_year=2045,
              actuals={2024: 1000.0, 2025: 1100.0}, levers=[{"code": "X", "startYear": 2026, "fullYear": 2028, "annual": 300.0}])
    p1, p2 = build_pathway(**kw), build_pathway(**kw)
    assert p1 == p2
    assert p1["bauCagrPct"] == 8.0  # 10 % historical growth is clamped to 8 %
    rows = {r["year"]: r for r in p1["rows"]}
    assert rows[2025]["pathway"] == 1100.0 and not rows[2025]["projected"]
    assert rows[2026]["bau"] == pytest.approx(1100 * 1.08, abs=0.1)
    assert rows[2026]["pathway"] == pytest.approx(1100 * 1.08 - 100, abs=0.1)
    assert rows[2030]["target"] == pytest.approx(580.0)
    assert rows[2045]["target"] == pytest.approx(100.0)  # 90 % cut
    assert p1["nearTerm"]["gap"] == pytest.approx(rows[2030]["pathway"] - 580.0, abs=0.1)


def test_climate_target_edit_changes_gap_and_is_restored(c):
    h = auth(c, LEAD)
    before = c.get("/api/esg/climate/target", headers=h).json()
    assert before == c.get("/api/esg/climate/target", headers=h).json()  # deterministic
    t = before["target"]
    orig = {"nearTermReductionPct": t["nearTermReductionPct"], "netZeroYear": t["netZeroYear"], "baseYear": t["baseYear"], "nearTermYear": t["nearTermYear"]}
    try:
        r = c.put("/api/esg/climate/target", headers=h, json={"nearTermReductionPct": orig["nearTermReductionPct"] + 8})
        assert r.status_code == 200, r.text
        after = c.get("/api/esg/climate/target", headers=h).json()
        assert after["nearTerm"]["target"] < before["nearTerm"]["target"]
        assert after["nearTerm"]["gap"] == pytest.approx(before["nearTerm"]["gap"] + (before["nearTerm"]["target"] - after["nearTerm"]["target"]), abs=0.2)
        assert c.put("/api/esg/climate/target", headers=h, json={"netZeroYear": 2029}).status_code == 422
        assert c.put("/api/esg/climate/target", headers=auth(c, EXEC), json={"nearTermReductionPct": 10}).status_code == 403
    finally:
        assert c.put("/api/esg/climate/target", headers=h, json=orig).status_code == 200
    lv = before["levers"][0]
    assert c.put(f"/api/esg/climate/levers/{lv['id']}", headers=h, json={"startYear": 2030, "fullYear": 2028}).status_code == 422


def test_climate_risk_is_exposure_times_vulnerability(c):
    r = c.get("/api/esg/climate/risk", params={"scenario": "SSP5-8.5"}, headers=auth(c, LEAD))
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["scenario"] == "SSP5-8.5" and d["sites"]
    prev = None
    for s in d["sites"]:
        for h in s["hazards"].values():
            assert h["risk"] == pytest.approx(round(h["exposure"] * h["vulnerability"], 2))
        if prev is not None:
            assert s["totalRisk"] <= prev
        prev = s["totalRisk"]
