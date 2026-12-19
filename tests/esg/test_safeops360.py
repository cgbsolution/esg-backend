"""SafeOps360, the live safety feed (WS6), through the API.

The seed connects each company to the demo SafeOps360 instance (``mock://``),
generates its incidents and hours from the ledger, signs off every month up to
May 2026 and half the sites for June, loads the closed months' history and runs
a sync. Every test is rolled back.
"""

from __future__ import annotations

import time
from datetime import date, datetime, timezone

import httpx
from sqlalchemy import select

from app.esg import models as M
from app.esg.models_social import EsgSafeOpsMonth, MockSafeOps360Signoff
from app.esg.safeops360 import client as K
from app.esg.tenancy import tenant
from app.models.plant import Plant
from app.models.user import User

ADMIN, LEAD = "esg.admin@ktw.demo", "sustainability.lead@ktw.demo"
PAGE_ADMIN = "esg.admin@page.demo"
SO = "/api/esg/social/safeops360"


async def ok(r, code: int = 200):
    assert r.status_code == code, r.text
    return r.json()


async def incident(api, month: str, category: str, *, signed: bool | None = None) -> dict:
    """The first incident of a category in a month (at a site SafeOps360 signed off, or not, when asked)."""
    await api.login(ADMIN)
    d = await ok(await api.get(f"{SO}/demo/incidents", params={"month": month}))
    sites = {s["siteCode"]: s for s in d["sites"]}
    for i in d["incidents"]:
        if i["category"] == category and (signed is None or bool(sites.get(i["site"], {}).get("signedOff")) == signed):
            return i
    raise AssertionError(f"no {category} in {month}")


async def current(api, site: str, month: date, metric: str, partition: str = "KAVERI") -> M.EsgActivityRecord | None:
    async with api.maker() as s:
        with tenant(s, partition):
            pid = (await s.execute(select(Plant.id).where(Plant.code == site))).scalar_one()
            return (await s.execute(select(M.EsgActivityRecord).where(
                M.EsgActivityRecord.partition == partition, M.EsgActivityRecord.plantId == pid, M.EsgActivityRecord.periodMonth == month,
                M.EsgActivityRecord.metricCode == metric, M.EsgActivityRecord.isCurrent.is_(True)))).scalar_one_or_none()


async def user_id(api, email: str) -> str:
    async with api.maker() as s:
        return (await s.execute(select(User.id).where(User.email == email))).scalar_one()


# ── signing ─────────────────────────────────────────────────────────────────
def test_signature_round_trip_and_every_refusal():
    secret, ts = b"s" * 32, str(int(time.time()))
    pq = "/api/v1/esg-feed/monthly?from=2026-04&to=2026-06"
    good = {K.H_TS: ts, K.H_TENANT: "KAVERI", K.H_SIG: K.sign(secret, "GET", pq, ts, "KAVERI")}
    assert K.verify(secret, "GET", pq, good, b"") is None
    assert K.verify(b"x" * 32, "GET", pq, good, b"") == "bad signature"  # another key
    assert K.verify(secret, "GET", pq, {**good, K.H_TENANT: "PAGE_DEMO"}, b"") == "bad signature"  # signed for another tenant
    assert K.verify(secret, "GET", pq.replace("2026-04", "2025-04"), good, b"") == "bad signature"  # another range
    assert K.verify(secret, "GET", pq, good, b"", now=time.time() + 400) == "request too old"
    assert K.verify(secret, "GET", pq, {K.H_TS: ts}, b"") == "unsigned request"
    assert K.env_name("so360-ktw-demo") == "ESG_SO360_SO360_KTW_DEMO_SECRET"


