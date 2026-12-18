"""Anomaly checks through the API: scored on submit, blocking flags need a reason to
approve, bulk actions, thresholds, close blockers, and nothing crosses companies."""

from __future__ import annotations

from sqlalchemy import func, select

from app.esg import models as M
from app.esg.dq import ENTRY_RULES
from app.esg.models_quality import AN_OPEN, AN_OVERRIDDEN, EsgEntryAnomaly
from app.models.plant import Plant

LEAD, ADMIN, CHECKER = "sustainability.lead@ktw.demo", "esg.admin@ktw.demo", "checker.co@ktw.demo"
PAGE_LEAD = "sustainability.lead@page.demo"
REVIEW_MONTH = "2026-04"


async def queue(api, **params) -> dict:
    r = await api.get("/api/esg/review", params=params)
    assert r.status_code == 200, r.text
    return r.json()


def find(items, code: str, metric: str) -> dict:
    return next(i for i in items if i["siteCode"] == code and i["metricCode"] == metric)


async def test_seeded_cases_are_flagged_and_sorted_first(api):
    await api.login(LEAD)
    q = await queue(api, month=REVIEW_MONTH)
    s01 = find(q["items"], "KTW-S01", "ELEC_GRID_KWH")
    s05 = find(q["items"], "KTW-S05", "ELEC_GRID_KWH")
    s09 = find(q["items"], "KTW-S09", "DG_RUN_HOURS")
    assert s01["value"] < 1000 and s05["value"] > 3000000 and s09["value"] == 0  # MWh as kWh; a 10x spike; no run-hours
    assert s01["worst"] == s05["worst"] == s09["worst"] == "BLOCK"
    oom = next(f for f in s01["flags"] if f["rule"] == "ORDER_OF_MAGNITUDE")
    assert oom["suggestion"]["factor"] == 1000 and "MWh entered as kWh?" in oom["explanation"]
    assert any(f["rule"] == "ORDER_OF_MAGNITUDE" for f in s05["flags"])  # the planted 10× spike
    assert any(f["rule"] == "ZERO_WHERE_HISTORY" for f in s09["flags"])
    assert s01["momPct"] < -99 and s01["lastMonth"] > 300000 and s01["lastYear"] > 300000
    rank = {"BLOCK": 0, "WARN": 1, None: 2}
    order = [rank[i["worst"]] for i in (await queue(api))["items"]]
    assert order == sorted(order) and q["counts"]["blocked"] >= 3


async def test_blocked_value_needs_a_reason_to_approve(api):
    await api.login(LEAD)
    s01 = find((await queue(api, month=REVIEW_MONTH))["items"], "KTW-S01", "ELEC_GRID_KWH")
    url = f"/api/esg/review/{s01['id']}/approve"
    r = await api.post(url, json={})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "JUSTIFICATION_REQUIRED"
    r = await api.post(url, json={"reasonCode": "VERIFIED_WITH_SITE", "justification": "too short"})
    assert r.status_code == 422 and "20 characters" in r.json()["detail"]["message"]
    r = await api.post(url, json={"reasonCode": "SOMETHING", "justification": "x" * 30})
    assert r.status_code == 422 and "Choose a reason" in r.json()["detail"]["message"]
    why = "Site confirmed the panel meter reads in MWh; value to be corrected next month."
    r = await api.post(url, json={"reasonCode": "VERIFIED_WITH_SITE", "justification": why})
    assert r.status_code == 200, r.text
    rec = await api.db.get(M.EsgActivityRecord, s01["currentRecordId"])
    await api.db.refresh(rec)
    assert (rec.status, rec.approvalReasonCode, rec.approvalJustification) == (M.REC_APPROVED, "VERIFIED_WITH_SITE", why)
    found = (await api.db.execute(select(EsgEntryAnomaly).where(EsgEntryAnomaly.recordId == rec.id))).scalars().all()
    assert found and all(a.status == AN_OVERRIDDEN for a in found)
    assert all(a.justification == why for a in found if a.severity == "BLOCK")
    # lineage and the assessor see the reason
    lin = (await api.get(f"/api/esg/records/{rec.id}")).json()
    assert lin["record"]["approvalReason"] == "Verified with site" and lin["record"]["approvalJustification"] == why
    audit = (await api.get("/api/esg/audit?limit=5")).json()
    assert "VERIFIED_WITH_SITE" in str(audit)


