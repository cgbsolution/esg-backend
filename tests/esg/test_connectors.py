"""Connectors through the API (WS2B): ERP files with bad rows, duplicates, held months, entries
people or reviewers own, the signed meter webhook, failures and retries, template preview and
publishing, tenancy and the flag.

The seed gives each company three connectors and has run one June fuel file through the ERP
one, so June diesel at Units 03, 04 and 09 is already submitted by the connector.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.esg import jobs
from app.esg import models as M
from app.esg.models import EsgAuditLog
from app.esg.connectors import service as S
from app.esg.connectors.transports import Fetched, SourceError
from app.esg.flags import set_flag
from app.esg.models_connectors import EsgConnector, EsgConnectorRun
from app.esg.models_platform import EsgNotification, EsgOutboxEmail
from app.esg.tenancy import tenant
from app.models.plant import Plant
from app.models.user import User

LEAD, ADMIN, PAGE_LEAD = "sustainability.lead@ktw.demo", "esg.admin@ktw.demo", "sustainability.lead@page.demo"
ERP, METER, HRMS = "ERP fuel receipts (SFTP)", "Meter gateway (Unit 08 BMS)", "HRMS workforce workbook"
COLS = ["GRN No", "Plant", "Posting Date", "Material", "Quantity", "UoM", "Vendor"]
HMAC_KEY = "test-hmac-secret"


@pytest.fixture(autouse=True)
def _files(monkeypatch, tmp_path):
    monkeypatch.setenv("ESG_EVIDENCE_DIR", str(tmp_path))
    monkeypatch.setattr(jobs, "backoff", lambda attempt: 0)


def grn(*rows: tuple) -> bytes:
    lines = [",".join(COLS)] + [",".join([f'"{c}"' if "," in c else c for c in (*r, "SAMPLE FUELS")]) for r in rows]
    return ("\n".join(lines) + "\n").encode()


async def conn(api, name: str, who: str = LEAD) -> dict:
    await api.login(who)
    r = await api.get("/api/esg/connectors")
    assert r.status_code == 200, r.text
    return next(c for c in r.json()["items"] if c["name"] == name)


async def upload(api, cid: str, content: bytes, name: str = "GRN_test.csv") -> dict:
    r = await api.post(f"/api/esg/connectors/{cid}/upload", files={"file": (name, content, "text/csv")})
    assert r.status_code == 200, r.text
    run = (await api.get(f"/api/esg/connectors/{cid}/runs/{r.json()['id']}")).json()
    assert run["status"] != "RUNNING", run
    return run


async def task_for(api, site: str, metric: str, month: str) -> M.EsgDataTask | None:
    t = (await api.db.execute(select(M.EsgDataTask).join(Plant, Plant.id == M.EsgDataTask.plantId).where(
        Plant.code == site, M.EsgDataTask.metricCode == metric, M.EsgDataTask.periodMonth == datetime.fromisoformat(month).date()))).scalar_one_or_none()
    if t is not None:
        await api.db.refresh(t)
    return t


async def current(api, site: str, metric: str, month: str) -> M.EsgActivityRecord:
    t = await task_for(api, site, metric, month)
    rec = await api.db.get(M.EsgActivityRecord, t.currentRecordId)
    await api.db.refresh(rec)
    return rec


def this_month() -> tuple[str, str]:
    """(DD.MM.YYYY of today, YYYY-MM-01): a month that has not ended."""
    today = S.today_ist(datetime.now(timezone.utc))
    return today.strftime("%d.%m.%Y"), today.replace(day=1).isoformat()


async def test_erp_file_with_a_bad_unit_row(api):
    """The acceptance case: good rows land as submitted entries, the bad one in a rejected-row CSV and the run summary."""
    c = await conn(api, ERP)
    content = grn(("7001", "1005", "03.06.2026", "HSD", "1,600", "LTR"), ("7002", "1005", "19.06.2026", "High Speed Diesel", "1450", "LTR"),
                  ("7003", "1006", "10.06.2026", "HSD", "3.1", "KL"), ("7004", "1007", "12.06.2026", "HSD", "400", "GAL"))
    run = await upload(api, c["id"], content)
    assert (run["status"], run["trigger"], run["rowsRead"], run["rowsAccepted"], run["rowsRejected"]) == ("PARTIAL", "UPLOAD", 4, 3, 1)
    assert run["reasons"] == {"BAD_UNIT": 1} and run["entries"] == {"submitted": 2} and run["templateVersion"] == 1
    assert run["rawSha256"] == hashlib.sha256(content).hexdigest() and run["triggeredBy"] == "Meera Iyer"
    filed = {f["siteCode"]: f for f in run["filed"]}
    assert (filed["KTW-S05"]["value"], filed["KTW-S05"]["rows"], filed["KTW-S06"]["value"]) == (3050, 2, 3100)
    bad = next(r for r in run["rows"] if r["status"] == "REJECTED")
    assert bad["rowNo"] == 4 and bad["errors"][0]["code"] == "BAD_UNIT" and "GAL" in bad["errors"][0]["message"]

    csv = await api.get(f"/api/esg/connectors/{c['id']}/runs/{run['id']}/rejected.csv")
    assert csv.status_code == 200 and "attachment" in csv.headers["content-disposition"]
    text = csv.content.decode("utf-8-sig").splitlines()
    assert text[0] == "Row," + ",".join(COLS) + ",Rejected because"
    assert len(text) == 2 and text[1].startswith("4,7004,1007,12.06.2026,HSD,400,GAL") and "cannot be converted" in text[1]

    rec = await current(api, "KTW-S05", "DG_DIESEL_L", "2026-06-01")
    assert (rec.status, rec.origin, rec.sourceType, rec.value, rec.unit) == ("SUBMITTED", "connector", "ERP", 3050, "L")
    assert rec.makerId == f"connector:{c['id']}" and rec.sourceRef == f"connector-run:{run['id']}"
    assert rec.rawPayloadHash == run["rawSha256"] and rec.ingestedById is not None and rec.ingestedAt is not None
    ev = await api.db.get(M.EsgEvidence, rec.evidenceIds[0])
    assert ev.captureMethod == "CONNECTOR" and ev.originalName.endswith("-KTW-S05-dg_diesel_l-2026-06.csv")
    s06 = await current(api, "KTW-S06", "DG_DIESEL_L", "2026-06-01")
    assert s06.conversionNote == "Converted to L from kL (1 row)."

    q = (await api.get("/api/esg/review?state=SUBMITTED&month=2026-06")).json()
    item = next(i for i in q["items"] if i["siteCode"] == "KTW-S05" and i["metricCode"] == "DG_DIESEL_L")
    assert item["connector"] and not item["ocr"] and not item["ownSubmission"] and item["makerName"] == f"{ERP} (connector)"
    assert q["counts"]["connector"] >= 5  # three from the seed, two here
    d = (await api.get(f"/api/esg/review/{item['id']}")).json()
    assert d["connector"]["runId"] == run["id"] and d["connector"]["rows"] == 2 and d["connector"]["connectorName"] == ERP

    lead = (await api.db.execute(select(User).where(User.email == LEAD))).scalar_one()
    notes = (await api.db.execute(select(EsgNotification).where(EsgNotification.userId == lead.id, EsgNotification.kind == "CONNECTOR_REJECTED",
                                                               EsgNotification.href.like(f"%run={run['id']}")))).scalars().all()
    assert len(notes) == 1
    logged = (await api.db.execute(select(EsgAuditLog).where(EsgAuditLog.entityId == run["id"], EsgAuditLog.action == "CONNECTOR_RUN"))).scalar_one()
    assert logged.detailJson["rowsRejected"] == 1 and logged.actorId == lead.id


async def test_the_seeded_june_run(api):
    c = await conn(api, ERP)
    d = (await api.get(f"/api/esg/connectors/{c['id']}")).json()
    run = next(r for r in d["runs"] if r["sourceName"] == "GRN_2026-06.csv")
    assert (run["status"], run["rowsAccepted"], run["rowsRejected"], run["rowsSkipped"]) == ("PARTIAL", 5, 2, 1)
    csv = (await api.get(f"/api/esg/connectors/{c['id']}/runs/{run['id']}/rejected.csv")).content.decode("utf-8-sig")
    assert "GAL" in csv and "1099" in csv and "Petrol" not in csv
    assert d["credentialEnv"] == "ESG_CONN_ERP_SFTP_*" and "credentialsSet" not in d  # only administrators see which parts are set


async def test_same_rows_again_are_duplicates_and_a_new_row_updates_the_entry(api):
    c = await conn(api, ERP)
    rows = [("7101", "1005", "03.06.2026", "HSD", "1600", "LTR"), ("7102", "1005", "19.06.2026", "HSD", "1450", "LTR")]
    first = await upload(api, c["id"], grn(*rows))
    old = await current(api, "KTW-S05", "DG_DIESEL_L", "2026-06-01")
    again = await upload(api, c["id"], grn(*rows), name="GRN_test_again.csv")
    assert (again["status"], again["rowsDuplicate"], again["rowsAccepted"], again["filed"]) == ("DONE", 2, 0, [])
    assert (await current(api, "KTW-S05", "DG_DIESEL_L", "2026-06-01")).id == old.id
    more = await upload(api, c["id"], grn(*rows, ("7103", "1005", "26.06.2026", "HSD", "200", "LTR")), name="GRN_test_more.csv")
    assert (more["rowsDuplicate"], more["rowsAccepted"], more["entries"]) == (2, 1, {"updated": 1})
    new = await current(api, "KTW-S05", "DG_DIESEL_L", "2026-06-01")
    await api.db.refresh(old)
    assert (new.value, new.version, new.supersedesId, old.status, old.isCurrent) == (3250, 2, old.id, "SUPERSEDED", False)
    assert "across 2 runs" in new.comment and first["id"] != more["id"]


async def test_a_month_not_over_is_held_then_filed_after_it_ends(api):
    c = await conn(api, ERP)
    day, month = this_month()
    run = await upload(api, c["id"], grn(("7201", "1007", day, "HSD", "900", "LTR")))
    assert run["status"] == "DONE" and [f["outcome"] for f in run["filed"]] == ["held"]
    assert (await api.get(f"/api/esg/connectors/{c['id']}")).json()["heldRows"] == 1
    held = await task_for(api, "KTW-S07", "DG_DIESEL_L", month)
    assert held is None or held.status == "OPEN"
    later = datetime.fromisoformat(month).replace(tzinfo=timezone.utc) + timedelta(days=40)
    connector = await api.db.get(EsgConnector, c["id"])
    with tenant(api.db, connector.partition):
        res = await S.settle_one(api.db, connector, later)
        await api.db.commit()
    assert res["entries"] == {"submitted": 1}
    t = await task_for(api, "KTW-S07", "DG_DIESEL_L", month)
    assert t.status == "SUBMITTED" and t.checkerId  # the site's checker, taken from its other tasks
    assert (await api.get(f"/api/esg/connectors/{c['id']}")).json()["heldRows"] == 0


async def test_a_connector_never_overwrites_approved_or_personal_entries(api):
    c = await conn(api, ERP)
    approved = await current(api, "KTW-S02", "DG_DIESEL_L", "2026-05-01")
    assert approved.status == "APPROVED"
    same = await upload(api, c["id"], grn(("7301", "1002", "15.05.2026", "HSD", f"{approved.value:g}", "LTR")))
    assert same["entries"] == {"unchanged": 1} and same["status"] == "DONE"
    more = await upload(api, c["id"], grn(("7302", "1002", "16.05.2026", "HSD", "10", "LTR")))
    assert more["status"] == "PARTIAL" and more["reasons"] == {"ALREADY_APPROVED": 1}
    assert "already approved" in more["filed"][0]["message"]
    assert (await current(api, "KTW-S02", "DG_DIESEL_L", "2026-05-01")).id == approved.id

    s08 = (await api.db.execute(select(Plant.id).where(Plant.code == "KTW-S08"))).scalar_one()
    r = await api.post("/api/esg/records", json={"plantId": s08, "month": "2026-06", "metricCode": "DG_DIESEL_L", "value": 3000, "unit": "L"})
    assert r.status_code == 200, r.text
    mine = await upload(api, c["id"], grn(("7303", "1008", "09.06.2026", "HSD", "3100", "LTR")))
    assert mine["reasons"] == {"ENTERED_BY_PERSON": 1} and "Meera Iyer" in mine["filed"][0]["message"]
    assert (await current(api, "KTW-S08", "DG_DIESEL_L", "2026-06-01")).value == 3000

    closed = await upload(api, c["id"], grn(("7304", "1010", "15.03.2026", "HSD", "3000", "LTR")))
    assert closed["reasons"] == {"PERIOD_CLOSED": 1} and closed["filed"] == []


def signed(body: dict, key: str = HMAC_KEY) -> tuple[bytes, str]:
    raw = json.dumps(body).encode()
    return raw, "sha256=" + hmac.new(key.encode(), raw, hashlib.sha256).hexdigest()


async def test_meter_webhook_is_signed_and_idempotent(api, monkeypatch):
    c = await conn(api, METER)
    url = c["hookPath"]
    assert url.startswith("/api/esg/connectors/hooks/")
    _, month = this_month()
    raw, sig = signed({"rows": [{"meter": "BM7731042", "start": f"{month}T00:00:00+05:30", "end": f"{month}T00:15:00+05:30",
                                 "value": "41.5", "unit": "kWh"}]})
    api.headers.pop("Authorization", None)  # the gateway has no portal login
    h = {"Content-Type": "application/json", "Idempotency-Key": "gw-0001"}
    monkeypatch.delenv("ESG_CONN_BMS_HMAC_HMAC", raising=False)
    assert (await api.post(url, content=raw, headers={**h, "X-ESG-Signature": sig})).status_code == 503
    monkeypatch.setenv("ESG_CONN_BMS_HMAC_HMAC", HMAC_KEY)
    assert (await api.post(url, content=raw, headers=h)).status_code == 401
    assert (await api.post(url, content=raw, headers={**h, "X-ESG-Signature": signed({"rows": []}, "wrong")[1]})).status_code == 401
    assert (await api.post(url, content=raw, headers={"Content-Type": "application/json", "X-ESG-Signature": sig})).status_code == 400
    first = await api.post(url, content=raw, headers={**h, "X-ESG-Signature": sig})
    assert first.status_code == 202 and first.json()["repeat"] is False, first.text
    again = await api.post(url, content=raw, headers={**h, "X-ESG-Signature": sig})
    assert again.status_code == 202 and again.json()["repeat"] is True and again.json()["runId"] == first.json()["runId"]
    assert (await api.post("/api/esg/connectors/hooks/not-a-hook", content=raw, headers={**h, "X-ESG-Signature": sig})).status_code == 404
    await api.login(LEAD)
    run = (await api.get(f"/api/esg/connectors/{c['id']}/runs/{first.json()['runId']}")).json()
    assert (run["status"], run["trigger"], run["rowsAccepted"]) == ("DONE", "WEBHOOK", 1)
    assert run["filed"][0]["outcome"] == "held" and run["filed"][0]["siteCode"] == "KTW-S08"
    runs = (await api.db.execute(select(EsgConnectorRun).where(EsgConnectorRun.connectorId == c["id"]))).scalars().all()
    assert len(runs) == 1
    await api.login(ADMIN)
    assert (await api.post(f"/api/esg/connectors/{c['id']}/status", json={"status": "PAUSED"})).status_code == 200
    api.headers.pop("Authorization", None)
    paused = await api.post(url, content=raw, headers={**h, "Idempotency-Key": "gw-0002", "X-ESG-Signature": sig})
    assert paused.status_code == 409


async def test_a_failed_run_tells_the_lead_and_keeps_secrets_out(api, monkeypatch, caplog):
    for p in ("USERNAME", "PASSWORD", "PRIVATE_KEY", "HOST_KEY"):
        monkeypatch.delenv(f"ESG_CONN_ERP_SFTP_{p}", raising=False)
    monkeypatch.setenv("ESG_CONN_ERP_SFTP_PASSWORD", "hunter2-not-for-logs")
    caplog.set_level(logging.DEBUG)
    c = await conn(api, ERP)
    r = await api.post(f"/api/esg/connectors/{c['id']}/run")
    assert r.status_code == 200 and r.json()["trigger"] == "MANUAL"
    run = (await api.get(f"/api/esg/connectors/{c['id']}/runs/{r.json()['id']}")).json()
    assert run["status"] == "FAILED" and run["attempt"] == 1 and "server host key" in run["error"] and "ERP_SFTP" in run["error"]
    assert "ESG_" not in run["error"]  # the server's variable names stay off the screen
    lead = (await api.db.execute(select(User).where(User.email == LEAD))).scalar_one()
    note = (await api.db.execute(select(EsgNotification).where(EsgNotification.userId == lead.id, EsgNotification.kind == "CONNECTOR_FAILED"))).scalars().all()
    assert len(note) == 1 and note[0].href == f"/connectors/{c['id']}?run={run['id']}"
    mail = (await api.db.execute(select(EsgOutboxEmail).where(EsgOutboxEmail.dedupeKey == f"connector-failed:{run['id']}:{lead.id}"))).scalar_one()
    assert mail.toAddress == LEAD and mail.status == "HELD"
    d = (await api.get(f"/api/esg/connectors/{c['id']}")).json()
    assert (d["lastRunStatus"], d["failures"]) == ("FAILED", 1)
    audit = (await api.db.execute(select(EsgAuditLog).where(EsgAuditLog.entityId == run["id"], EsgAuditLog.action == "CONNECTOR_RUN_FAILED"))).scalar_one()
    everything = json.dumps([run, audit.detailJson, note[0].body, mail.body, (await api.get(f"/api/esg/connectors/{c['id']}")).text]) + caplog.text
    assert "hunter2" not in everything
    await api.login(ADMIN)
    assert "hunter2" not in (await api.get(f"/api/esg/connectors/{c['id']}")).text


async def test_a_source_that_is_down_is_retried(api, monkeypatch):
    calls: list[set] = []
    body = grn(("7401", "1011", "08.06.2026", "HSD", "3,050", "LTR"))

    def flaky(config, ref, seen):
        calls.append(set(seen))
        if len(calls) < 3:
            raise SourceError("The SFTP server did not answer (TimeoutError).")
        if "GRN_0608.csv|412|1750000000" in seen:
            return []
        return [Fetched("GRN_0608.csv|412|1750000000", body, "table")]

    monkeypatch.setattr(S, "sftp_fetch", flaky)
    c = await conn(api, ERP)
    r = await api.post(f"/api/esg/connectors/{c['id']}/run")
    run = (await api.get(f"/api/esg/connectors/{c['id']}/runs/{r.json()['id']}")).json()
    assert (run["status"], run["attempt"], run["entries"], run["sourceName"]) == ("DONE", 3, {"submitted": 1}, "GRN_0608.csv")
    nothing = (await api.get(f"/api/esg/connectors/{c['id']}/runs/{(await api.post(f'/api/esg/connectors/{c['id']}/run')).json()['id']}")).json()
    assert nothing["status"] == "DONE" and nothing["rowsRead"] == 0 and nothing["sourceName"] == "No new files"
    assert "GRN_0608.csv|412|1750000000" in calls[-1]


async def test_preview_then_publish_and_runs_pin_their_version(api):
    await api.login(LEAD)
    assert (await api.post("/api/esg/connectors/templates", json={"name": "Fuel – test", "libraryKey": "erp_fuel_grn"})).status_code == 403
    await api.login(ADMIN)
    t = (await api.post("/api/esg/connectors/templates", json={"name": "Fuel – test", "libraryKey": "erp_fuel_grn"})).json()
    tid, v1 = t["id"], t["versions"][0]
    assert (v1["version"], v1["status"]) == (1, "DRAFT")
    base = f"/api/esg/connectors/templates/{tid}/versions"
    r = await api.post(f"{base}/{v1['id']}/publish")
    assert r.status_code == 422 and r.json()["detail"]["code"] == "PREVIEW_FIRST"
    missing = (await api.post(f"{base}/{v1['id']}/preview", files={"file": ("x.csv", b"Plant,Posting Date,Material,Quantity\nKTW-S05,01.06.2026,HSD,1\n")})).json()
    assert not missing["ok"] and "Not in the file: UoM." in missing["problems"]
    assert (await api.post(f"{base}/{v1['id']}/publish")).json()["detail"]["code"] == "PREVIEW_FIRST"
    sample = grn(("1", "KTW-S05", "02.06.2026", "HSD", "1,200", "LTR"), ("2", "KTW-S05", "05.06.2026", "HSD", "5", "GAL"))
    p = (await api.post(f"{base}/{v1['id']}/preview", files={"file": ("sample.csv", sample)})).json()
    assert p["ok"] and p["summary"]["accepted"] == 1 and p["summary"]["rejected"] == 1 and p["rows"][1]["errors"][0]["code"] == "BAD_UNIT"
    assert p["groups"][0]["value"] == 1200
    assert (await api.post(f"{base}/{v1['id']}/publish")).status_code == 200

    c = (await api.post("/api/esg/connectors", json={"name": "Fuel workbook – test", "kind": "excel_template", "templateId": tid})).json()
    assert c["status"] == "DRAFT"
    run1 = await upload(api, c["id"], grn(("9", "KTW-S05", "02.06.2026", "HSD", "1200", "LTR")))
    assert run1["templateVersion"] == 1

    spec = {**(await api.get(f"/api/esg/connectors/templates/{tid}")).json()["versions"][0]["spec"], "aggregate": "last"}
    v2 = (await api.post(base, json={"spec": spec, "note": "latest receipt wins"})).json()
    assert (v2["version"], v2["status"]) == (2, "DRAFT")
    assert (await api.post(f"{base}/{v2['id']}/publish")).json()["detail"]["code"] == "PREVIEW_FIRST"
    allbad = grn(("1", "KTW-S05", "02.06.2026", "HSD", "5", "GAL"))
    assert (await api.post(f"{base}/{v2['id']}/preview", files={"file": ("bad.csv", allbad)})).json()["summary"]["accepted"] == 0
    assert (await api.post(f"{base}/{v2['id']}/publish")).json()["detail"]["code"] == "NOTHING_ACCEPTED"
    await api.post(f"{base}/{v2['id']}/preview", files={"file": ("sample.csv", sample)})
    assert (await api.post(base, json={"spec": spec})).json()["preview"] is None  # saving the draft again asks for a new preview
    await api.post(f"{base}/{v2['id']}/preview", files={"file": ("sample.csv", sample)})
    out = (await api.post(f"{base}/{v2['id']}/publish")).json()
    assert out["publishedVersion"] == 2 and [v["status"] for v in out["versions"]] == ["PUBLISHED", "RETIRED"]
    assert (await api.get(f"/api/esg/connectors/{c['id']}/runs/{run1['id']}")).json()["templateVersion"] == 1
    logged = (await api.db.execute(select(EsgAuditLog.action).where(EsgAuditLog.entityId.in_([v1["id"], v2["id"]])))).scalars().all()
    assert logged.count("TEMPLATE_PUBLISH") == 2 and "TEMPLATE_VERSION_SAVE" in logged


async def test_connector_settings_are_checked_and_audited(api, monkeypatch):
    await api.login(ADMIN)
    tpl = next(t for t in (await api.get("/api/esg/connectors/templates")).json()["items"] if t["libraryKey"] == "erp_fuel_grn")
    base = {"name": "ERP – test", "kind": "sftp_csv", "templateId": tpl["id"]}
    assert "secret store" in (await api.post("/api/esg/connectors", json={**base, "config": {"host": "h", "password": "x"}})).json()["detail"]
    assert (await api.post("/api/esg/connectors", json={**base, "kind": "https_pull", "config": {"url": "http://erp.example/x"}})).status_code == 422
    assert (await api.post("/api/esg/connectors", json={**base, "schedule": "61 * * * *"})).status_code == 422
    assert (await api.post("/api/esg/connectors", json={**base, "credentialsRef": "sk-live abc"})).status_code == 422
    c = (await api.post("/api/esg/connectors", json={**base, "config": {"host": "sftp.example.invalid", "path": "/out"}, "credentialsRef": "erp_test"})).json()
    assert (c["status"], c["credentialsRef"]) == ("DRAFT", "ERP_TEST")
    assert (await api.post(f"/api/esg/connectors/{c['id']}/status", json={"status": "ACTIVE"})).status_code == 409  # no schedule yet
    r = await api.patch(f"/api/esg/connectors/{c['id']}", json={"schedule": "0 6 * * 1"})
    assert r.json()["scheduleText"] == "Every Monday at 06:00 IST"
    on = await api.post(f"/api/esg/connectors/{c['id']}/status", json={"status": "ACTIVE"})
    assert on.status_code == 200 and on.json()["nextRunAt"]
    monkeypatch.setenv("ESG_CONN_ERP_TEST_PASSWORD", "s3cret-value")
    d = (await api.get(f"/api/esg/connectors/{c['id']}")).json()
    assert d["credentialsSet"]["PASSWORD"] is True and d["credentialsSet"]["HOST_KEY"] is False and "s3cret" not in json.dumps(d)
    rows = (await api.db.execute(select(EsgAuditLog).where(EsgAuditLog.entityId == c["id"]).order_by(EsgAuditLog.createdAt))).scalars().all()
    assert [x.action for x in rows] == ["CONNECTOR_CREATE", "CONNECTOR_UPDATE", "CONNECTOR_STATUS"]
    assert rows[1].beforeJson == {"schedule": None} and rows[1].afterJson == {"schedule": "0 6 * * 1"}
    await api.login(LEAD)
    assert (await api.patch(f"/api/esg/connectors/{c['id']}", json={"schedule": None})).status_code == 403


async def test_nothing_crosses_companies(api):
    ktw = await conn(api, ERP)
    run_id = (await api.get(f"/api/esg/connectors/{ktw['id']}")).json()["runs"][0]["id"]
    tpl = ktw["template"]["id"]
    page = await conn(api, ERP, PAGE_LEAD)
    assert page["id"] != ktw["id"]
    for url in (f"/api/esg/connectors/{ktw['id']}", f"/api/esg/connectors/{ktw['id']}/runs/{run_id}",
                f"/api/esg/connectors/{ktw['id']}/runs/{run_id}/rejected.csv", f"/api/esg/connectors/templates/{tpl}"):
        assert (await api.get(url)).status_code == 404, url
    r = await api.post(f"/api/esg/connectors/{ktw['id']}/upload", files={"file": ("x.csv", grn(("1", "1005", "03.06.2026", "HSD", "1", "LTR")))})
    assert r.status_code == 404
    assert (await api.post(f"/api/esg/connectors/{ktw['id']}/run")).status_code == 404


async def test_switched_off(api):
    c = await conn(api, METER)
    lead = (await api.db.execute(select(User).where(User.email == LEAD))).scalar_one()
    with tenant(api.db, "KAVERI"):
        await set_flag(api.db, "KAVERI", "ff_connectors", False, lead.id)
        await api.db.commit()
    assert (await api.get("/api/esg/connectors")).status_code == 404
    raw, sig = signed({"rows": [{"meter": "BM7731042", "start": "2026-06-01", "value": "1", "unit": "kWh"}]})
    r = await api.post(c["hookPath"], content=raw, headers={"X-ESG-Signature": sig, "Idempotency-Key": "k"})
    assert r.status_code == 404
    hrms = (await api.db.execute(select(EsgConnector).where(EsgConnector.partition == "KAVERI", EsgConnector.name == HRMS))).scalar_one()
    assert hrms.status == "ACTIVE"
