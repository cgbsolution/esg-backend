"""F15 assessor workspace, F16 copilot, F17 benchmarks, F18 legacy migration —
live API tests (http://127.0.0.1:8021, override with ESG_API).

Run:  .venv/Scripts/python.exe -m pytest tests/esg/test_assurance.py -q

Re-runnable against the shared demo DB: every upload carries a unique marker
(no duplicate-file clash), engagements created here are closed again, the AI
switch is always restored, and the only legacy row ever imported is identical
to the synthetic fixture's first row.
"""

from __future__ import annotations

import csv
import io
import os
from pathlib import Path
import uuid

import httpx
import pytest

BASE = os.environ.get("ESG_API", "http://127.0.0.1:8021")
PW = "demo123"
LEAD = "sustainability.lead@ktw.demo"
ADMIN = "esg.admin@ktw.demo"
ASSESSOR = "assessor@northgate-assurance.demo"
MAKER = "contributor.s01@ktw.demo"
DATA = os.environ.get("ESG_DATA_DIR", str(Path(__file__).resolve().parents[2] / ".runtime" / "data"))
LEGACY_CSV = os.path.join(DATA, "demo-uploads", "legacy-esg-export-FY2022-23.csv")
PEER_XML = os.path.join(DATA, "demo-uploads", "peer-brsr-sample.xml")
UNLOCKED_FY = "FY 2026-27"
LOCKED_FY = "FY 2025-26"


@pytest.fixture(scope="module")
def c():
    with httpx.Client(base_url=BASE, timeout=300) as cl:
        yield cl


_tokens: dict[str, dict] = {}


def auth(c: httpx.Client, email: str) -> dict:
    if email not in _tokens:
        r = c.post("/api/auth/login", json={"email": email, "password": PW})
        assert r.status_code == 200, r.text
        _tokens[email] = {"Authorization": f"Bearer {r.json()['access_token']}"}
    return _tokens[email]


def get(c, who, path, **kw):
    return c.get(f"/api/esg{path}", headers=auth(c, who), **kw)


def post(c, who, path, **kw):
    return c.post(f"/api/esg{path}", headers=auth(c, who), **kw)


def assessor_id(c) -> str:
    r = get(c, LEAD, "/assurance/assessors")
    assert r.status_code == 200, r.text
    return next(u["id"] for u in r.json() if u["email"] == ASSESSOR)


def main_engagement(c) -> dict:
    r = get(c, ASSESSOR, "/assessor/engagements")
    assert r.status_code == 200, r.text
    e = next(x for x in r.json() if x["fy"] == LOCKED_FY)
    assert e["fyLocked"] is True
    return e


# ═════════════════════════════ F15 ═════════════════════════════════════════
def test_assessor_holds_only_assure(c):
    me = get(c, ASSESSOR, "/me").json()
    assert me["permissions"] == ["ESG.ASSURE"] and me["isAssessor"] is True


def test_assessor_core_for_locked_engagement(c):
    e = main_engagement(c)
    r = get(c, ASSESSOR, "/assessor/core", params={"engagementId": e["id"]})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["fy"] == LOCKED_FY and len(d["attributes"]) == 9
    figs = [f for a in d["attributes"] for f in a["figures"]]
    assert any(f["resultId"] and f["computable"] for f in figs)
    # lineage + evidence of a locked figure are open to the assessor
    f = next(f for f in figs if f["resultCode"] == "GHG_S2_LB_TCO2E")
    assert get(c, ASSESSOR, f"/calc/results/{f['resultId']}/lineage").status_code == 200
    ev = get(c, ASSESSOR, "/assessor/evidence", params={"engagementId": e["id"], "resultId": f["resultId"]})
    assert ev.status_code == 200, ev.text
    assert ev.json()["evidence"], "grid-electricity bills are attached to locked records"
    first = ev.json()["evidence"][0]
    if not ev.json()["canDownload"]:  # off unless the company allows assessor downloads
        assert get(c, ASSESSOR, f"/evidence/{first['id']}/download").status_code == 403
    dl = get(c, ASSESSOR, f"/evidence/{first['id']}/view")
    assert dl.status_code == 200 and dl.content[:4] == b"%PDF"


def test_internal_endpoints_refuse_assessor(c):
    for path in ("/assurance/engagements", "/assurance/queries", "/assurance/queries/export.csv", "/assurance/assessors",
                 "/copilot/history", "/benchmarks", "/migration/batches", "/migration/reconciliation"):
        assert get(c, ASSESSOR, path).status_code == 403, path


