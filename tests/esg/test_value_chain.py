"""F10 value chain + F12 chemistry — live API tests (http://127.0.0.1:8021).

Run:  .venv/Scripts/python.exe -m pytest tests/esg/test_value_chain.py -q

Re-runnable against the shared demo DB: each run sends fresh questionnaires to
fixed non-flagged partners (rank 11 / rank 16) and leaves the contradiction
it creates corrected, so DQ.SUPPLIER_CONTRADICTION for that partner ends up
auto-cleared.
"""

from __future__ import annotations

import json
import os

import httpx
import pytest

BASE = os.environ.get("ESG_API", "http://127.0.0.1:8021")
PW = "demo123"
PROC = "procurement.owner@ktw.demo"
LEAD = "sustainability.lead@ktw.demo"
HR = "hr.owner@ktw.demo"
MAKER = "contributor.s01@ktw.demo"

ANSWERS_OK = [
    {"questionCode": "S1S2_TCO2E", "numericValue": 1234.5},
    {"questionCode": "RENEWABLE_PCT", "numericValue": 22},
    {"questionCode": "WATER_KL", "numericValue": 51000},
    {"questionCode": "WASTEWATER_COMPLIANT", "answer": "Yes — four quarterly samples within limits"},
    {"questionCode": "MRSL_CONFORMANCE", "answer": "Yes"},
    {"questionCode": "LTIFR", "numericValue": 0.6},
    {"questionCode": "WOMEN_PCT", "numericValue": 48},
]


@pytest.fixture(scope="module")
def client():
    with httpx.Client(base_url=BASE, timeout=180) as c:
        yield c


_tokens: dict[str, dict] = {}


def auth(c: httpx.Client, email: str) -> dict:
    if email not in _tokens:
        r = c.post("/api/auth/login", json={"email": email, "password": PW})
        assert r.status_code == 200, r.text
        _tokens[email] = {"Authorization": f"Bearer {r.json()['access_token']}"}
    return _tokens[email]


def partners(c, who=PROC) -> list[dict]:
    r = c.get("/api/esg/value-chain/partners", headers=auth(c, who))
    assert r.status_code == 200, r.text
    return r.json()["items"]


def by_rank(items, rank) -> dict:
    return next(p for p in items if p["rank"] == rank and p["side"] == "UPSTREAM")


def send(c, partner_id) -> dict:
    r = c.post(f"/api/esg/value-chain/partners/{partner_id}/questionnaire", headers=auth(c, PROC), json={})
    assert r.status_code == 200, r.text
    return r.json()


# ── ranking + flags ─────────────────────────────────────────────────────────
def test_partners_ranked_and_two_pct_flagged(client):
    items = partners(client)
    shares = [p["sharePct"] for p in items]
    assert shares == sorted(shares, reverse=True)
    assert [p["rank"] for p in items[:5]] == [1, 2, 3, 4, 5]
    for p in items:
        assert p["isTwoPct"] == (p["sharePct"] >= 2.0)
    assert sum(p["isTopTen"] for p in items) == 10
    flagged = [p for p in items if p["isTwoPct"] or p["isTopTen"]]
    # injected defect 8: partner #3 among the flagged contradicts its site audit
    assert flagged[2]["hasContradiction"] is True


def test_value_chain_requires_permission(client):
    r = client.get("/api/esg/value-chain/partners", headers=auth(client, MAKER))
    assert r.status_code == 403
    r = client.get("/api/esg/chemistry/summary", headers=auth(client, PROC))
    assert r.status_code == 403


# ── portal: tokens ──────────────────────────────────────────────────────────
@pytest.mark.parametrize("token", ["nope", "demo-supplier-token-99", "vcq_" + "x" * 43, "a" * 250])
def test_invalid_token_404(client, token):
    assert client.get(f"/api/esg/portal/supplier/{token}").status_code == 404
    assert client.post(f"/api/esg/portal/supplier/{token}/submit", json={"answers": []}).status_code == 404
    r = client.post(f"/api/esg/portal/supplier/{token}/evidence", files={"file": ("a.pdf", b"%PDF-1.4 x", "application/pdf")})
    assert r.status_code == 404


def test_token_shown_once_and_only_hash_stored(client):
    p = by_rank(partners(client), 11)
    q = send(client, p["id"])
    tok = q["token"]
    assert q["portalPath"] == f"/esg-supplier/{tok}"
    assert q["tokenPrefix"] == tok[: len(q["tokenPrefix"])] and len(q["tokenPrefix"]) < len(tok) // 2
    detail = client.get(f"/api/esg/value-chain/partners/{p['id']}", headers=auth(client, PROC)).json()
    assert tok not in json.dumps(detail)
    # re-sending revokes the unanswered link
    q2 = send(client, p["id"])
    assert q["id"] in q2["revokedQuestionnaireIds"]
    assert client.get(f"/api/esg/portal/supplier/{tok}").status_code == 404
    assert client.get(f"/api/esg/portal/supplier/{q2['token']}").status_code == 200


