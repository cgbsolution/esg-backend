"""Server-side controls, through the API, in-process and rolled back: a blocked value needs a reason to be
approved, the maker cannot approve their own value, a site user cannot open another site's data by its id,
a checker cannot decide another site's value, a month with open blockers does not lock, the audit trail is
for company-wide roles, an assessor opens evidence (logged) and downloads only when the company allows it,
the engagement type can be changed, and assessor queries are counted the same everywhere."""

from __future__ import annotations

from datetime import date

from sqlalchemy import func, select

from app.esg import models as M
from app.esg.catalog import METRIC_BY_CODE
from app.esg.flags import set_flag
from app.models.plant import Plant
from app.models.user import User

LEAD, ADMIN, CFO = "sustainability.lead@ktw.demo", "esg.admin@ktw.demo", "cfo@ktw.demo"
CONTRIB_S01, CHECKER_S01, CHECKER_S07 = "contributor.s01@ktw.demo", "checker.s01@ktw.demo", "checker.s07@ktw.demo"
ASSESSOR = "assessor@northgate-assurance.demo"
PARTITION, LOCKED_FY = "KAVERI", "FY 2025-26"
WHY = "Site confirmed the panel meter reads in MWh; value to be corrected next month."


async def _plant(api, code: str) -> str:
    return (await api.db.execute(select(Plant.id).where(Plant.code == code))).scalar_one()


async def _uid(api, email: str) -> str:
    return (await api.db.execute(select(User.id).where(User.email == email))).scalar_one()


async def _review_item(api, month: str, site: str, metric: str | None = None) -> dict:
    r = await api.get("/api/esg/review", params={"month": month})
    assert r.status_code == 200, r.text
    return next(i for i in r.json()["items"]
                if i["siteCode"] == site and i["status"] == "SUBMITTED" and (metric is None or i["metricCode"] == metric))


# ── checker controls ───────────────────────────────────────────────────────
async def test_blocked_value_is_approved_only_with_a_reason_and_justification(api):
    await set_flag(api.db, PARTITION, "ff_anomaly", True, None)
    await api.db.flush()
    await api.login(CHECKER_S01)
    item = await _review_item(api, "2026-04", "KTW-S01", "ELEC_GRID_KWH")
    assert item["worst"] == "BLOCK"
    url = f"/api/esg/review/{item['id']}/approve"
    r = await api.post(url, json={})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "JUSTIFICATION_REQUIRED"
    r = await api.post(url, json={"comment": "Looks fine"})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "JUSTIFICATION_REQUIRED"
    r = await api.post(url, json={"reasonCode": "VERIFIED_WITH_SITE", "justification": "Checked."})
    assert r.status_code == 422 and "20 characters" in r.json()["detail"]["message"]
    r = await api.post(url, json={"justification": WHY})
    assert r.status_code == 422 and "Choose a reason" in r.json()["detail"]["message"]
    r = await api.post(url, json={"reasonCode": "VERIFIED_WITH_SITE", "justification": WHY})
    assert r.status_code == 200, r.text
    rec = await api.db.get(M.EsgActivityRecord, item["currentRecordId"])
    await api.db.refresh(rec)
    assert (rec.status, rec.approvalReasonCode, rec.approvalJustification) == (M.REC_APPROVED, "VERIFIED_WITH_SITE", WHY)


