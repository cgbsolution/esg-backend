"""ESG core flows (F1–F6) — server-side rules, live API (http://127.0.0.1:8021,
override with ESG_API).

Run:  .venv/Scripts/python.exe -m pytest tests/esg/test_core.py -q

Covers: locked periods reject direct writes (423), maker ≠ checker (403),
restatement requester ≠ approver, factor drafter ≠ approver, reproducibility
right after a run, logged unit conversion (MWh → kWh), and site scope for
contributors (403 on another site's task).

Re-runnable against the shared demo DB: writes go to Unit 16, June 2026 (an
open month nobody demos), the restatement request made here is rejected
again, and the factor-set draft made here is discarded again (never published).
"""

from __future__ import annotations

import os
import time

import httpx
import pytest

BASE = os.environ.get("ESG_API", "http://127.0.0.1:8021")
PW = "demo123"
LEAD = "sustainability.lead@kaveri.demo"
ADMIN = "esg.admin@kaveri.demo"
MAKER = "contributor.s01@kaveri.demo"
MAKER2 = "contributor.s02@kaveri.demo"
CHECKER16 = "checker.s16@kaveri.demo"
OPEN_MONTH = "2026-06"
LOCKED_MONTH = "2026-03"
PYTEST_DRAFT = "pytest: drafter-not-approver check (never published)"


@pytest.fixture(scope="module")
def c():
    with httpx.Client(base_url=BASE, timeout=300) as cl:
        yield cl


_tokens: dict[str, dict] = {}


def auth(c: httpx.Client, email: str) -> dict:
    if email not in _tokens:
        for i in range(5):
            try:
                r = c.post("/api/auth/login", json={"email": email, "password": PW})
                if r.status_code == 200:
                    _tokens[email] = {"Authorization": f"Bearer {r.json()['access_token']}"}
                    break
            except httpx.TransportError:
                pass
            time.sleep(3)
        assert email in _tokens, f"login failed for {email}"
    return _tokens[email]


def get(c, who, path, **kw):
    return c.get(f"/api/esg{path}", headers=auth(c, who), **kw)


def post(c, who, path, **kw):
    return c.post(f"/api/esg{path}", headers=auth(c, who), **kw)


def site(c, code: str) -> dict:
    r = get(c, LEAD, "/sites")
    assert r.status_code == 200
    return next(s for s in r.json() if s["code"] == code)


def test_locked_period_rejects_direct_writes(c):
    periods = get(c, LEAD, "/periods").json()
    assert next(p for p in periods if p["month"].startswith(LOCKED_MONTH))["status"] in ("LOCKED", "RESTATED")
    s = site(c, "KTW-S01")
    r = post(c, LEAD, "/records", json={"plantId": s["id"], "month": LOCKED_MONTH, "metricCode": "ELEC_GRID_KWH", "value": 1, "unit": "kWh"})
    assert r.status_code == 423, r.text
    assert "restatement" in r.text.lower()
    # the ledger row itself is immutable even in open months — corrections are new versions
    rec = get(c, LEAD, f"/records?month={LOCKED_MONTH}&plantId={s['id']}&metricCode=ELEC_GRID_KWH").json()[0]
    assert c.patch(f"/api/esg/records/{rec['id']}", headers=auth(c, LEAD)).status_code == 423


def test_unit_conversion_is_logged(c):
    s = site(c, "KTW-S16")
    r = post(c, LEAD, "/records", json={"plantId": s["id"], "month": OPEN_MONTH, "metricCode": "ELEC_GRID_KWH", "value": 0.5,
                                         "unit": "MWh", "sourceType": "MANUAL", "comment": "pytest MWh entry"})
    assert r.status_code == 200, r.text
    rec = r.json()
    assert rec["unit"] == "MWh" and rec["value"] == 0.5
    assert rec["normalisedUnit"] == "kWh" and rec["normalisedValue"] == 500
    assert rec["conversionNote"] == "0.5 MWh × 1000 = 500 kWh"
    # an incompatible unit is rejected, never guessed
    bad = post(c, LEAD, "/records", json={"plantId": s["id"], "month": OPEN_MONTH, "metricCode": "ELEC_GRID_KWH", "value": 1, "unit": "kL"})
    assert bad.status_code == 422