def test_assessor_never_sees_unlocked_periods(c):
    """Every endpoint reachable with only ESG.ASSURE refuses unlocked data."""
    # a FY 2026-27 engagement naming the assessor — still nothing visible
    r = post(c, LEAD, "/assurance/engagements", json={"name": f"pytest unlocked {uuid.uuid4().hex[:6]}", "firmName": "Northgate Assurance Partners (demo)",
                                                     "assuranceLevel": "LIMITED", "fy": UNLOCKED_FY, "assessorUserIds": [assessor_id(c)]})
    assert r.status_code == 200, r.text
    eid = r.json()["id"]
    assert r.json()["fyLocked"] is False
    try:
        lead_results = get(c, LEAD, "/calc/results", params={"fy": UNLOCKED_FY}).json()["items"]
        with_inputs = next(x for x in lead_results if x["inputCount"] > 0)
        assert get(c, ASSESSOR, "/assessor/core", params={"engagementId": eid}).status_code == 403
        assert post(c, ASSESSOR, "/assessor/queries", json={"engagementId": eid, "resultCode": "GHG_S1_TCO2E",
                                                            "question": "Please explain this figure."}).status_code == 403
        assert get(c, ASSESSOR, "/assessor/evidence", params={"engagementId": eid, "resultId": with_inputs["id"]}).status_code == 403
        # reporting endpoints that admit ESG.ASSURE
        assert get(c, ASSESSOR, "/brsr/core", params={"fy": UNLOCKED_FY}).status_code == 403
        b = get(c, ASSESSOR, "/brsr", params={"fy": UNLOCKED_FY})
        assert b.status_code == 403 or UNLOCKED_FY not in b.json()["fys"]
        fw = get(c, ASSESSOR, "/frameworks/GRI", params={"fy": UNLOCKED_FY})
        assert fw.status_code == 403 or UNLOCKED_FY not in fw.json()["fys"]
        # lineage of an unlocked-FY result with input records
        assert get(c, ASSESSOR, f"/calc/results/{with_inputs['id']}/lineage").status_code == 403
        # a record and an evidence file from an unlocked month
        # a month that is still unlocked right now (Apr 2026 may already be locked by the F4 flow)
        open_months = [p["month"] for p in get(c, LEAD, "/periods").json() if p["status"] in ("OPEN", "IN_REVIEW") and p["month"] >= "2026-04-01"]
        # the newest open month may have no entries yet, so use the first one that does
        recs = next((r for m in open_months if (r := get(c, LEAD, "/records", params={"month": m}).json())), None)
        assert recs, "no unlocked month holds any record"
        assert get(c, ASSESSOR, f"/records/{recs[0]['id']}").status_code == 403
        ev_rec = next((x for x in recs if x["evidenceIds"]), None)
        if ev_rec:
            assert get(c, ASSESSOR, f"/evidence/{ev_rec['evidenceIds'][0]}/download").status_code == 403
            assert get(c, ASSESSOR, f"/evidence/{ev_rec['evidenceIds'][0]}/view").status_code == 403
        # ESG.READ-only surfaces
        for path in ("/close-readiness", "/records", "/calc/results", "/periods", "/dq/issues", "/restatements",
                     f"/narratives?fy={UNLOCKED_FY}", "/scope3", "/dashboard/board"):
            assert get(c, ASSESSOR, path).status_code == 403, path
    finally:
        assert c.patch(f"/api/esg/assurance/engagements/{eid}", json={"status": "CLOSED"}, headers=auth(c, LEAD)).status_code == 200
    # closed engagement disappears for the assessor
    assert eid not in [x["id"] for x in get(c, ASSESSOR, "/assessor/engagements").json()]


def test_lineage_of_unlocked_result_without_inputs_is_refused(c):
    """FY 2026-27 results with no input records (e.g. annual HR figures not yet
    reported) must not be readable by an assessor either."""
    lead_results = get(c, LEAD, "/calc/results", params={"fy": UNLOCKED_FY}).json()["items"]
    empty = next((x for x in lead_results if x["inputCount"] == 0), None)
    if empty is None:
        pytest.skip("no input-less unlocked result in the current run")
    assert get(c, ASSESSOR, f"/calc/results/{empty['id']}/lineage").status_code == 403