async def test_the_feed_refuses_another_tenant_and_a_bad_signature(api):
    from app.esg.safeops360.mock import app as mock

    path = "/api/v1/esg-feed/monthly?from=2026-04&to=2026-04"
    ts = str(int(time.time()))
    secret = K.secret_for("so360-ktw-demo", mock=True)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=mock), base_url="http://so360") as c:
        # KAVERI's key, asking for PAGE_DEMO's data
        h = {K.H_KEY: "so360-ktw-demo", K.H_TENANT: "PAGE_DEMO", K.H_TS: ts, K.H_SIG: K.sign(secret, "GET", path, ts, "PAGE_DEMO")}
        assert (await c.get(path, headers=h)).status_code == 403
        h = {K.H_KEY: "so360-ktw-demo", K.H_TENANT: "KAVERI", K.H_TS: ts, K.H_SIG: "0" * 64}
        assert (await c.get(path, headers=h)).status_code == 401
        assert (await c.get(path)).status_code == 401
        h[K.H_SIG] = K.sign(secret, "GET", path, ts, "KAVERI")
        r = await c.get(path, headers=h)
    assert r.status_code == 200 and r.json()["tenant"] == "KAVERI"
    assert r.json()["months"] and all(s["siteCode"].startswith("KTW-") for m in r.json()["months"] for s in m["sites"])


# ── status ──────────────────────────────────────────────────────────────────
async def test_status_shows_months_syncs_and_the_waiting_restatement(api):
    await api.login(LEAD)
    d = await ok(await api.get(SO))
    assert d["connected"] and d["mock"] and d["autoApprove"] and d["instanceUp"] and d["schedule"]
    assert d["scheduleText"] == "Daily at 06:30 IST"  # words on the screen, never the cron line
    assert d["secretName"] == "ESG_SO360_SO360_KTW_DEMO_SECRET" and d["baseUrl"] is None
    months = {m["month"]: m for m in d["months"]}
    assert months["2026-06-01"]["status"] == "OK" and not months["2026-06-01"]["approvedInSource"]
    assert months["2026-05-01"]["approvedInSource"]
    assert d["syncs"] and d["syncs"][0]["status"] in ("DONE", "PARTIAL") and d["waitingReview"] > 0
    # the seed's late reclassification in January 2026 waits as one restatement of its figures
    jan = [g for g in d["restatements"] if g["periodMonth"] == "2026-01-01"]
    assert len(jan) == 1 and "LTI_COUNT" in {f["metricCode"] for f in jan[0]["figures"]} and len(jan[0]["figures"]) >= 2
    assert d["canSync"] and not d["canConfigure"] and not d["canDemo"]


# ── open months ─────────────────────────────────────────────────────────────
async def test_open_month_change_is_a_new_submitted_entry_not_approved_by_rule(api):
    inc = await incident(api, "2026-06", "MTC", signed=True)
    site, june = inc["site"], date(2026, 6, 1)
    before = await current(api, site, june, "LTI_COUNT")
    await ok(await api.patch(f"{SO}/demo/incidents/{inc['ref']}", json={"category": "LTI"}))

    await api.login(LEAD)
    s = await ok(await api.post(f"{SO}/sync", json={"months": ["2026-06"]}))
    lti = next(o for o in s["outcomes"] if o["site"] == site and o["metric"] == "LTI_COUNT")
    assert lti["outcome"] == "updated" and lti["value"] == before.normalisedValue + 1 and lti["before"] == before.normalisedValue
    rec = await current(api, site, june, "LTI_COUNT")
    assert rec.status == M.REC_SUBMITTED and rec.makerId == "safeops360" and rec.origin == "safeops360"
    assert rec.version == before.version + 1 and rec.supersedesId == before.id
    assert inc["ref"] in {i["ref"] for i in rec.sourceDetailJson["incidents"]}
    # SafeOps360 signed the month off with the old figure: a person reviews the change
    assert rec.sourceDetailJson["approvedInSafeOps360"] and rec.sourceDetailJson["approvedValue"] != rec.value
    assert rec.evidenceIds and rec.rawPayloadHash and rec.ingestedById == "safeops360" and rec.checkerId is None
    async with api.maker() as sx:
        with tenant(sx, "KAVERI"):
            a = (await sx.execute(select(M.EsgAuditLog).where(M.EsgAuditLog.entityId == rec.id,
                                                             M.EsgAuditLog.action == "RECORD_SUBMIT"))).scalar_one()
    assert a.actorLabel == "SafeOps360 feed" and inc["ref"] in a.detailJson["incidents"]