def test_maker_cannot_check_own_value(c):
    s = site(c, "KTW-S16")
    w = post(c, LEAD, "/records", json={"plantId": s["id"], "month": OPEN_MONTH, "metricCode": "WASTE_FABRIC_T", "value": 4.4,
                                         "unit": "t", "sourceType": "MANUAL", "comment": "pytest maker≠checker"})
    assert w.status_code == 200, w.text
    q = get(c, LEAD, "/review").json()["items"]
    task = next(i for i in q if i["plantId"] == s["id"] and i["metricCode"] == "WASTE_FABRIC_T" and i["periodMonth"].startswith(OPEN_MONTH))
    assert task["ownSubmission"] is True and task["currentRecordId"] == w.json()["id"]
    r = post(c, LEAD, f"/review/{task['id']}/approve", json={})
    assert r.status_code == 403, r.text
    assert "maker" in r.text
    # returning your own value is refused too
    assert post(c, LEAD, f"/review/{task['id']}/return", json={"comment": "self"}).status_code == 403
    # a different checker (the site's plant checker) can decide it
    ok = post(c, CHECKER16, f"/review/{task['id']}/return", json={"comment": "pytest: re-enter from the register"})
    assert ok.status_code == 200, ok.text
    # a contributor (maker role) has no checker permission at all
    mt = get(c, MAKER, f"/tasks?month={OPEN_MONTH}").json()["items"][0]
    assert post(c, MAKER, f"/review/{mt['id']}/approve", json={}).status_code == 403


def test_return_needs_a_comment(c):
    q = get(c, CHECKER16, "/review").json()["items"]
    if not q:
        pytest.skip("nothing waiting for checker.s16")
    r = post(c, CHECKER16, f"/review/{q[0]['id']}/return", json={"comment": "   "})
    assert r.status_code == 422


def test_restatement_requester_is_not_approver(c):
    s = site(c, "KTW-S16")
    rec = get(c, LEAD, f"/records?month={LOCKED_MONTH}&plantId={s['id']}&metricCode=ELEC_GRID_KWH").json()[0]
    me = get(c, LEAD, "/me").json()["user"]
    admin = get(c, ADMIN, "/me").json()["user"]
    base = {"recordId": rec["id"], "newValue": rec["value"] + 1, "newUnit": rec["unit"], "reason": "pytest: requester-not-approver check"}
    # naming yourself as approver is refused
    r = post(c, LEAD, "/restatements", json={**base, "approverId": me["id"]})
    assert r.status_code == 422, r.text
    # short reason refused
    assert post(c, LEAD, "/restatements", json={**base, "reason": "short", "approverId": admin["id"]}).status_code == 422
    # open months are corrected directly, not restated
    open_rec = get(c, LEAD, f"/records?month={OPEN_MONTH}&plantId={s['id']}").json()
    if open_rec:
        assert post(c, LEAD, "/restatements", json={**base, "recordId": open_rec[0]["id"], "approverId": admin["id"]}).status_code == 409
    x = post(c, LEAD, "/restatements", json={**base, "approverId": admin["id"]})
    assert x.status_code == 200, x.text
    rid = x.json()["id"]
    try:
        # the requester cannot approve; nor can anyone who is not the named approver
        assert post(c, LEAD, f"/restatements/{rid}/approve", json={}).status_code == 403
        assert post(c, LEAD, f"/restatements/{rid}/reject", json={}).status_code == 403
        assert post(c, MAKER, f"/restatements/{rid}/approve", json={}).status_code == 403
        approvers = get(c, LEAD, "/restatements/approvers").json()
        assert me["id"] not in {a["id"] for a in approvers}
    finally:
        # leave nothing pending: the named approver rejects it
        assert post(c, ADMIN, f"/restatements/{rid}/reject", json={"note": "pytest clean-up"}).status_code == 200
    assert get(c, LEAD, f"/restatements/{rid}").json()["status"] == "REJECTED"
    assert get(c, LEAD, f"/records/{rec['id']}").json()["record"]["isCurrent"] is True