def test_query_thread_answer_close_and_export(c):
    e = main_engagement(c)
    question = f"Please share the grid-factor version used for Scope 2 (pytest {uuid.uuid4().hex[:6]})."
    r = post(c, ASSESSOR, "/assessor/queries", json={"engagementId": e["id"], "resultCode": "GHG_S2_LB_TCO2E", "question": question})
    assert r.status_code == 200, r.text
    q = r.json()
    assert q["status"] == "OPEN" and q["thread"][0]["side"] == "ASSESSOR" and q["resultId"]
    # the assessor cannot answer their own query through the internal endpoint
    assert post(c, ASSESSOR, f"/assurance/queries/{q['id']}/answer", json={"text": "self"}).status_code == 403
    a = post(c, LEAD, f"/assurance/queries/{q['id']}/answer", json={"text": "IN-GENERIC v1 until 30-Sep-2025, v2 from 01-Oct-2025 — see lineage."})
    assert a.status_code == 200 and a.json()["status"] == "ANSWERED" and len(a.json()["thread"]) == 2
    mine = get(c, ASSESSOR, "/assessor/queries", params={"engagementId": e["id"]}).json()
    assert any(x["id"] == q["id"] and x["status"] == "ANSWERED" for x in mine)
    exp = get(c, LEAD, "/assurance/queries/export.csv", params={"engagementId": e["id"]})
    assert exp.status_code == 200 and "text/csv" in exp.headers["content-type"]
    rows = list(csv.reader(io.StringIO(exp.text)))
    assert rows[0][0] == "Query id" and any(question in r for r in rows[1:])
    cl = post(c, LEAD, f"/assurance/queries/{q['id']}/close", json={"note": "Closed by pytest"})
    assert cl.status_code == 200 and cl.json()["status"] == "CLOSED"
    assert post(c, ASSESSOR, f"/assessor/queries/{q['id']}/reply", json={"text": "one more"}).status_code == 409


def test_engagement_needs_assessor_role(c):
    me = get(c, MAKER, "/me").json()
    r = post(c, LEAD, "/assurance/engagements", json={"name": "bad engagement", "firmName": "X firm", "fy": LOCKED_FY,
                                                     "assessorUserIds": [me["user"]["id"]]})
    assert r.status_code == 422


# ═════════════════════════════ F16 ═════════════════════════════════════════
def test_copilot_draft_cites_only_locked_fy(c):
    r = post(c, LEAD, "/copilot/draft", json={"slotKey": "NARR.P6", "fy": LOCKED_FY})
    assert r.status_code == 200, r.text
    d = r.json()
    assert not d["refused"] and d["citations"]
    assert all(x["fy"] == LOCKED_FY for x in d["citations"])
    refs = {x["ref"] for x in d["citations"]}
    import re
    assert set(re.findall(r"\[(R\d+)\]", d["text"])) <= refs
    lin = get(c, LEAD, f"/calc/results/{d['citations'][0]['resultId']}/lineage").json()
    assert lin["result"]["fy"] == LOCKED_FY


def test_copilot_refuses_unlocked_fy_and_absent_data(c):
    assert post(c, LEAD, "/copilot/draft", json={"slotKey": "NARR.P6", "fy": UNLOCKED_FY}).status_code == 409
    a = post(c, LEAD, "/copilot/ask", json={"question": "What was total water withdrawal in FY 2025-26?"}).json()
    assert not a["refused"] and a["citations"] and a["citations"][0]["code"] == "WATER_WITHDRAWAL_KL"
    assert all(x["fy"] == LOCKED_FY for x in a["citations"])
    n = post(c, LEAD, "/copilot/ask", json={"question": "number of electric vehicles"}).json()
    assert n["refused"] is True and n["citations"] == [] and n["message"]
    hist = get(c, LEAD, "/copilot/history", params={"kind": "QA"}).json()
    assert any(h["id"] == n["answerId"] and h["refused"] for h in hist)


def test_ai_draft_narrative_needs_other_approver(c):
    d = post(c, LEAD, "/copilot/draft", json={"slotKey": "NARR.P6.ZLD", "fy": LOCKED_FY}).json()
    assert not d["refused"]
    s = c.put("/api/esg/narratives", json={"fy": LOCKED_FY, "slotKey": "NARR.P6.ZLD", "text": d["text"] + " (edited by pytest)",
                                          "aiDraftId": d["draftId"]}, headers=auth(c, LEAD))
    assert s.status_code == 200 and s.json()["aiAssisted"] is True
    nid = s.json()["id"]
    assert post(c, LEAD, f"/narratives/{nid}/approve").status_code == 403  # author cannot approve
    assert post(c, ADMIN, f"/narratives/{nid}/approve").status_code == 200
    n = next(x for x in get(c, LEAD, "/narratives", params={"fy": LOCKED_FY}).json() if x["slotKey"] == "NARR.P6.ZLD")
    assert n["status"] == "APPROVED" and n["aiAssisted"] is True and n["approvedBy"]