async def test_the_maker_cannot_approve_their_own_value(api):
    s01 = await _plant(api, "KTW-S01")
    task = (await api.db.execute(select(M.EsgDataTask).where(
        M.EsgDataTask.partition == PARTITION, M.EsgDataTask.plantId == s01, M.EsgDataTask.periodMonth == date(2026, 6, 1),
        M.EsgDataTask.status == M.TASK_OPEN).order_by(M.EsgDataTask.metricCode).limit(1))).scalar_one()
    await api.login(LEAD)  # holds both ESG.ENTER and ESG.CHECK
    unit = METRIC_BY_CODE[task.metricCode]["unit"]
    r = await api.post("/api/esg/records", json={"plantId": s01, "month": "2026-06", "metricCode": task.metricCode, "value": 1, "unit": unit})
    assert r.status_code == 200, r.text
    for action, body in (("approve", {"reasonCode": "VERIFIED_WITH_SITE", "justification": WHY}), ("return", {"comment": "Please check"})):
        r = await api.post(f"/api/esg/review/{task.id}/{action}", json=body)
        assert r.status_code == 403 and "maker" in r.json()["detail"], (action, r.text)
    await api.db.refresh(task)
    assert task.status == M.TASK_SUBMITTED


async def test_a_checker_of_another_site_cannot_decide_a_value(api):
    await api.login(LEAD)
    item = await _review_item(api, "2026-05", "KTW-S01")
    await api.login(CHECKER_S07)
    for action, body in (("approve", {"reasonCode": "VERIFIED_WITH_SITE", "justification": WHY}), ("return", {"comment": "Please check"})):
        r = await api.post(f"/api/esg/review/{item['id']}/{action}", json=body)
        assert r.status_code == 403 and "outside your ESG scope" in r.json()["detail"], (action, r.text)
    r = await api.post("/api/esg/review/bulk-approve", json={"taskIds": [item["id"]]})
    assert r.status_code == 409 and "outside your ESG scope" in str(r.json())
    task = await api.db.get(M.EsgDataTask, item["id"])
    await api.db.refresh(task)
    assert task.status == M.TASK_SUBMITTED


# ── site scope by address ──────────────────────────────────────────────────
async def test_a_site_user_cannot_open_another_sites_data_by_its_id(api):
    s01, s07 = await _plant(api, "KTW-S01"), await _plant(api, "KTW-S07")
    rec07 = (await api.db.execute(select(M.EsgActivityRecord).where(M.EsgActivityRecord.plantId == s07, M.EsgActivityRecord.isCurrent.is_(True))
                                  .limit(1))).scalar_one()
    task07 = (await api.db.execute(select(M.EsgDataTask).where(M.EsgDataTask.plantId == s07).limit(1))).scalar_one()
    ev07 = (await api.db.execute(select(M.EsgEvidence).where(M.EsgEvidence.plantId == s07).limit(1))).scalar_one()
    rec01 = (await api.db.execute(select(M.EsgActivityRecord).where(M.EsgActivityRecord.plantId == s01, M.EsgActivityRecord.isCurrent.is_(True))
                                  .limit(1))).scalar_one()
    await api.login(CONTRIB_S01)
    assert (await api.get(f"/api/esg/records/{rec01.id}")).status_code == 200  # its own site opens
    for path in (f"/records/{rec07.id}", f"/tasks/{task07.id}", f"/evidence/{ev07.id}/download", f"/evidence/{ev07.id}/view",
                 f"/records?plantId={s07}", f"/dashboard/plant?plantId={s07}"):
        r = await api.get(f"/api/esg{path}")
        assert r.status_code == 403, (path, r.status_code, r.text[:200])
    # nothing was handed out, so nothing was logged as opened
    n = (await api.db.execute(select(func.count()).select_from(M.EsgEvidenceAccess).where(
        M.EsgEvidenceAccess.evidenceId == ev07.id, M.EsgEvidenceAccess.userId == await _uid(api, CONTRIB_S01)))).scalar_one()
    assert n == 0


async def test_the_audit_trail_is_for_people_who_cover_every_site(api):
    await api.login(CONTRIB_S01)
    r = await api.get("/api/esg/audit?limit=5")
    assert r.status_code == 403 and "every site" in r.json()["detail"]
    for who in (LEAD, CFO):  # every site by role, or every site assigned
        await api.login(who)
        assert (await api.get("/api/esg/audit?limit=5")).status_code == 200, who