async def test_submitting_scores_straight_away(api):
    await api.login(LEAD)
    s16 = (await api.db.execute(select(Plant.id).where(Plant.code == "KTW-S16"))).scalar_one()
    r = await api.post("/api/esg/records", json={"plantId": s16, "month": "2026-06", "metricCode": "ELEC_GRID_KWH", "value": 0.4, "unit": "MWh"})
    assert r.status_code == 200, r.text
    rules = {f["rule"] for f in r.json()["flags"]}
    assert "ORDER_OF_MAGNITUDE" in rules and "EVIDENCE_MISSING" in rules
    stored = (await api.db.execute(select(EsgEntryAnomaly.ruleCode).where(
        EsgEntryAnomaly.recordId == r.json()["id"], EsgEntryAnomaly.status == AN_OPEN))).scalars().all()
    assert set(stored) == rules


async def test_bulk_approve_is_all_or_nothing(api):
    await api.login(LEAD)
    items = (await queue(api))["items"]
    clean = [i for i in items if i["eligibleForBulk"]]
    flagged = next(i for i in items if i["flags"] and not i["ownSubmission"])
    assert len(clean) >= 2, "the seed attaches evidence to the later month's values"
    r = await api.post("/api/esg/review/bulk-approve", json={"taskIds": [clean[0]["id"], flagged["id"]]})
    assert r.status_code == 409
    assert [x["taskId"] for x in r.json()["detail"]["refused"]] == [flagged["id"]]
    t = await api.db.get(M.EsgDataTask, clean[0]["id"])
    await api.db.refresh(t)
    assert t.status == M.TASK_SUBMITTED  # nothing was approved
    r = await api.post("/api/esg/review/bulk-approve", json={"taskIds": [c["id"] for c in clean[:2]]})
    assert r.status_code == 200 and r.json()["approved"] == 2


async def test_bulk_return_needs_one_comment(api):
    await api.login(LEAD)
    items = [i for i in (await queue(api))["items"] if not i["ownSubmission"]][:3]
    ids = [i["id"] for i in items]
    assert (await api.post("/api/esg/review/bulk-return", json={"taskIds": ids, "comment": "  "})).status_code == 422
    r = await api.post("/api/esg/review/bulk-return", json={"taskIds": ids, "comment": "Attach the meter photo, please."})
    assert r.status_code == 200 and r.json()["returned"] == 3
    for tid in ids:
        t = await api.db.get(M.EsgDataTask, tid)
        await api.db.refresh(t)
        assert (t.status, t.lastComment) == (M.TASK_RETURNED, "Attach the meter photo, please.")


async def test_review_detail_has_history_peers_and_flags(api):
    await api.login(LEAD)
    s01 = find((await queue(api, month=REVIEW_MONTH))["items"], "KTW-S01", "ELEC_GRID_KWH")
    d = (await api.get(f"/api/esg/review/{s01['id']}")).json()
    assert len(d["series"]) == 13 and d["series"][-1]["current"] and d["series"][-1]["value"] == s01["value"]
    assert sum(1 for p in d["series"] if p["value"]) >= 12
    assert d["peerBasis"] == "perThousand" and any(p["self"] for p in d["peers"]) and len(d["peers"]) >= 10
    assert any(a["rule"] == "ORDER_OF_MAGNITUDE" for a in d["anomalies"]) and len(d["reasonCodes"]) == 4


async def test_open_blocks_count_toward_close(api):
    await api.login(LEAD)
    cr = (await api.get(f"/api/esg/close-readiness?month={REVIEW_MONTH}")).json()
    assert cr["anomalyBlocks"] >= 3 and cr["openBlockers"] >= cr["anomalyBlocks"] and not cr["canLock"]
    s01 = next(s for s in cr["sites"] if s["siteCode"] == "KTW-S01")
    assert s01["anomalyBlocks"] >= 1 and s01["blockers"] >= 1
    board = (await api.get("/api/esg/dashboard/board?fy=FY 2025-26")).json()
    assert board["closeReadiness"]["anomalyBlocks"] >= 3