def test_copilot_403_when_ai_off(c):
    r = c.patch("/api/esg/settings", json={"aiEnabled": False}, headers=auth(c, ADMIN))
    assert r.status_code == 200
    try:
        assert post(c, LEAD, "/copilot/draft", json={"slotKey": "NARR.P6", "fy": LOCKED_FY}).status_code == 403
        assert post(c, LEAD, "/copilot/ask", json={"question": "total water withdrawal"}).status_code == 403
        assert get(c, LEAD, "/copilot/history").status_code == 403
        assert get(c, LEAD, "/copilot/slots").status_code == 403
    finally:
        assert c.patch("/api/esg/settings", json={"aiEnabled": True}, headers=auth(c, ADMIN)).status_code == 200
    assert get(c, LEAD, "/copilot/slots").status_code == 200


# ═════════════════════════════ F17 ═════════════════════════════════════════
def test_benchmarks_flag_every_peer(c):
    d = get(c, LEAD, "/benchmarks", params={"fy": LOCKED_FY}).json()
    assert d["peers"] and all("isDemoData" in p for p in d["peers"])
    assert all(p["isDemoData"] for p in d["peers"] if p["source"] == "SYNTHETIC")
    codes = [m["code"] for m in d["metrics"]]
    assert {"GHG_INTENSITY_REV", "WATER_INTENSITY_REV", "WOMEN_PCT", "LTIFR"} <= set(codes)
    ghg = next(m for m in d["metrics"] if m["code"] == "GHG_INTENSITY_REV")
    assert ghg["own"]["resultId"] and ghg["peers"] and all(p["isDemoData"] for p in ghg["peers"])


def test_xbrl_ingest_is_idempotent(c):
    raw = open(PEER_XML, "rb").read()
    first = post(c, LEAD, "/benchmarks/ingest", files={"file": ("peer.xml", raw, "application/xml")})
    assert first.status_code == 200, first.text
    peer = first.json()["peer"]
    assert peer["source"] == "XBRL" and peer["isDemoData"] is True and "(DEMO)" in peer["name"]
    assert {m["code"] for m in first.json()["metrics"]} >= {"GHG_INTENSITY_REV", "WATER_INTENSITY_REV", "WOMEN_PCT", "LTIFR"}
    n_peers = len(get(c, LEAD, "/benchmarks").json()["peers"])
    again = post(c, LEAD, "/benchmarks/ingest", files={"file": ("peer.xml", raw, "application/xml")})
    assert again.status_code == 200
    assert again.json()["created"] is False and again.json()["peer"]["id"] == peer["id"]
    assert all(m["action"] == "UNCHANGED" for m in again.json()["metrics"])
    assert len(get(c, LEAD, "/benchmarks").json()["peers"]) == n_peers
    fy = first.json()["fys"][0]
    b = get(c, LEAD, "/benchmarks", params={"fy": fy}).json()
    assert any(p["peerId"] == peer["id"] for m in b["metrics"] for p in m["peers"])


@pytest.mark.parametrize("payload", [
    b"<xbrli:xbrl xmlns:xbrli='http://www.xbrl.org/2003/instance'><unclosed>",
    b"<?xml version='1.0'?><report><value>1</value></report>",
    b"<?xml version='1.0'?><!DOCTYPE x [<!ENTITY a 'aaaa'><!ENTITY b '&a;&a;&a;'>]><x>&b;</x>",
    b"not xml at all",
])
def test_xbrl_ingest_rejects_malformed(c, payload):
    r = post(c, LEAD, "/benchmarks/ingest", files={"file": ("bad.xml", payload, "application/xml")})
    assert r.status_code == 422, r.text


# ═════════════════════════════ F18 ═════════════════════════════════════════
def _fixture_first_row() -> list[str]:
    with open(LEGACY_CSV, encoding="utf-8") as fh:
        rows = list(csv.reader(fh))
    return rows[1]


def _csv(rows: list[list[str]]) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Location Name", "Reporting Period", "Parameter", "Value", "UoM", "Evidence File Name"])
    w.writerows(rows)
    return buf.getvalue().encode()


MAPPING = {"mapping": {"site": "Location Name", "period": "Reporting Period", "metric": "Parameter", "value": "Value",
                       "unit": "UoM", "evidence": "Evidence File Name"},
           "metricMap": {"Grid Electricity": "ELEC_GRID_KWH", "Diesel - DG": "DG_DIESEL_L",
                         "Water Withdrawal - Groundwater": "WATER_BOREWELL_KL", "Fabric Waste": "WASTE_FABRIC_T"}}