async def test_figures_signed_off_in_safeops360_are_approved_by_rule(api):
    inc = await incident(api, "2026-06", "MTC", signed=False)
    site, june = inc["site"], date(2026, 6, 1)
    waiting = await current(api, site, june, "MANHOURS_H")
    assert waiting.status == M.REC_SUBMITTED and not waiting.sourceDetailJson["approvedInSafeOps360"]

    await api.login(ADMIN)
    await ok(await api.post(f"{SO}/demo/signoff", json={"siteCode": site, "month": "2026-06"}))
    await api.login(LEAD)
    s = await ok(await api.post(f"{SO}/sync", json={"months": ["2026-06"]}))
    mine = [o for o in s["outcomes"] if o["site"] == site]
    auto = [o for o in mine if o["outcome"] == "auto-approved"]
    assert auto, mine
    # what is still waiting has a flag a person looks at
    assert all(o["flags"] for o in mine if o["outcome"] in ("submitted", "updated"))
    async with api.maker() as sx:
        with tenant(sx, "KAVERI"):
            for o in auto:
                r = await sx.get(M.EsgActivityRecord, o["recordId"])
                assert r.status == M.REC_APPROVED and r.checkerId == "rule:safeops360" and r.approvalReasonCode == "SAFEOPS360_APPROVED"
                t = await sx.get(M.EsgDataTask, r.taskId)
                assert t.status == M.TASK_APPROVED
            a = (await sx.execute(select(M.EsgAuditLog).where(M.EsgAuditLog.entityId == auto[0]["recordId"],
                                                             M.EsgAuditLog.action == "RECORD_AUTO_APPROVE"))).scalar_one()
    assert a.beforeJson and a.afterJson and a.reason
    d = await ok(await api.get(SO))
    assert next(m for m in d["months"] if m["month"] == "2026-06-01")["status"] == "OK"


async def test_a_persons_entry_waiting_for_review_is_not_overwritten(api):
    inc = await incident(api, "2026-06", "MTC", signed=False)
    site, june = inc["site"], date(2026, 6, 1)
    rec = await current(api, site, june, "NEAR_MISS_COUNT")
    person = await user_id(api, "contributor.s01@ktw.demo")
    async with api.maker() as s:
        with tenant(s, "KAVERI"):
            r = await s.get(M.EsgActivityRecord, rec.id)
            r.makerId, r.status = person, M.REC_SUBMITTED
            await s.commit()
    await ok(await api.patch(f"{SO}/demo/incidents/{inc['ref']}", json={"category": "NEAR_MISS"}))
    await api.login(LEAD)
    s = await ok(await api.post(f"{SO}/sync", json={"months": ["2026-06"]}))
    o = next(o for o in s["outcomes"] if o["site"] == site and o["metric"] == "NEAR_MISS_COUNT")
    assert o["outcome"] == "rejected" and o["code"] == "ENTERED_BY_PERSON"
    assert (await current(api, site, june, "NEAR_MISS_COUNT")).id == rec.id
    assert s["status"] == "PARTIAL"


# ── SafeOps360 down ─────────────────────────────────────────────────────────
async def open_blockers(api, month: date) -> list[M.EsgDataQualityIssue]:
    async with api.maker() as sx:
        with tenant(sx, "KAVERI"):
            return (await sx.execute(select(M.EsgDataQualityIssue).where(
                M.EsgDataQualityIssue.partition == "KAVERI", M.EsgDataQualityIssue.ruleCode == "DQ.SAFEOPS360_UNAVAILABLE",
                M.EsgDataQualityIssue.periodMonth == month, M.EsgDataQualityIssue.status == M.DQ_OPEN))).scalars().all()