# ── lock ───────────────────────────────────────────────────────────────────
async def test_a_month_with_open_blockers_does_not_lock(api):
    await set_flag(api.db, PARTITION, "ff_anomaly", True, None)
    await api.db.flush()
    await api.login(LEAD)
    before = next(p for p in (await api.get("/api/esg/periods")).json() if p["month"] == "2026-04-01")
    assert before["openBlockers"] > 0 and before["status"] not in ("LOCKED", "RESTATED")
    r = await api.post("/api/esg/periods/2026-04/lock")
    assert r.status_code == 409, r.text
    assert "block" in r.json()["detail"]["message"].lower()
    after = next(p for p in (await api.get("/api/esg/periods")).json() if p["month"] == "2026-04-01")
    assert after["status"] == before["status"]


# ── assessor evidence ──────────────────────────────────────────────────────
async def _assessor_file(api) -> tuple[dict, dict]:
    await api.login(ASSESSOR)
    eng = next(e for e in (await api.get("/api/esg/assessor/engagements")).json() if e["fy"] == LOCKED_FY)
    core = (await api.get("/api/esg/assessor/core", params={"engagementId": eng["id"]})).json()
    fig = next(f for a in core["attributes"] for f in a["figures"] if f["resultCode"] == "GHG_S2_LB_TCO2E")
    r = await api.get("/api/esg/assessor/evidence", params={"engagementId": eng["id"], "resultId": fig["resultId"]})
    assert r.status_code == 200, r.text
    return r.json(), next(e for e in r.json()["evidence"] if e["viewable"])


async def _access_rows(api, evidence_id: str, action: str) -> int:
    return (await api.db.execute(select(func.count()).select_from(M.EsgEvidenceAccess).where(
        M.EsgEvidenceAccess.evidenceId == evidence_id, M.EsgEvidenceAccess.userId == await _uid(api, ASSESSOR),
        M.EsgEvidenceAccess.action == action))).scalar_one()


async def _audit_rows(api, evidence_id: str, action: str) -> int:
    return (await api.db.execute(select(func.count()).select_from(M.EsgAuditLog).where(
        M.EsgAuditLog.entityId == evidence_id, M.EsgAuditLog.action == action))).scalar_one()


async def test_an_assessor_views_evidence_and_downloads_only_when_allowed(api):
    listing, ev = await _assessor_file(api)
    assert listing["canDownload"] is False  # off until the company turns it on
    downloads = await _access_rows(api, ev["id"], "DOWNLOAD")
    r = await api.get(f"/api/esg/evidence/{ev['id']}/download")
    assert r.status_code == 403 and "not download" in r.json()["detail"]
    assert await _access_rows(api, ev["id"], "DOWNLOAD") == downloads
    views, audits = await _access_rows(api, ev["id"], "VIEW"), await _audit_rows(api, ev["id"], "EVIDENCE_VIEW")
    r = await api.get(f"/api/esg/evidence/{ev['id']}/view")
    assert r.status_code == 200 and r.headers["content-type"].startswith(ev["mimeType"])
    assert r.headers["content-disposition"].startswith("inline") and r.headers["cache-control"] == "no-store"
    if ev["mimeType"] == "application/pdf":
        assert r.content[:4] == b"%PDF"
    assert await _access_rows(api, ev["id"], "VIEW") == views + 1
    assert await _audit_rows(api, ev["id"], "EVIDENCE_VIEW") == audits + 1
    # an assessor cannot change the setting; the admin can, and that is logged
    assert (await api.patch("/api/esg/settings", json={"assessorDownloads": True})).status_code == 403
    await api.login(ADMIN)
    r = await api.patch("/api/esg/settings", json={"assessorDownloads": True})
    assert r.status_code == 200 and r.json()["assessorDownloads"] is True
    row = (await api.db.execute(select(M.EsgAuditLog).where(M.EsgAuditLog.action == "SETTINGS_UPDATE")
                                .order_by(M.EsgAuditLog.createdAt.desc()).limit(1))).scalar_one()
    assert row.beforeJson == {"assessorDownloads": False} and row.afterJson == {"assessorDownloads": True}
    listing, _ = await _assessor_file(api)
    assert listing["canDownload"] is True
    audits = await _audit_rows(api, ev["id"], "EVIDENCE_DOWNLOAD")
    r = await api.get(f"/api/esg/evidence/{ev['id']}/download")
    assert r.status_code == 200, r.text
    assert await _access_rows(api, ev["id"], "DOWNLOAD") == downloads + 1
    assert await _audit_rows(api, ev["id"], "EVIDENCE_DOWNLOAD") == audits + 1