def test_portal_never_leaks_other_partners_or_internal_data(client):
    items = partners(client)
    p = by_rank(items, 11)
    q = send(client, p["id"])
    r = client.get(f"/api/esg/portal/supplier/{q['token']}")
    assert r.status_code == 200
    body = r.json()
    text = json.dumps(body)
    assert body["partnerName"] == p["name"]
    assert set(body) == {"company", "partnerName", "fy", "status", "dueDate", "respondedAt", "editable", "questions", "answers",
                         "previousAnswers", "evidence"}
    for other in items:
        if other["id"] != p["id"]:
            assert other["name"] not in text and other["code"] not in text
    for internal in ("sharePct", "spendInr", "auditFindingSummary", "SA-1", "contradictsAudit", "tokenHash", "partnerId", p["id"],
                     "accessCount", "sentById"):
        assert internal not in text
    codes = {x["code"] for x in body["questions"]}
    assert {"S1S2_TCO2E", "RENEWABLE_PCT", "WATER_KL", "WASTEWATER_COMPLIANT", "MRSL_CONFORMANCE", "LTIFR", "WOMEN_PCT"} <= codes
    assert all(x["unit"] for x in body["questions"] if x["kind"] != "yesno")
    # access counted
    client.get(f"/api/esg/portal/supplier/{q['token']}")
    det = client.get(f"/api/esg/value-chain/partners/{p['id']}", headers=auth(client, PROC)).json()
    assert next(x for x in det["questionnaires"] if x["id"] == q["id"])["accessCount"] >= 2


def test_portal_submit_with_evidence(client):
    """Submitting checks the answers and leaves the partner's figures alone. Review and what it
    applies are tested in test_supplier_portal (rolled back), because accepting a figure for an
    issued year asks for a restatement and this suite runs against a shared database."""
    p = by_rank(partners(client), 11)
    before = client.get(f"/api/esg/value-chain/partners/{p['id']}", headers=auth(client, PROC)).json()["partner"]["supplierScope3Tco2e"]
    q = send(client, p["id"])
    tok = q["token"]
    r = client.post(f"/api/esg/portal/supplier/{tok}/evidence", data={"questionCode": "WASTEWATER_COMPLIANT"},
                    files={"file": ("ww-report.pdf", b"%PDF-1.4\n% synthetic wastewater report\n%%EOF", "application/pdf")})
    assert r.status_code == 200, r.text
    ev = r.json()["id"]
    # missing required answers rejected
    r = client.post(f"/api/esg/portal/supplier/{tok}/submit", json={"answers": ANSWERS_OK[:2]})
    assert r.status_code == 422
    # evidence from another questionnaire refused
    answers = [dict(a) for a in ANSWERS_OK]
    answers[3]["evidenceId"] = "not-mine"
    assert client.post(f"/api/esg/portal/supplier/{tok}/submit", json={"answers": answers}).status_code == 422
    answers[3]["evidenceId"] = ev
    r = client.post(f"/api/esg/portal/supplier/{tok}/submit", json={"answers": answers, "respondentName": "Test Respondent"})
    assert r.status_code == 200, r.text
    det = client.get(f"/api/esg/value-chain/partners/{p['id']}", headers=auth(client, PROC)).json()
    qd = next(x for x in det["questionnaires"] if x["id"] == q["id"])
    assert qd["status"] == "RESPONDED"
    ww = next(a for a in qd["answers"] if a["questionCode"] == "WASTEWATER_COMPLIANT")
    assert ww["evidence"]["id"] == ev and ww["contradictsAudit"] is False  # this partner's audit conforms
    assert {a["reviewStatus"] for a in qd["answers"]} == {"PENDING"}
    assert det["partner"]["supplierScope3Tco2e"] == before, "nothing a supplier sends is used before review"
    # until review the supplier may still correct and resubmit
    assert client.get(f"/api/esg/portal/supplier/{tok}").json()["editable"] is True


def test_contradiction_detection_and_dq(client):
    items = partners(client)
    p = by_rank(items, 16)  # rank-16 partner's site audit carries a Wastewater NC
    det = client.get(f"/api/esg/value-chain/partners/{p['id']}", headers=auth(client, PROC)).json()
    assert any(f["area"] == "Wastewater" and f["result"] == "NC" for f in det["audit"]["findings"])
    q = send(client, p["id"])
    r = client.post(f"/api/esg/portal/supplier/{q['token']}/submit", json={"answers": ANSWERS_OK})
    assert r.status_code == 200, r.text
    det = client.get(f"/api/esg/value-chain/partners/{p['id']}", headers=auth(client, PROC)).json()
    qd = next(x for x in det["questionnaires"] if x["id"] == q["id"])
    ww = next(a for a in qd["answers"] if a["questionCode"] == "WASTEWATER_COMPLIANT")
    assert ww["contradictsAudit"] is True and "non-conformance" in ww["contradictionNote"]
    assert next(a for a in qd["answers"] if a["questionCode"] == "MRSL_CONFORMANCE")["contradictsAudit"] is False
    issues = client.get("/api/esg/dq/issues?state=OPEN", headers=auth(client, LEAD)).json()
    mine = [i for i in issues if i["ruleCode"] == "DQ.SUPPLIER_CONTRADICTION" and (i["detail"] or {}).get("questionnaireId") == q["id"]]
    assert len(mine) == 1 and p["name"] in mine[0]["message"]
    # supplier corrects the answer before review → contradiction and DQ issue clear
    fixed = [dict(a) for a in ANSWERS_OK]
    fixed[3] = {"questionCode": "WASTEWATER_COMPLIANT", "answer": "No — COD exceedance under corrective action"}
    assert client.post(f"/api/esg/portal/supplier/{q['token']}/submit", json={"answers": fixed}).status_code == 200
    issues = client.get("/api/esg/dq/issues", headers=auth(client, LEAD)).json()
    mine = [i for i in issues if i["ruleCode"] == "DQ.SUPPLIER_CONTRADICTION" and (i["detail"] or {}).get("questionnaireId") == q["id"]]
    assert mine and all(i["status"] == "RESOLVED" and i["resolutionType"] == "AUTO_CLEARED" for i in mine)
    # the seeded contradiction (defect 8) is still open
    seeded = [i for i in issues if i["ruleCode"] == "DQ.SUPPLIER_CONTRADICTION" and i["status"] == "OPEN"]
    assert seeded