async def test_unavailable_is_a_blocker_for_the_month_not_a_stale_value(api):
    june = date(2026, 6, 1)
    kept = await current(api, "KTW-S01", june, "MANHOURS_H")
    await api.login(ADMIN)
    await ok(await api.post(f"{SO}/demo/availability", json={"available": False}))
    await api.login(LEAD)
    s = await ok(await api.post(f"{SO}/sync", json={"months": ["2026-06"]}))
    assert s["status"] == "UNAVAILABLE" and "503" in s["error"] and s["outcomes"] == []
    d = await ok(await api.get(SO))
    m = next(m for m in d["months"] if m["month"] == "2026-06-01")
    assert m["status"] == "UNAVAILABLE" and m["blocker"] and m["error"]
    [blk] = await open_blockers(api, june)
    assert blk.severity == M.SEV_BLOCKER and "SafeOps360" in blk.message
    # nothing filed is changed, and the month cannot be closed on the last figures received
    assert (await current(api, "KTW-S01", june, "MANHOURS_H")).id == kept.id
    r = await api.post("/api/esg/periods/2026-06/lock")
    assert r.status_code == 409 and blk.id in r.json()["detail"]["issueIds"]

    await api.login(ADMIN)
    await ok(await api.post(f"{SO}/demo/availability", json={"available": True}))
    await api.login(LEAD)
    s = await ok(await api.post(f"{SO}/sync", json={"months": ["2026-06"]}))
    assert s["status"] in ("DONE", "PARTIAL")
    assert await open_blockers(api, june) == []
    async with api.maker() as sx:
        with tenant(sx, "KAVERI"):
            row = (await sx.execute(select(EsgSafeOpsMonth).where(EsgSafeOpsMonth.partition == "KAVERI",
                                                                  EsgSafeOpsMonth.periodMonth == june))).scalar_one()
    assert row.status == "OK" and row.error is None


async def test_incident_page_is_unavailable_while_safeops360_is_down(api):
    inc = await incident(api, "2026-02", "LTI")
    await ok(await api.post(f"{SO}/demo/availability", json={"available": False}))
    await api.login(LEAD)
    assert (await api.get(f"{SO}/incidents/{inc['ref']}")).status_code == 503