async def test_files_a_browser_cannot_show_safely_are_not_served_for_viewing(api):
    s01 = await _plant(api, "KTW-S01")
    ev = (await api.db.execute(select(M.EsgEvidence).where(M.EsgEvidence.plantId == s01).limit(1))).scalar_one()
    mime = ev.mimeType
    ev.mimeType = "text/html"
    await api.db.flush()
    await api.login(LEAD)
    assert (await api.get(f"/api/esg/evidence/{ev.id}/view")).status_code == 415
    ev.mimeType = mime
    await api.db.flush()


# ── engagement type ────────────────────────────────────────────────────────
async def test_the_engagement_type_is_chosen_and_changed_with_an_audit_row(api):
    await api.login(LEAD)
    engs = (await api.get("/api/esg/assurance/engagements")).json()
    e = next(x for x in engs if x["fy"] == LOCKED_FY and x["status"] == "ACTIVE")
    url = f"/api/esg/assurance/engagements/{e['id']}"
    assert (await api.patch(url, json={"assuranceLevel": "SOMETHING"})).status_code == 422
    assert (await api.patch(url, json={})).status_code == 422
    r = await api.patch(url, json={"assuranceLevel": "ASSESSMENT"})
    assert r.status_code == 200, r.text
    assert (r.json()["assuranceLevel"], r.json()["assuranceLevelLabel"], r.json()["status"]) == ("ASSESSMENT", "Assessment", "ACTIVE")
    row = (await api.db.execute(select(M.EsgAuditLog).where(M.EsgAuditLog.action == "ENGAGEMENT_LEVEL", M.EsgAuditLog.entityId == e["id"])
                                .order_by(M.EsgAuditLog.createdAt.desc()).limit(1))).scalar_one()
    assert row.beforeJson == {"assuranceLevel": e["assuranceLevel"]} and row.afterJson == {"assuranceLevel": "ASSESSMENT"}
    await api.login(ASSESSOR)
    mine = next(x for x in (await api.get("/api/esg/assessor/engagements")).json() if x["id"] == e["id"])
    assert mine["assuranceLevelLabel"] == "Assessment"
    core = (await api.get("/api/esg/assessor/core", params={"engagementId": e["id"]})).json()
    assert core["engagement"]["assuranceLevelLabel"] == "Assessment"
    await api.login(LEAD)
    assessor = next(u["id"] for u in (await api.get("/api/esg/assurance/assessors")).json() if u["email"] == ASSESSOR)
    r = await api.post("/api/esg/assurance/engagements", json={"name": "BRSR Core assessment", "firmName": "Northgate Assurance Partners",
                                                               "assuranceLevel": "ASSESSMENT", "fy": LOCKED_FY, "assessorUserIds": [assessor]})
    assert r.status_code == 200 and r.json()["assuranceLevelLabel"] == "Assessment"