async def test_entry_checks_moved_out_of_data_quality(api):
    await api.login(LEAD)
    r = await api.post("/api/esg/dq/run", json={"months": [REVIEW_MONTH]})
    assert r.status_code == 200
    issues = (await api.get(f"/api/esg/dq/issues?month={REVIEW_MONTH}&state=OPEN")).json()
    open_rules = {i["ruleCode"] for i in issues}
    assert "DQ.DIESEL_DG_HOURS" in open_rules  # cross-measure checks stay in data quality
    # An entry check stays here only for values the review queue never sees: approved, with no flag there.
    entry = [i for i in issues if i["ruleCode"] in ENTRY_RULES]
    ids = {r for i in entry for r in (await api.db.get(M.EsgDataQualityIssue, i["id"])).recordIds or []}
    if ids:
        states = set((await api.db.execute(select(M.EsgActivityRecord.status).where(M.EsgActivityRecord.id.in_(ids)))).scalars())
        flagged = (await api.db.execute(select(func.count()).select_from(EsgEntryAnomaly).where(EsgEntryAnomaly.recordId.in_(ids)))).scalar_one()
        assert states <= {M.REC_APPROVED} and flagged == 0, (states, flagged)
    # The bill uploaded twice backs two values approved before the checks were switched on. The review
    # queue scores only values waiting for review, so it never sees them: the issue stays here, open.
    dup = [i for i in issues if i["ruleCode"] == "DQ.DUPLICATE_EVIDENCE"]
    assert len(dup) == 1 and dup[0]["severity"] == "BLOCKER", issues
    # with anomaly checks off, the old checks come back
    await api.login(ADMIN)
    assert (await api.put("/api/esg/admin/flags/ff_anomaly", json={"enabled": False})).status_code == 200
    await api.login(LEAD)
    await api.post("/api/esg/dq/run", json={"months": [REVIEW_MONTH]})
    again = {i["ruleCode"] for i in (await api.get(f"/api/esg/dq/issues?month={REVIEW_MONTH}&state=OPEN")).json()}
    assert "DQ.UNIT_SCALE" in again
    q = await queue(api, month=REVIEW_MONTH)
    assert q["flagsOn"] is False and all(not i["flags"] for i in q["items"])


async def test_thresholds_are_audited_and_rescore(api):
    await api.login(LEAD)
    rules = (await api.get("/api/esg/quality/rules")).json()
    assert rules["canEdit"] and len(rules["rules"]) == 13
    r = await api.put("/api/esg/quality/rules", json={"ruleCode": "ORDER_OF_MAGNITUDE", "metricCode": "ELEC_GRID_KWH",
                                                       "siteType": "MANUFACTURING", "enabled": True, "severity": "BLOCK", "threshold": 20})
    assert r.status_code == 200 and r.json()["rescored"]["entries"] > 0
    s05 = find((await queue(api, month=REVIEW_MONTH))["items"], "KTW-S05", "ELEC_GRID_KWH")
    assert not any(f["rule"] == "ORDER_OF_MAGNITUDE" for f in s05["flags"])  # 10× is inside a 20× band
    a = (await api.get("/api/esg/audit?limit=5")).json()
    assert "QUALITY_RULE_SET" in str(a)
    await api.login(CHECKER)
    assert (await api.put("/api/esg/quality/rules", json={"ruleCode": "MOM_SPIKE", "severity": "WARN", "threshold": 10})).status_code == 403


async def test_findings_stay_inside_their_company(api):
    await api.login(LEAD)
    ktw = (await api.get("/api/esg/quality/anomalies")).json()["items"]
    ktw_tasks = (await queue(api))["items"]
    await api.login(PAGE_LEAD)
    page = (await api.get("/api/esg/quality/anomalies")).json()["items"]
    assert ktw and page and not {a["id"] for a in ktw} & {a["id"] for a in page}
    assert all(a["siteCode"].startswith("PAGE-") for a in page)
    # a KTW entry cannot be read, approved or returned from Page
    t = ktw_tasks[0]["id"]
    assert (await api.get(f"/api/esg/review/{t}")).status_code == 404
    assert (await api.post(f"/api/esg/review/{t}/approve", json={})).status_code == 404
    r = await api.post("/api/esg/review/bulk-approve", json={"taskIds": [t]})
    assert r.status_code == 409 and "not found" in r.json()["detail"]["refused"][0]["reason"].lower()
    # and Page's threshold change leaves KTW's alone
    await api.put("/api/esg/quality/rules", json={"ruleCode": "MOM_SPIKE", "severity": "WARN", "threshold": 90})
    await api.login(LEAD)
    assert not any(o["ruleCode"] == "MOM_SPIKE" for o in (await api.get("/api/esg/quality/rules")).json()["overrides"])