# ── closed months: the acceptance path ──────────────────────────────────────
async def test_closed_month_incident_change_restates_ltifr_with_lineage_to_the_incident(api):
    inc = await incident(api, "2026-02", "MTC")
    site, feb, grp = inc["site"], date(2026, 2, 1), inc["group"]
    old = await current(api, site, feb, "LTI_COUNT")
    await ok(await api.patch(f"{SO}/demo/incidents/{inc['ref']}", json={"category": "LTI"}))

    await api.login(LEAD)
    s = await ok(await api.post(f"{SO}/sync", json={"months": ["2026-02"]}))
    reqs = [o for o in s["outcomes"] if o["outcome"] == "restatement"]
    assert {o["metric"] for o in reqs} == {"LTI_COUNT", f"LTI_{grp}_COUNT"}  # still recordable: only the lost-time counts move
    assert (await current(api, site, feb, "LTI_COUNT")).id == old.id  # a closed month is never written over

    lti = next(o for o in reqs if o["metric"] == "LTI_COUNT")
    x = await ok(await api.get(f"/api/esg/restatements/{lti['restatementId']}"))
    assert x["anyApprover"] and x["origin"] == "safeops360" and x["status"] == "REQUESTED" and x["requestedById"] == "safeops360"
    assert x["newRecord"]["status"] == M.REC_SUBMITTED and not x["newRecord"]["isCurrent"]
    assert inc["ref"] in {i["ref"] for i in x["sourceDetail"]["incidents"]}

    # anyone who may approve restatements approves the site-month's figures together
    out = await ok(await api.post(f"/api/esg/restatements/{x['id']}/approve", json={"note": "Reclassified in SafeOps360"}))
    assert set(out["approved"]) == {o["restatementId"] for o in reqs}
    changed = {d["resultCode"]: d for d in out["diff"]["results"]}
    for code in ("LTIFR", f"S_P3E11_LTIFR_{grp}"):
        assert changed[code]["after"] > changed[code]["before"], code
    new = await current(api, site, feb, "LTI_COUNT")
    assert new.normalisedValue == old.normalisedValue + 1 and new.status == M.REC_APPROVED and new.origin == "safeops360"
    assert new.id == x["newRecordId"] and new.checkerId == await user_id(api, LEAD)

    # lineage of each restated LTIFR reaches the incident in SafeOps360
    by_group = await current(api, site, feb, f"LTI_{grp}_COUNT")
    for code, rec in (("LTIFR", new), (f"S_P3E11_LTIFR_{grp}", by_group)):
        async with api.maker() as sx:
            with tenant(sx, "KAVERI"):
                rid = (await sx.execute(select(M.EsgCalcResult.id).where(
                    M.EsgCalcResult.runId == out["runId"], M.EsgCalcResult.resultCode == code, M.EsgCalcResult.fy == "FY 2025-26",
                    M.EsgCalcResult.plantId.is_(None), M.EsgCalcResult.periodMonth.is_(None)))).scalar_one()
        lin = await ok(await api.get(f"/api/esg/calc/results/{rid}/lineage"))
        assert lin["run"]["kind"] == "RESTATEMENT"
        hit = next(i for i in lin["incidents"] if i["ref"] == inc["ref"])
        assert rec.id in hit["recordIds"] and rec.restatementId and hit["category"] == "LTI", code
        assert hit["url"].endswith(f"/safeops360/incidents/{inc['ref']}") and hit["site"] == site
    # and the deep link opens the incident, read from SafeOps360
    d = await ok(await api.get(f"{SO}/incidents/{inc['ref']}"))
    assert d["incident"]["category"] == "LTI" and d["incident"]["version"] == inc["version"] + 1
    assert any(e["recordId"] == new.id and e["isCurrent"] for e in d["entries"])


async def test_a_second_change_replaces_the_waiting_request(api):
    inc = await incident(api, "2026-02", "MTC")
    await ok(await api.patch(f"{SO}/demo/incidents/{inc['ref']}", json={"category": "LTI"}))
    await api.login(LEAD)
    first = [o for o in (await ok(await api.post(f"{SO}/sync", json={"months": ["2026-02"]})))["outcomes"] if o["outcome"] == "restatement"]
    assert first
    again = await ok(await api.post(f"{SO}/sync", json={"months": ["2026-02"]}))
    assert not [o for o in again["outcomes"] if o["outcome"] == "restatement"]  # the same request is not filed twice
    await api.login(ADMIN)
    await ok(await api.patch(f"{SO}/demo/incidents/{inc['ref']}", json={"category": "MTC"}))
    await api.login(LEAD)
    await ok(await api.post(f"{SO}/sync", json={"months": ["2026-02"]}))
    for o in first:  # SafeOps360 went back to the recorded figure: the requests are withdrawn
        x = await ok(await api.get(f"/api/esg/restatements/{o['restatementId']}"))
        assert x["status"] == "WITHDRAWN" and x["newRecord"]["status"] == M.REC_SUPERSEDED


async def test_rejecting_one_figure_rejects_the_site_months_request(api):
    await api.login(LEAD)
    d = await ok(await api.get(SO))
    g = next(g for g in d["restatements"] if g["periodMonth"] == "2026-01-01")
    r = await ok(await api.post(f"/api/esg/restatements/{g['id']}/reject", json={"note": "Not reclassified after review"}))
    assert len(r["rejected"]) == len(g["figures"]) >= 2
    x = await ok(await api.get(f"/api/esg/restatements/{g['id']}"))
    assert x["status"] == "REJECTED" and x["newRecord"]["status"] == M.REC_SUPERSEDED and x["approverId"]
    assert not [h for h in (await ok(await api.get(SO)))["restatements"] if h["periodMonth"] == "2026-01-01"]