def test_value_chain_brsr(client):
    r = client.get("/api/esg/value-chain/brsr", headers=auth(client, PROC))
    assert r.status_code == 200
    d = r.json()
    up = d["upstream"]
    # accepted answers only: the seed accepts four of the eight answered, three wait for review and one
    # was sent back to its supplier (seed/gap/polish.py)
    assert up["partnersTwoPct"] == 10 and up["respondents"] >= 4 and up["respondents"] + up["awaitingReview"] >= 7
    m = {x["code"]: x for x in up["metrics"]}
    assert m["VC.COVERAGE_COUNT_PCT"]["value"] >= 40
    assert m["VC.RENEWABLE_PCT"]["computable"] and m["VC.RENEWABLE_PCT"]["unit"] == "%"
    assert 0 <= up["contradictions"] <= up["respondents"]
    assert "accepted" in d["method"]
    assert d["greenCredit"]["total"] == 10 and d["greenCredit"]["reported"] >= 1
    assert d["downstream"]["partnersTwoPct"] == 0


# ── chemistry ───────────────────────────────────────────────────────────────
def test_screening_idempotent_with_three_failures(client):
    h = auth(client, LEAD)
    r1 = client.post("/api/esg/chemistry/screen", headers=h)
    assert r1.status_code == 200, r1.text
    a = r1.json()
    assert a["nonConformant"] == 3
    assert sorted(f["siteCode"] for f in a["failures"]) == ["KTW-S04", "KTW-S11", "KTW-S13"]
    assert {f["casNumber"] for f in a["failures"]} == {"9016-45-9", "335-67-1", "50-00-0"}
    capas1 = client.get("/api/esg/chemistry/capas?kind=CHEMISTRY", headers=h).json()["items"]
    r2 = client.post("/api/esg/chemistry/screen", headers=h).json()
    assert r2["capasCreated"] == [] and r2["nonConformant"] == 3
    assert {f["capaRef"] for f in r2["failures"]} == {f["capaRef"] for f in a["failures"]}
    capas2 = client.get("/api/esg/chemistry/capas?kind=CHEMISTRY", headers=h).json()["items"]
    assert len(capas1) == len(capas2) == 3
    assert all(c["refNo"].startswith("ESG-CAPA-") for c in capas2)
    summ = client.get("/api/esg/chemistry/summary", headers=h).json()
    bad = sorted(s["siteCode"] for s in summ["sites"] if s["status"] == "NON_CONFORMANT")
    assert bad == ["KTW-S04", "KTW-S11", "KTW-S13"]


def test_capa_close_requires_note(client):
    h = auth(client, LEAD)
    client.post("/api/esg/chemistry/screen", headers=h)
    capas = client.get("/api/esg/chemistry/capas", headers=h).json()["items"]
    assert client.post(f"/api/esg/chemistry/capas/{capas[0]['id']}/close", headers=h, json={"note": ""}).status_code == 422
    assert client.post(f"/api/esg/chemistry/capas/{capas[0]['id']}/close", headers=auth(client, HR), json={"note": "closing it"}).status_code == 403


def test_wastewater_and_certificates(client):
    h = auth(client, LEAD)
    ww = client.get("/api/esg/chemistry/wastewater", headers=h).json()
    s11 = next(f for f in ww["facilities"] if f["siteCode"] == "KTW-S11")
    rows = client.get(f"/api/esg/chemistry/wastewater?plantId={s11['plantId']}", headers=h).json()["items"]
    cod = [r for r in rows if r["parameter"] == "COD" and not r["passed"]]
    assert len(cod) == 1 and cod[0]["value"] > cod[0]["limitValue"]
    certs = client.get("/api/esg/chemistry/certificates", headers=h).json()
    assert certs["counts"]["EXPIRED"] > 0 and certs["counts"]["EXPIRING"] >= 0
    exp = client.get("/api/esg/chemistry/certificates?status=EXPIRED", headers=h).json()["items"]
    assert exp and all(c["daysToExpiry"] < 0 for c in exp)