# ── one count of assessor queries ──────────────────────────────────────────
async def _counts_everywhere(api, eid: str) -> dict[str, tuple[int, int]]:
    """(open, answered) as every screen that shows assessor queries reads them."""
    out = {}
    await api.login(LEAD)
    c = (await api.get("/api/esg/assurance/query-counts")).json()
    out["overview"] = (c["openQueries"], c["answeredQueries"])
    b = (await api.get("/api/esg/dashboard/board", params={"fy": LOCKED_FY})).json()["assurance"]
    out["board dashboard"] = (b["openQueries"], b["answeredQueries"])
    p = (await api.get("/api/esg/board/paper", params={"fy": LOCKED_FY})).json()["assurance"]
    out["board paper"] = (p["openQueries"], p["answeredQueries"])
    assert p["openQueries"] == len(p["open"])
    engs = (await api.get("/api/esg/assurance/engagements")).json()
    active = [x for x in engs if x["status"] == "ACTIVE"]
    out["assurance page"] = (sum(x["queryCounts"]["OPEN"] for x in active), sum(x["queryCounts"]["ANSWERED"] for x in active))
    await api.login(ASSESSOR)
    mine = [x for x in (await api.get("/api/esg/assessor/engagements")).json() if x["id"] == eid]
    if mine:
        out["assessor workspace"] = (mine[0]["queryCounts"]["OPEN"], mine[0]["queryCounts"]["ANSWERED"])
        core = (await api.get("/api/esg/assessor/core", params={"engagementId": eid})).json()
        out["assessor figures"] = (core["queryCounts"]["OPEN"], core["queryCounts"]["ANSWERED"])
        by_code = {f["resultCode"]: (f["openQueries"], f["answeredQueries"]) for a in core["attributes"] for f in a["figures"]}
        rows = (await api.db.execute(select(M.AssessorQuery.resultCode, M.AssessorQuery.status, func.count()).where(
            M.AssessorQuery.engagementId == eid).group_by(M.AssessorQuery.resultCode, M.AssessorQuery.status))).all()
        want: dict[str, list[int]] = {}
        for code, st, n in rows:
            w = want.setdefault(code, [0, 0])
            w[0] += n if st == "OPEN" else 0
            w[1] += n if st == "ANSWERED" else 0
        for code, (o, a) in want.items():
            if code in by_code:
                assert by_code[code] == (o, a), code  # an answered query is not shown as open
    return out


async def test_assessor_queries_are_counted_the_same_everywhere(api):
    await set_flag(api.db, PARTITION, "ff_board_v2", True, None)
    await api.db.flush()
    await api.login(LEAD)
    engs = [x for x in (await api.get("/api/esg/assurance/engagements")).json() if x["status"] == "ACTIVE"]
    eid = next(x["id"] for x in engs if x["fy"] == LOCKED_FY)
    assert len(engs) == 1, "the sample company has one active engagement, so the assessor sees the company's totals"
    first = await _counts_everywhere(api, eid)
    assert len(set(first.values())) == 1, first
    o, a = first["overview"]

    await api.login(ASSESSOR)
    r = await api.post("/api/esg/assessor/queries", json={"engagementId": eid, "resultCode": "GHG_S1_TCO2E",
                                                          "question": "Which fuel bills support the diesel figure for March?"})
    assert r.status_code == 200, r.text
    raised = await _counts_everywhere(api, eid)
    assert set(raised.values()) == {(o + 1, a)}, raised

    await api.login(LEAD)
    assert (await api.post(f"/api/esg/assurance/queries/{r.json()['id']}/answer",
                           json={"text": "The diesel bills are attached to each March record; open the lineage."})).status_code == 200
    answered = await _counts_everywhere(api, eid)
    assert set(answered.values()) == {(o, a + 1)}, answered

    # a closed engagement's queries no longer wait for anyone
    await api.login(LEAD)
    assert (await api.patch(f"/api/esg/assurance/engagements/{eid}", json={"status": "CLOSED"})).status_code == 200
    closed = await _counts_everywhere(api, eid)
    assert set(closed.values()) == {(0, 0)}, closed
    await api.login(LEAD)
    row = next(x for x in (await api.get("/api/esg/assurance/engagements")).json() if x["id"] == eid)
    assert (row["queryCounts"]["OPEN"], row["queryCounts"]["ANSWERED"]) == (o, a + 1)  # kept as history on the engagement