async def test_a_named_approver_is_still_the_only_one(api):
    # "any approver" applies only to a request from the feed; a named approver keeps the decision
    cfo = await user_id(api, "cfo@ktw.demo")
    async with api.maker() as s:
        with tenant(s, "KAVERI"):
            x = (await s.execute(select(M.EsgRestatement).where(M.EsgRestatement.partition == "KAVERI",
                                                                M.EsgRestatement.origin == "safeops360",
                                                                M.EsgRestatement.status == "REQUESTED"))).scalars().first()
            x.approverId = cfo
            await s.commit()
    await api.login(LEAD)
    r = await api.post(f"/api/esg/restatements/{x.id}/approve", json={})
    assert r.status_code == 403 and "named approver" in r.text


# ── tenancy, flag, permissions, schedule ────────────────────────────────────
async def test_another_company_cannot_see_or_change_this_ones_feed(api):
    inc = await incident(api, "2026-02", "LTI")
    await api.login(LEAD)
    mine = (await ok(await api.get(SO)))["syncs"]
    await api.login(PAGE_ADMIN)
    assert (await api.patch(f"{SO}/demo/incidents/{inc['ref']}", json={"title": "Changed by another company"})).status_code == 404
    assert (await api.get(f"{SO}/incidents/{inc['ref']}")).status_code == 404
    d = await ok(await api.get(f"{SO}/demo/incidents", params={"month": "2026-02"}))
    assert d["incidents"] and all(i["site"].startswith("PAGE-") for i in d["incidents"])
    theirs = (await ok(await api.get(SO)))["syncs"]
    assert theirs and not {s["id"] for s in theirs} & {s["id"] for s in mine}
    assert (await api.get(f"{SO}/syncs/{mine[0]['id']}")).status_code == 404


async def test_feed_is_behind_the_social_flag(api):
    from app.esg.flags import set_flag

    async with api.maker() as s:
        with tenant(s, "KAVERI"):
            await set_flag(s, "KAVERI", "ff_social", False, None)
            await s.commit()
    await api.login(LEAD)
    assert (await api.get(SO)).status_code == 404
    assert (await api.post(f"{SO}/sync", json={})).status_code == 404


async def test_a_contributor_cannot_sync_or_change_the_demo_instance(api):
    await api.login("contributor.s01@ktw.demo")
    assert (await api.post(f"{SO}/sync", json={})).status_code == 403
    assert (await api.post(f"{SO}/demo/availability", json={"available": False})).status_code == 403
    await api.login(LEAD)
    assert (await api.put(f"{SO}/link", json={"enabled": True, "autoApprove": False})).status_code == 403


async def test_schedule_syncs_each_company_once_per_slot(api):
    from app.esg import jobs

    now = datetime(2026, 12, 15, 1, 5, tzinfo=timezone.utc)  # 06:35 IST, after the 06:30 slot
    run = await jobs.run("safeops360.tick", {}, now=now)
    assert run.status == "DONE", run.error
    assert {x["partition"] for x in run.resultJson["synced"]} == {"KAVERI", "PAGE_DEMO"}
    again = await jobs.run("safeops360.tick", {}, now=now)
    assert again.resultJson["synced"] == []


async def test_seed_signed_off_figures_were_approved_by_rule(api):
    async with api.maker() as s:
        with tenant(s, "KAVERI"):
            ids = (await s.execute(select(M.EsgActivityRecord.id).where(
                M.EsgActivityRecord.partition == "KAVERI", M.EsgActivityRecord.checkerId == "rule:safeops360",
                M.EsgActivityRecord.isCurrent.is_(True), M.EsgActivityRecord.periodMonth == date(2026, 5, 1)))).scalars().all()
            offs = (await s.execute(select(MockSafeOps360Signoff).where(MockSafeOps360Signoff.partition == "KAVERI",
                                                                        MockSafeOps360Signoff.periodMonth == date(2026, 5, 1)))).scalars().all()
    assert offs and len(ids) > len(offs) * 10