def test_factor_drafter_is_not_approver(c):
    sets = get(c, ADMIN, "/factors/sets").json()
    admin_id = get(c, ADMIN, "/me").json()["user"]["id"]
    # drafts left by an earlier interrupted run are discarded first
    for old in [s for s in sets if s["status"] == "DRAFT" and s["name"] == PYTEST_DRAFT]:
        c.delete(f"/api/esg/factors/sets/{old['id']}", headers=auth(c, ADMIN))
    base = next(s for s in sets if s["status"] == "PUBLISHED" and s["effectiveTo"] is None)
    r = post(c, ADMIN, "/factors/sets", json={"baseSetId": base["id"], "name": PYTEST_DRAFT, "effectiveFrom": "2026-10-01",
                                              "changes": [{"factorCode": "LPG", "value": 2.95, "citation": "pytest"}]})
    assert r.status_code == 200, r.text
    draft_id = r.json()["id"]
    try:
        d = get(c, ADMIN, f"/factors/sets/{draft_id}").json()
        assert d["status"] == "DRAFT" and d["publishedById"] == admin_id
        assert next(f for f in d["factors"] if f["factorCode"] == "LPG")["changed"] is True
        r = post(c, ADMIN, f"/factors/sets/{draft_id}/approve")
        assert r.status_code == 403, r.text
        assert "drafted" in r.text
        # the lead cannot draft (no ESG.FACTOR_MANAGE); the contributor cannot approve
        assert post(c, LEAD, "/factors/sets", json={"baseSetId": base["id"], "name": "x" * 5, "effectiveFrom": "2026-10-01",
                                                    "changes": [{"factorCode": "LPG", "value": 3}]}).status_code == 403
        assert post(c, MAKER, f"/factors/sets/{draft_id}/approve").status_code == 403
        # unknown factor codes are rejected
        assert post(c, ADMIN, "/factors/sets", json={"baseSetId": base["id"], "name": "bad code", "effectiveFrom": "2026-10-01",
                                                     "changes": [{"factorCode": "NOT_A_FACTOR", "value": 1}]}).status_code == 422
        # published sets can never be discarded
        assert c.delete(f"/api/esg/factors/sets/{base['id']}", headers=auth(c, ADMIN)).status_code == 409
    finally:
        assert c.delete(f"/api/esg/factors/sets/{draft_id}", headers=auth(c, ADMIN)).status_code == 200
    assert all(s["id"] != draft_id for s in get(c, ADMIN, "/factors/sets").json())


def test_reproducibility_right_after_a_run(c):
    r = post(c, LEAD, "/calc/run", json={"fys": ["FY 2025-26"]})
    assert r.status_code == 200, r.text
    run = r.json()
    assert len(run["inputsHash"]) == 64 and len(run["outputsHash"]) == 64
    v = post(c, LEAD, f"/calc/runs/{run['runId']}/verify")
    assert v.status_code == 200, v.text
    body = v.json()
    assert body["reproducible"] is True, body
    assert body["recomputed"]["outputsHash"] == run["outputsHash"]


def test_contributor_cannot_see_another_sites_task(c):
    other = get(c, MAKER2, f"/tasks?month={OPEN_MONTH}").json()["items"][0]
    r = get(c, MAKER, f"/tasks/{other['id']}")
    assert r.status_code == 403, r.text
    # nor upload evidence or submit to it
    assert post(c, MAKER, f"/tasks/{other['id']}/submit", json={"value": 1, "unit": other["unit"]}).status_code == 403
    # and the inbox only lists the caller's own items
    mine = get(c, MAKER, "/tasks").json()["items"]
    me = get(c, MAKER, "/me").json()["user"]
    assert mine and all(t["assigneeId"] == me["id"] for t in mine)