def test_duplicate_batch_is_409(c):
    body = _csv([[f"ZZ-{uuid.uuid4().hex[:8]}", "Apr-2022", "Grid Electricity", "1", "kWh", "x.pdf"]])
    r1 = post(c, LEAD, "/migration/batches", files={"file": ("dup.csv", body, "text/csv")})
    assert r1.status_code == 200, r1.text
    r2 = post(c, LEAD, "/migration/batches", files={"file": ("dup-again.csv", body, "text/csv")})
    assert r2.status_code == 409
    assert r2.json()["detail"]["batch"]["id"] == r1.json()["id"]


def test_import_refuses_locked_periods_and_reports_row_errors(c):
    first = _fixture_first_row()  # identical to the demo fixture's first row (FY 2022-23)
    body = _csv([
        first,
        ["KTW-S02", "Apr-2024", "Grid Electricity", "123456", "kWh", "locked.pdf"],             # locked month
        [f"ZZ-{uuid.uuid4().hex[:8]}", "May-2022", "Grid Electricity", "10", "kWh", "x.pdf"],   # unknown site
        ["KTW-S03", "Apr-2022", "Diesel - DG", "12", "gallon", "x.pdf"],                         # bad unit
        ["KTW-S03", "13/2022", "Fabric Waste", "1", "MT", "x.pdf"],                              # bad period
        ["KTW-S03", "Apr-2022", "Fabric Waste", "abc", "MT", "x.pdf"],                           # not numeric
    ])
    b = post(c, LEAD, "/migration/batches", files={"file": ("locked-test.csv", body, "text/csv")})
    assert b.status_code == 200, b.text
    bid = b.json()["id"]
    assert post(c, LEAD, f"/migration/batches/{bid}/import").status_code == 409  # must validate first
    m = post(c, LEAD, f"/migration/batches/{bid}/mapping", json={**MAPPING, "templateName": "pytest legacy export"})
    assert m.status_code == 200, m.text
    v = post(c, LEAD, f"/migration/batches/{bid}/validate")
    assert v.status_code == 200, v.text
    s = v.json()["summary"]
    assert s["rows"] == 6 and s["valid"] == 1 and s["errors"] == 5
    assert {"PERIOD_LOCKED", "UNKNOWN_SITE", "BAD_UNIT", "BAD_PERIOD", "NOT_NUMERIC"} <= set(s["byError"])
    locked_err = next(r for r in v.json()["errorRows"] if r["raw"]["Reporting Period"] == "Apr-2024")
    assert "423" in locked_err["errors"][0]["message"]
    imp = post(c, LEAD, f"/migration/batches/{bid}/import")
    assert imp.status_code == 200, imp.text
    assert imp.json()["imported"] + imp.json()["unchanged"] == 1
    # nothing was written into the locked month
    sites = {s["code"]: s["id"] for s in get(c, LEAD, "/sites").json()}
    recs = get(c, LEAD, "/records", params={"month": "2024-04-01", "plantId": sites["KTW-S02"], "metricCode": "ELEC_GRID_KWH"}).json()
    assert recs and all(r["sourceType"] != "IMPORT" for r in recs)
    # the valid row is an IMPORT record
    rows = get(c, LEAD, f"/migration/batches/{bid}/rows", params={"status": "IMPORTED"}).json()["rows"]
    assert len(rows) == 1 and rows[0]["recordId"]
    rec = get(c, LEAD, f"/records/{rows[0]['recordId']}").json()["record"]
    assert rec["sourceType"] == "IMPORT" and rec["sourceRef"] == first[5] and rec["status"] == "APPROVED"
    assert post(c, LEAD, f"/migration/batches/{bid}/import").status_code == 409  # already imported
    # template saved
    assert any(t["name"] == "pytest legacy export" for t in get(c, LEAD, "/migration/templates").json())


def test_reconciliation_statuses(c):
    d = get(c, LEAD, "/migration/reconciliation", params={"fy": "FY 2023-24"}).json()
    st = {r["resultCode"]: r["status"] for r in d["rows"]}
    assert st, "previously filed FY 2023-24 values exist"
    # the seed filed two deliberate mismatches for FY 2023-24 (water ×1.034, Scope 1 ×0.97)
    assert st.get("WATER_WITHDRAWAL_KL") == "MISMATCH" and st.get("GHG_S1_TCO2E") == "MISMATCH"
    assert st.get("ENERGY_TOTAL_GJ") == "MATCH"
    assert d["tolerancePct"] == 0.5


def test_migration_needs_import_permission(c):
    assert get(c, MAKER, "/migration/batches").status_code == 403
