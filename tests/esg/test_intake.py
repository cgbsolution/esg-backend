"""Bill reading through the API (WS2A): upload, draft with boxes, month split, confirmation
into the review queue, duplicates, the page cap, email-in, accuracy, meters and tenancy.

Unit 08 has the April BESCOM bill read and confirmed by the seed, so its May grid
electricity already holds 15 days. Uploading the May bill completes May and starts June.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
from pathlib import Path

import pytest
from sqlalchemy import select

from app.esg import models as M
from app.esg.models_intake import EsgDocument, EsgExtractionField
from app.models.plant import Plant

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "bills"
MAKER, LEAD, ADMIN = "contributor.s08@ktw.demo", "sustainability.lead@ktw.demo", "esg.admin@ktw.demo"
PAGE_LEAD, PAGE_MAKER = "sustainability.lead@page.demo", "contributor.s08@page.demo"
MAY, JUNE = "ELEC_GRID_KWH|2026-05-01", "ELEC_GRID_KWH|2026-06-01"


@pytest.fixture(autouse=True)
def _files(monkeypatch, tmp_path):
    """Uploads go to a throwaway folder; the seeded pages stay readable for the cross-tenant checks."""
    monkeypatch.setenv("ESG_EVIDENCE_DIR", str(tmp_path))


def bill(name: str) -> bytes:
    return (FIX / name).read_bytes()


async def upload(api, name: str, content: bytes | None = None, **form):
    return await api.post("/api/esg/intake/documents", files={"file": (name, content if content is not None else bill(name), "application/pdf")},
                          data=form)


async def read_may_bill(api) -> dict:
    await api.login(MAKER)
    r = await upload(api, "bescom-ht-2026-05.pdf")
    assert r.status_code == 200, r.text
    d = (await api.get(f"/api/esg/intake/documents/{r.json()['id']}")).json()
    assert d["status"] == "DRAFTED", d
    return d


async def test_bescom_bill_becomes_a_draft_with_boxes_split_by_month(api):
    d = await read_may_bill(api)
    assert (d["docType"], d["issuer"], d["site"]["code"], d["channel"]) == ("ELECTRICITY_BILL", "BESCOM", "KTW-S08", "WEB")
    read = [f for f in d["fields"] if f["value"] is not None]
    assert len(read) >= 10 and all(f["bbox"] and f["page"] == 1 for f in read)
    units = next(f for f in read if f["name"] == "unitsKwh")
    assert units["value"] == 330150 and units["confidence"] >= 0.9 and all(0 <= v <= 1 for v in units["bbox"])
    slip = next(f for f in read if f["name"] == "periodEnd")
    assert slip["value"] == "2026-06-15" and slip["low"]  # printed 15-06-2O26
    codes = {c["code"]: c for c in d["checks"]}
    assert codes["METER_KNOWN"]["level"] == "ok" and codes["TARIFF_RECONCILES"]["level"] == "ok"
    assert codes["LOW_CONFIDENCE"]["detail"]["fields"] == ["periodEnd"]
    assert "May 2026, 16 days" in codes["SPLIT"]["message"] and "Jun 2026, 15 days" in codes["SPLIT"]["message"]
    months = {(x["month"], x["state"]): x for x in d["drafts"]}
    may, june = months[("2026-05-01", "complete")], months[("2026-06-01", "partial")]
    assert (may["value"], may["total"], may["covered"], may["bills"]) == (170400.0, 329520.0, 31, 2)  # 15 days of April's bill + 16 of this one
    assert (june["value"], june["covered"], june["monthDays"]) == (159750.0, 15, 30)
    assert d["promptVersions"] == {"classify": "intake.classify@1", "extract": "intake.extract.ELECTRICITY_BILL@1"} and d["provider"] == "mock"
    png = await api.get(f"/api/esg/intake/documents/{d['id']}/pages/1")
    assert png.status_code == 200 and png.content[:8] == b"\x89PNG\r\n\x1a\n"
    task = (await api.db.execute(select(M.EsgDataTask).where(M.EsgDataTask.id == may["taskId"]))).scalar_one()
    await api.db.refresh(task)
    assert task.status == "OPEN" and task.draftValue == 329520 and task.draftAiFields["origin"] == "ocr"


async def test_confirm_files_submitted_entries_for_the_review_queue(api):
    d = await read_may_bill(api)
    url = f"/api/esg/intake/documents/{d['id']}/confirm"
    r = await api.post(url, json={"submit": [MAY]})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "CHECK_FIELDS" and r.json()["detail"]["fields"] == ["periodEnd"]
    r = await api.post(url, json={"checked": ["periodEnd"], "submit": [MAY]})
    assert r.status_code == 200, r.text
    res = {x["key"]: x for x in r.json()["results"]}
    assert res[MAY]["status"] == "submitted" and not res[MAY]["partial"]
    assert {(x["month"], x["state"]) for x in r.json()["document"]["drafts"]} >= {("2026-05-01", "submitted"), ("2026-06-01", "partial")}
    rec = await api.db.get(M.EsgActivityRecord, res[MAY]["recordId"])
    await api.db.refresh(rec)
    assert (rec.origin, rec.status, rec.value, rec.unit, rec.sourceType) == ("ocr", "SUBMITTED", 329520, "kWh", "BILL")
    assert rec.rawPayloadHash == hashlib.sha256(bill("bescom-ht-2026-05.pdf")).hexdigest() and rec.ingestedById and rec.extractionConfidence == pytest.approx(0.62)
    assert len(rec.aiFieldsJson["documentIds"]) == 2 and rec.aiFieldsJson["fields"]["metricValue"]["value"] == 329520
    assert len(rec.evidenceIds) == 2  # both bills are evidence for May
    kept = (await api.db.execute(select(EsgExtractionField).where(EsgExtractionField.documentId == d["id"]))).scalars().all()
    assert len(kept) >= 10 and not any(k.edited for k in kept) and {k.promptVersion for k in kept} == {"intake.extract.ELECTRICITY_BILL@1"}
    # values are fixed once submitted
    r = await api.post(f"/api/esg/intake/documents/{d['id']}/fields", json={"fields": {"unitsKwh": 1}})
    assert r.status_code == 409
    # the reviewer sees it as read from a bill, with the page and boxes
    await api.login(LEAD)
    q = (await api.get("/api/esg/review", params={"month": "2026-05"})).json()
    item = next(i for i in q["items"] if i["siteCode"] == "KTW-S08" and i["metricCode"] == "ELEC_GRID_KWH")
    assert item["ocr"] and q["counts"]["ocr"] >= 1 and item["worst"] != "BLOCK"
    assert not any(f["rule"] in ("OCR_LOW_CONFIDENCE", "EVIDENCE_VALUE_MISMATCH", "DUPLICATE_EVIDENCE") for f in item["flags"]), item["flags"]
    det = (await api.get(f"/api/esg/review/{item['id']}")).json()
    docs = {x["id"]: x for x in det["documents"]}
    assert d["id"] in docs and docs[d["id"]]["pages"][0]["width"] > 0
    assert any(f["name"] == "unitsKwh" and f["bbox"] for f in docs[d["id"]]["fields"]) and docs[d["id"]]["portion"]["days"] == 16
    # approved, it is calculated, and the result's lineage reaches the entry and, through it, the bill
    r = await api.post(f"/api/esg/review/{item['id']}/approve", json={"comment": "Matches the BESCOM bill for May."})
    assert r.status_code == 200, r.text
    await api.login(ADMIN)
    run = await api.post("/api/esg/calc/run", json={"fys": ["FY 2026-27"], "title": "FY 2026-27 calculation with the May bill"})
    assert run.status_code == 200, run.text
    results = (await api.db.execute(select(M.EsgCalcResult).where(M.EsgCalcResult.runId == run.json()["runId"]))).scalars().all()
    used = [x for x in results if rec.id in (x.inputRecordIds or [])]
    assert used, "no result of the run uses the approved bill entry"
    lin = await api.get(f"/api/esg/calc/results/{used[0].id}/lineage")
    assert lin.status_code == 200, lin.text
    row = next(x for x in lin.json()["records"] if x["id"] == rec.id)
    assert row["origin"] == "ocr" and row["status"] == "APPROVED" and set(row["evidenceIds"]) == set(rec.evidenceIds)
    # the bill uploaded here (the other one is the seeded April-May bill, kept outside this test's folder)
    assert d["evidenceId"] in row["evidenceIds"]
    got = await api.get(f"/api/esg/evidence/{d['evidenceId']}/download")
    assert got.status_code == 200 and got.content == bill("bescom-ht-2026-05.pdf")


async def test_june_is_partial_until_ticked(api):
    d = await read_may_bill(api)
    r = await api.post(f"/api/esg/intake/documents/{d['id']}/confirm", json={"checked": ["periodEnd"], "submit": [MAY, JUNE]})
    res = {x["key"]: x for x in r.json()["results"]}
    assert res[JUNE]["status"] == "submitted" and res[JUNE]["partial"]
    rec = await api.db.get(M.EsgActivityRecord, res[JUNE]["recordId"])
    await api.db.refresh(rec)
    assert rec.value == 159750 and "15 of 30 days" in rec.comment


async def test_a_typed_value_that_differs_from_the_bill_is_blocked(api):
    d = await read_may_bill(api)
    await api.post(f"/api/esg/intake/documents/{d['id']}/fields", json={"checked": ["periodEnd"]})
    may = next(x for x in d["drafts"] if x["month"] == "2026-05-01")
    r = await api.post(f"/api/esg/tasks/{may['taskId']}/submit", json={"value": 300000, "unit": "kWh"})
    assert r.status_code == 200, r.text
    flags = {f["rule"]: f for f in r.json()["flags"]}
    assert flags["EVIDENCE_VALUE_MISMATCH"]["severity"] == "BLOCK" and "3,29,520" in flags["EVIDENCE_VALUE_MISMATCH"]["explanation"]


async def test_an_edited_field_is_recorded_and_redrafts(api):
    d = await read_may_bill(api)
    r = await api.post(f"/api/esg/intake/documents/{d['id']}/fields", json={"fields": {"unitsKwh": "3,31,150"}, "checked": ["periodEnd"]})
    assert r.status_code == 200, r.text
    out = r.json()
    units = next(f for f in out["fields"] if f["name"] == "unitsKwh")
    assert units["value"] == 331150 and units["corrected"] and units["original"] == 330150
    assert next(x for x in out["drafts"] if x["month"] == "2026-05-01")["total"] == round(159120 + 331150 * 16 / 31, 3)
    assert not any(c["code"] == "LOW_CONFIDENCE" for c in out["checks"])
    r = await api.post(f"/api/esg/intake/documents/{d['id']}/confirm", json={"submit": [MAY]})
    assert r.status_code == 200
    row = (await api.db.execute(select(EsgExtractionField).where(EsgExtractionField.documentId == d["id"], EsgExtractionField.field == "unitsKwh"))).scalar_one()
    assert (row.extracted, row.final, row.edited) == ("330150", "331150", True)


async def test_same_file_twice_is_blocked(api):
    await api.login(MAKER)
    r = await upload(api, "bescom-ht-2026-04.pdf")  # the seed uploaded this one
    assert r.status_code == 409
    det = r.json()["detail"]
    assert det["code"] == "DUPLICATE_FILE" and det["existing"]["href"].startswith("/intake/") and det["existing"]["documentId"]
    first = await upload(api, "diesel-hsd-2026-05.pdf")
    assert first.status_code == 200
    again = await upload(api, "copy-of-diesel.pdf", bill("diesel-hsd-2026-05.pdf"))
    assert again.status_code == 409 and again.json()["detail"]["existing"]["documentId"] == first.json()["id"]
    # the entry screen refuses it too, unless the same site attaches the stored copy
    tasks = (await api.get("/api/esg/tasks")).json()["items"]
    june = next(t for t in tasks if t["metricCode"] == "ELEC_GRID_KWH" and t["periodMonth"].startswith("2026-06"))
    url = f"/api/esg/tasks/{june['id']}/evidence"
    files = {"file": ("bescom.pdf", bill("bescom-ht-2026-04.pdf"), "application/pdf")}
    r = await api.post(url, files=files)
    assert r.status_code == 409 and r.json()["detail"]["existing"]["sameSite"] is True
    r = await api.post(url, files=files, data={"attachExisting": "true"})
    assert r.status_code == 200 and r.json()["reattached"]


async def test_page_cap(api):
    from app.esg.params import set_value

    await api.login(MAKER)
    await set_value(api.db, "KAVERI", "OCR_PAGE_CAP", 1, source=None, year=None, note="test", user_id=None)
    await api.db.commit()
    # the cap counts pages read this calendar month: one bill read now reaches it (the sample bills sit on the seed's day)
    assert (await upload(api, "bescom-ht-2026-05.pdf")).status_code == 200
    r = await upload(api, "diesel-hsd-2026-05.pdf")
    assert r.status_code == 429 and r.json()["detail"]["code"] == "PAGE_CAP" and "type the values in" in r.json()["detail"]["message"]
    cfg = (await api.get("/api/esg/intake/config")).json()
    assert cfg["capReached"] and cfg["pageCap"] == 1 and cfg["capMessage"]


async def test_a_photo_without_text_fails_with_a_reason(api):
    from io import BytesIO

    from PIL import Image

    buf = BytesIO()
    Image.new("RGB", (600, 800), "white").save(buf, "JPEG")
    await api.login(MAKER)
    r = await api.post("/api/esg/intake/documents", files={"file": ("photo.jpg", buf.getvalue(), "image/jpeg")}, data={"channel": "CAMERA"})
    assert r.status_code == 200, r.text
    d = (await api.get(f"/api/esg/intake/documents/{r.json()['id']}")).json()
    assert (d["status"], d["errorCode"], d["channel"], d["pageCount"]) == ("FAILED", "NO_TEXT", "CAMERA", 1)
    assert "type the value in" in d["error"]
    r = await api.post(f"/api/esg/intake/documents/{d['id']}/retry", json={"docType": "DIESEL_INVOICE"})
    assert r.status_code == 200
    d = (await api.get(f"/api/esg/intake/documents/{d['id']}")).json()
    assert d["docType"] == "DIESEL_INVOICE" and d["docTypeChosen"] and d["status"] == "FAILED"


async def test_a_chosen_type_skips_classification(api):
    await api.login(MAKER)
    r = await upload(api, "lpg-commercial-2026-05.pdf", docType="LPG_INVOICE", plantId=await _plant(api, "KTW-S08"))
    assert r.status_code == 200
    d = (await api.get(f"/api/esg/intake/documents/{r.json()['id']}")).json()
    assert d["docTypeChosen"] and d["status"] == "DRAFTED" and any(f["name"] == "quantityKg" and f["value"] for f in d["fields"])
    assert "classify" not in d["promptVersions"] and "SITE_MISSING" not in {c["code"] for c in d["checks"]}
    r = await upload(api, "lpg-elsewhere.pdf", bill("png-industrial-2026-05.pdf"), plantId=await _plant(api, "KTW-S06"))
    assert r.status_code == 403  # not a site this contributor enters for


async def _plant(api, code: str) -> str:
    return (await api.db.execute(select(Plant.id).where(Plant.code == code))).scalar_one()


def _signed(body: dict, secret: str = "test-inbound-secret") -> tuple[bytes, dict]:
    raw = json.dumps(body).encode()
    return raw, {"X-ESG-Signature": "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest(), "Content-Type": "application/json"}


def _mail(sender: str, to: str = "bills+ktw@inbound.esg.local", name: str = "diesel-hsd-2026-05.pdf") -> dict:
    return {"to": [to], "from": f"Contributor <{sender}>", "subject": "Diesel invoice",
            "attachments": [{"filename": name, "contentType": "application/pdf", "content": base64.b64encode(bill(name)).decode()}]}


async def test_email_in(api, monkeypatch):
    url = "/api/esg/intake/email"
    api.headers.pop("Authorization", None)
    assert (await api.post(url, json={})).status_code == 503  # not configured
    monkeypatch.setenv("ESG_INBOUND_EMAIL_SECRET", "test-inbound-secret")
    raw, h = _signed(_mail(MAKER))
    assert (await api.post(url, content=raw, headers={**h, "X-ESG-Signature": "sha256=00"})).status_code == 401
    r = await api.post(url, content=raw, headers=h)
    assert r.status_code == 200 and r.json()["accepted"] == 1, r.text
    doc = await api.db.get(EsgDocument, r.json()["files"][0]["documentId"])
    await api.db.refresh(doc)
    assert (doc.partition, doc.channel, doc.senderEmail, doc.status, doc.docType) == ("KAVERI", "EMAIL", MAKER, "DRAFTED", "DIESEL_INVOICE")
    # the same mail again is a duplicate, not a second document
    r = await api.post(url, content=raw, headers=h)
    assert r.json()["accepted"] == 0 and r.json()["files"][0]["status"] == "duplicate"
    # a stranger, or a contributor of the other company, cannot post into this company
    for who in ("someone@example.com", PAGE_MAKER):
        raw2, h2 = _signed(_mail(who, name="lpg-commercial-2026-05.pdf"))
        r = await api.post(url, content=raw2, headers=h2)
        assert r.json() == {"accepted": 0, "reason": "NOT_A_CONTRIBUTOR"}
    raw3, h3 = _signed(_mail(MAKER, to="bills+nobody@inbound.esg.local", name="lpg-commercial-2026-05.pdf"))
    assert (await api.post(url, content=raw3, headers=h3)).json()["reason"] == "UNKNOWN_ADDRESS"


async def test_accuracy_and_meters_for_administrators(api):
    await api.login(MAKER)
    assert (await api.get("/api/esg/intake/accuracy")).status_code == 403
    await api.login(ADMIN)
    acc = (await api.get("/api/esg/intake/accuracy")).json()
    g = next(x for x in acc["groups"] if x["docType"] == "ELECTRICITY_BILL" and x["issuer"] == "BESCOM")
    assert g["documents"] >= 1 and g["rate"] == 1.0 and "intake.extract.ELECTRICITY_BILL@1" in acc["prompts"]
    meters = (await api.get("/api/esg/intake/meters")).json()["items"]
    s08 = next(m for m in meters if m["accountNo"] == "HTB-58213")
    assert s08["siteCode"] == "KTW-S08" and s08["issuer"] == "BESCOM"
    r = await api.post("/api/esg/intake/meters", json={"plantId": s08["plantId"], "kind": "ELECTRICITY", "accountNo": "htb 58213"})
    assert r.status_code == 409
    r = await api.post("/api/esg/intake/meters", json={"plantId": s08["plantId"], "kind": "ELECTRICITY", "accountNo": "HTB-99001", "issuer": "BESCOM"})
    assert r.status_code == 200
    assert (await api.delete(f"/api/esg/intake/meters/{r.json()['id']}")).status_code == 200
    assert not any(m["accountNo"] == "HTB-99001" for m in (await api.get("/api/esg/intake/meters")).json()["items"])


async def test_nothing_crosses_companies(api):
    ktw_doc = (await api.db.execute(select(EsgDocument.id).where(EsgDocument.partition == "KAVERI").limit(1))).scalar_one()
    await api.login(PAGE_LEAD)
    assert (await api.get(f"/api/esg/intake/documents/{ktw_doc}")).status_code == 404
    assert (await api.get(f"/api/esg/intake/documents/{ktw_doc}/pages/1")).status_code == 404
    assert (await api.post(f"/api/esg/intake/documents/{ktw_doc}/confirm", json={})).status_code == 404
    mine = (await api.get("/api/esg/intake/documents", params={"scope": "all"})).json()["items"]
    assert mine and all(x["site"]["code"].startswith("PAGE-") for x in mine if x["site"])
    meters = (await api.get("/api/esg/intake/meters")).json()["items"]
    assert meters and all(m["siteCode"].startswith("PAGE-") for m in meters)
    # the same bill is not a duplicate in the other company
    await api.login(PAGE_MAKER)
    assert (await upload(api, "diesel-hsd-2026-05.pdf")).status_code == 200


async def test_switched_off(api):
    from app.esg.flags import set_flag

    await set_flag(api.db, "KAVERI", "ff_ocr", False, None)
    await api.db.commit()
    await api.login(MAKER)
    r = await api.get("/api/esg/intake/config")
    assert r.status_code == 404 and "switched off" in r.json()["detail"]
    assert (await upload(api, "diesel-hsd-2026-05.pdf")).status_code == 404


def test_inbound_secret_is_never_logged():
    src = (Path(__file__).resolve().parents[2] / "app" / "esg" / "routers" / "intake.py").read_text(encoding="utf-8")
    assert "log." not in src and "print(" not in src
