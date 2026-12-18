"""Supplier portal through the API (WS7), in-process and rolled back.

The acceptance flow: a campaign is launched, the supplier signs in with the
emailed link, saves part of the answers, comes back with a new link, submits
with evidence and attestation; the reviewer sends one answer back, the supplier
sees the comment and resubmits, and acceptance is what changes the partner's
Scope 3 figure. Around it: single-use and expiring links, rate limits, the
mobile code, other partners and other companies, the flag, blocking checks,
reminders over simulated days, the stop-reminders link, translations, versions
and the outbox.
"""

from __future__ import annotations

import re
from datetime import datetime, time, timedelta, timezone

import pytest
from sqlalchemy import select, update

from app.esg import jobs
from app.esg import models as M
from app.esg import notify
from app.esg.flags import set_flag
from app.esg.formatting import IST
from app.esg.models import EsgAuditLog
from app.esg.models_platform import EsgOutboxEmail
from app.esg.models_supplier import (EsgOutboxSms, EsgSupplierAnomaly, EsgSupplierContact, EsgSupplierLoginToken, EsgTranslation)
from app.esg.suppliers import auth
from app.esg.suppliers import templates as T

PROC, ADMIN, LEAD = "procurement.owner@ktw.demo", "esg.admin@ktw.demo", "sustainability.lead@ktw.demo"
PAGE_ADMIN = "esg.admin@page.demo"
H = auth.HEADER
LINK = re.compile(r"/esg-supplier/signin\?t=(sl_[A-Za-z0-9_\-]+)")


@pytest.fixture(autouse=True)
def _files(monkeypatch, tmp_path):
    monkeypatch.setenv("ESG_EVIDENCE_DIR", str(tmp_path))
    monkeypatch.setattr(jobs, "backoff", lambda attempt: 0)


def today():
    return datetime.now(IST).date()


async def fresh(api):
    api.db.expire_all()
    return api.db


async def last_mail(api, to: str, template: str | None = None) -> EsgOutboxEmail:
    db = await fresh(api)
    q = select(EsgOutboxEmail).where(EsgOutboxEmail.toAddress == to)
    if template:
        q = q.where(EsgOutboxEmail.template == template)
    rows = (await db.execute(q.order_by(EsgOutboxEmail.scheduledFor.desc()))).scalars().all()
    assert rows, f"no {template or 'email'} to {to}"
    return rows[0]


def token_in(m: EsgOutboxEmail) -> str:
    hit = LINK.search(m.body)
    assert hit, m.body
    return hit.group(1)


async def open_partner(api) -> dict:
    """A partner of this year with no questionnaire yet."""
    await api.login(PROC)
    r = await api.get("/api/esg/value-chain/partners", params={"flag": "NOT_SENT"})
    assert r.status_code == 200, r.text
    return next(p for p in r.json()["items"] if p["category"] == "FABRIC_MILL")


async def campaign_for(api, partner: dict, email: str, *, locale="kn", due_in=20, mobile=None, **extra) -> tuple[dict, dict]:
    await api.login(PROC)
    c = await api.post("/api/esg/suppliers/contacts", json={"partnerCode": partner["code"], "name": "Test Contact", "email": email,
                                                            "designation": "EHS Head", "locale": locale, **({"mobile": mobile} if mobile else {})})
    assert c.status_code == 200, c.text
    body = {"name": f"Test request {email}", "fy": "FY 2025-26", "dueDate": (today() + timedelta(days=due_in)).isoformat(),
            "filter": {"partnerCodes": [partner["code"]]}, "templateVersion": 2, **extra}  # these flows answer version 2
    r = await api.post("/api/esg/suppliers/campaigns", json=body)
    assert r.status_code == 200, r.text
    cam = r.json()
    assert cam["templateVersion"] == 2 and cam["status"] == "DRAFT"
    r = await api.post(f"/api/esg/suppliers/campaigns/{cam['id']}/launch")
    assert r.status_code == 200, r.text
    assert r.json()["sent"] == 1 and r.json()["emails"] == 1
    return cam, c.json()


async def sign_in(api, token: str, ip="203.0.113.7") -> dict:
    r = await api.post("/api/esg/portal/sp/auth/consume", json={"token": token}, headers={"x-forwarded-for": ip})
    assert r.status_code == 200, r.text
    return r.json()


async def pdf(api, s: str, qid: str, code: str, n: int) -> str:
    r = await api.post(f"/api/esg/portal/sp/requests/{qid}/evidence", headers={H: s}, data={"questionCode": code},
                       files={"file": (f"{code.lower()}.pdf", f"%PDF-1.4\n% {code} {n}\n%%EOF".encode(), "application/pdf")})
    assert r.status_code == 200, r.text
    return r.json()["id"]


REST = [{"questionCode": "S1S2_VERIFIED", "answer": "No"}, {"questionCode": "SHARE_OUTPUT_PCT", "numericValue": 40},
        {"questionCode": "WATER_KL", "numericValue": 51000}, {"questionCode": "HAS_ETP", "answer": "Yes"},
        {"questionCode": "LTIFR", "numericValue": 0.6}, {"questionCode": "WOMEN_PCT", "numericValue": 48},
        {"questionCode": "MIN_WAGE_ALL", "answer": "Yes"}, {"questionCode": "GRIEVANCE", "answer": "Yes"}]


# ── the acceptance flow ─────────────────────────────────────────────────────
async def test_campaign_to_accepted_answers(api):
    p = await open_partner(api)
    email = "flow.contact@supplier.demo"
    cam, contact = await campaign_for(api, p, email)
    invite = await last_mail(api, email, "supplier.invite")
    assert invite.locale == "kn" and "KTW" in invite.subject and invite.sensitive
    assert invite.headersJson["List-Unsubscribe"].startswith("<http") and "reminders?c=" in invite.body

    # the link works once
    s1 = await sign_in(api, token_in(invite))
    qid = s1["next"]
    assert qid and s1["otpRequired"] is False and s1["locale"] == "kn"
    again = await api.post("/api/esg/portal/sp/auth/consume", json={"token": token_in(invite)})
    assert again.status_code == 410 and again.json()["detail"]["code"] == "LINK_USED_OR_EXPIRED"
    s = s1["session"]

    me = (await api.get("/api/esg/portal/sp/me", headers={H: s})).json()
    assert [x["id"] for x in me["requests"]] == [qid] and me["requests"][0]["state"] == "NOT_OPENED"
    r = await api.get(f"/api/esg/portal/sp/requests/{qid}", headers={H: s})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["locale"] == "kn" and d["translation"]["machine"] > 0 and d["template"]["version"] == 2
    assert d["template"]["title"] != T.V2["title"], "Kannada text"
    for internal in ("sharePct", "spendInr", "auditFindingSummary", "tokenHash", "PEER", "median"):
        assert internal not in r.text

    # partial save, kg converted to tonnes, a bad choice refused
    r = await api.put(f"/api/esg/portal/sp/requests/{qid}/answers", headers={H: s}, json={"items": [
        {"questionCode": "S1S2_TCO2E", "numericValue": 1234500, "unit": "kgCO2e"},
        {"questionCode": "RENEWABLE_PCT", "numericValue": 22},
        {"questionCode": "SOCIAL_AUDIT", "answer": "ISO 9001"}]})
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "IN_PROGRESS" and r.json()["rejected"] == [{"questionCode": "SOCIAL_AUDIT", "problem": "choose"}]
    db = await fresh(api)
    s12 = (await db.execute(select(M.SupplierResponse).where(M.SupplierResponse.questionnaireId == qid,
                                                            M.SupplierResponse.questionCode == "S1S2_TCO2E"))).scalar_one()
    assert s12.numericValue == pytest.approx(1234.5) and s12.enteredValue == 1234500 and s12.enteredUnit == "kgCO2e" and s12.isDraft
    # a draft is not seen inside the company
    det = (await api.get(f"/api/esg/value-chain/partners/{p['id']}")).json()
    assert next(x for x in det["questionnaires"] if x["id"] == qid)["answers"] == []

    # next day: a new sign-in link, the draft is still there
    await api.post("/api/esg/portal/sp/auth/logout", headers={H: s})
    assert (await api.get("/api/esg/portal/sp/me", headers={H: s})).status_code == 401
    r = await api.post("/api/esg/portal/sp/auth/request", json={"email": email.upper()})
    assert r.status_code == 200 and r.json()["sent"] is True
    s = (await sign_in(api, token_in(await last_mail(api, email, "supplier.sign_in"))))["session"]
    d = (await api.get(f"/api/esg/portal/sp/requests/{qid}", headers={H: s})).json()
    saved = {a["questionCode"]: a for a in d["answers"]}
    assert saved["S1S2_TCO2E"]["numericValue"] == 1234500 and saved["S1S2_TCO2E"]["unit"] == "kgCO2e"

    # submit: refused until complete and attested
    r = await api.post(f"/api/esg/portal/sp/requests/{qid}/submit", headers={H: s},
                       json={"name": "Test Contact", "designation": "EHS Head", "agreed": True})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "INCOMPLETE"
    assert {"questionCode": "S1S2_TCO2E", "problem": "evidence"} in [{k: x[k] for k in ("questionCode", "problem")} for x in r.json()["detail"]["problems"]]
    ev = {c: await pdf(api, s, qid, c, i) for i, c in enumerate(["S1S2_TCO2E", "WASTEWATER_COMPLIANT", "MRSL_CONFORMANCE", "CHILD_FORCED_POLICY"])}
    items = REST + [{"questionCode": "S1S2_TCO2E", "numericValue": 1234500, "unit": "kgCO2e", "evidenceId": ev["S1S2_TCO2E"]},
                    {"questionCode": "WASTEWATER_COMPLIANT", "answer": "Yes", "evidenceId": ev["WASTEWATER_COMPLIANT"]},
                    {"questionCode": "MRSL_CONFORMANCE", "answer": "Yes", "evidenceId": ev["MRSL_CONFORMANCE"]},
                    {"questionCode": "CHILD_FORCED_POLICY", "answer": "Yes", "evidenceId": ev["CHILD_FORCED_POLICY"]}]
    assert (await api.put(f"/api/esg/portal/sp/requests/{qid}/answers", headers={H: s}, json={"items": items})).json()["problems"] == []
    r = await api.post(f"/api/esg/portal/sp/requests/{qid}/submit", headers={H: s}, json={"name": "Test Contact", "designation": "", "agreed": True})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "ATTESTATION"
    r = await api.post(f"/api/esg/portal/sp/requests/{qid}/submit", headers={H: s, "x-forwarded-for": "198.51.100.23"},
                       json={"name": "Test Contact", "designation": "EHS Head", "agreed": True})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "RESPONDED" and r.json()["round"] == 1
    assert (await api.put(f"/api/esg/portal/sp/requests/{qid}/answers", headers={H: s}, json={"items": REST[:1]})).status_code == 409
    db = await fresh(api)
    q = await db.get(M.SupplierQuestionnaire, qid)
    assert q.attestName == "Test Contact" and q.attestIp == "198.51.100.23" and q.attestedAt is not None
    partner = await db.get(M.ValueChainPartner, p["id"])
    assert partner.scope3EmissionsTco2e is None, "nothing is used before review"

    # the review queue: one answer sent back with a comment
    await api.login(PROC)
    queue = (await api.get("/api/esg/suppliers/review")).json()
    assert qid in [x["questionnaireId"] for x in queue["items"]]
    det = (await api.get(f"/api/esg/suppliers/review/{qid}")).json()
    assert det["attestation"]["ip"] == "198.51.100.23" and det["state"] == "SUBMITTED"
    r = await api.post(f"/api/esg/suppliers/review/{qid}/return",
                       json={"fields": [{"questionCode": "WATER_KL", "comment": "Please include the tanker water you bought in May."}],
                             "message": "One figure to check."})
    assert r.status_code == 200 and r.json()["status"] == "RETURNED"
    back = await last_mail(api, email, "supplier.returned")
    assert "tanker" in back.body and LINK.search(back.body)

    # the supplier sees the comment and resubmits
    s = (await sign_in(api, token_in(back)))["session"]
    d = (await api.get(f"/api/esg/portal/sp/requests/{qid}", headers={H: s})).json()
    assert d["state"] == "RETURNED" and d["editable"] and d["reviewNote"] == "One figure to check."
    water = next(a for a in d["answers"] if a["questionCode"] == "WATER_KL")
    assert water["reviewStatus"] == "RETURNED" and "tanker" in water["reviewComment"]
    assert all(a["reviewComment"] is None for a in d["answers"] if a["questionCode"] != "WATER_KL")
    await api.put(f"/api/esg/portal/sp/requests/{qid}/answers", headers={H: s}, json={"items": [
        {"questionCode": "WATER_KL", "numericValue": 53500, "unit": "m³"}]})
    r = await api.post(f"/api/esg/portal/sp/requests/{qid}/submit", headers={H: s},
                       json={"name": "Test Contact", "designation": "EHS Head", "agreed": True})
    assert r.status_code == 200 and r.json()["round"] == 2

    # acceptance applies the supplier figure and, the year being issued, asks for a restatement
    await api.login(PROC)
    r = await api.post(f"/api/esg/suppliers/review/{qid}/accept", json={"comment": "Thank you."})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["status"] == "REVIEWED" and out["scope3"]["after"] == pytest.approx(493.8) and out["scope3"]["restatementNeeded"]
    db = await fresh(api)
    assert (await db.get(M.ValueChainPartner, p["id"])).scope3EmissionsTco2e == pytest.approx(493.8)
    # each issued figure the new total moves is flagged the way a factor change is, and waits for a restatement
    flags = (await db.execute(select(M.EsgDisclosureFlag).where(M.EsgDisclosureFlag.refId == qid))).scalars().all()
    c1 = next(f for f in flags if f.resultCode == "GHG_S3_C1")
    assert {f.reason for f in flags} == {"SCOPE3_DATA"} and c1.fy == "FY 2025-26" and c1.afterValue != c1.beforeValue
    assert {f.resultCode for f in flags} >= {"GHG_S3_C1", "GHG_S3_TOTAL"} and out["scope3"]["resultsChanged"] >= len(flags)
    pending = (await api.get("/api/esg/calc/pending")).json()
    assert pending["restatementRequired"] and any(c["reason"] == "SCOPE3_DATA" and c["refId"] == qid for c in pending["changes"])
    log = (await db.execute(select(EsgAuditLog).where(EsgAuditLog.entityId == p["id"], EsgAuditLog.action == "SUPPLIER_SCOPE3_SET"))).scalar_one()
    # WS4: the change also records where the figure came from and whether it was verified
    assert log.beforeJson == {"scope3EmissionsTco2e": None, "scope3Source": None, "scope3Verified": False, "scope3SourceRef": None}
    assert log.afterJson == {"scope3EmissionsTco2e": pytest.approx(493.8), "scope3Source": "supplier_portal", "scope3Verified": False,
                             "scope3SourceRef": f"questionnaire:{qid}"}
    me = await api.get("/api/esg/portal/sp/me", headers={H: (await sign_in(api, await new_link(api, email)))["session"]})
    assert me.json()["requests"][0]["state"] == "ACCEPTED"


async def new_link(api, email: str) -> str:
    await api.post("/api/esg/portal/sp/auth/request", json={"email": email}, headers={"x-forwarded-for": "192.0.2.50"})
    return token_in(await last_mail(api, email, "supplier.sign_in"))


# ── sign-in ─────────────────────────────────────────────────────────────────
async def test_link_expires_and_unknown_addresses_look_the_same(api):
    p = await open_partner(api)
    await campaign_for(api, p, "expiry@supplier.demo")
    tok = token_in(await last_mail(api, "expiry@supplier.demo", "supplier.invite"))
    db = await fresh(api)
    await db.execute(update(EsgSupplierLoginToken).values(expiresAt=datetime.now(timezone.utc) - timedelta(minutes=1)))
    await db.flush()
    r = await api.post("/api/esg/portal/sp/auth/consume", json={"token": tok})
    assert r.status_code == 410
    for bad in ("", "sl_nope", "x" * 250):
        assert (await api.post("/api/esg/portal/sp/auth/consume", json={"token": bad})).status_code in (410, 422)
    a = await api.post("/api/esg/portal/sp/auth/request", json={"email": "nobody@nowhere.demo"})
    b = await api.post("/api/esg/portal/sp/auth/request", json={"email": "expiry@supplier.demo"})
    assert a.status_code == b.status_code == 200 and a.json() == b.json()


async def test_rate_limits(api):
    p = await open_partner(api)
    await campaign_for(api, p, "limits@supplier.demo")
    codes = [(await api.post("/api/esg/portal/sp/auth/request", json={"email": "limits@supplier.demo"},
                             headers={"x-forwarded-for": f"192.0.2.{i}"})).status_code for i in range(4)]
    assert codes == [200, 200, 200, 429], "three links per address in 15 minutes"
    codes = [(await api.post("/api/esg/portal/sp/auth/request", json={"email": f"x{i}@nowhere.demo"},
                             headers={"x-forwarded-for": "198.51.100.99"})).status_code for i in range(11)]
    assert codes[:10] == [200] * 10 and codes[10] == 429, "ten requests per address in 15 minutes"
    codes = [(await api.post("/api/esg/portal/sp/auth/consume", json={"token": f"sl_guess{i}"},
                             headers={"x-forwarded-for": "198.51.100.77"})).status_code for i in range(21)]
    assert set(codes[:20]) == {410} and codes[20] == 429, "twenty link uses per address"
    # a forwarded address is believed only from our own web server
    from app.esg.routers.supplier_portal import supplier_ip
    from starlette.requests import Request
    req = Request({"type": "http", "client": ("10.1.2.3", 5000), "headers": [(b"x-forwarded-for", b"6.6.6.6")]})
    assert supplier_ip(req) == "10.1.2.3"


async def test_mobile_code(api):
    await api.login(ADMIN)
    assert (await api.put("/api/esg/suppliers/settings", json={"otp": True})).json()["otp"] is True
    p = await open_partner(api)
    await campaign_for(api, p, "otp@supplier.demo", mobile="+919000099001")
    s = await sign_in(api, token_in(await last_mail(api, "otp@supplier.demo", "supplier.invite")))
    assert s["otpRequired"] and s["mobileHint"].endswith("9001")
    me = await api.get("/api/esg/portal/sp/me", headers={H: s["session"]})
    assert me.status_code == 401 and me.json()["detail"]["code"] == "OTP_REQUIRED"
    db = await fresh(api)
    sms = (await db.execute(select(EsgOutboxSms).order_by(EsgOutboxSms.createdAt.desc()))).scalars().first()
    code = re.match(r"(\d{6}) ", sms.body).group(1)
    wrong = "000000" if code != "000000" else "111111"
    r = await api.post("/api/esg/portal/sp/auth/otp", headers={H: s["session"]}, json={"code": wrong})
    assert r.status_code == 400 and "4 tries left" in r.json()["detail"]["message"]
    r = await api.post("/api/esg/portal/sp/auth/otp", headers={H: s["session"]}, json={"code": code})
    assert r.status_code == 200
    assert (await api.get("/api/esg/portal/sp/me", headers={H: s["session"]})).status_code == 200
    # five wrong codes lock it, the right one then too
    s2 = await sign_in(api, await new_link(api, "otp@supplier.demo"))
    db = await fresh(api)
    sms = (await db.execute(select(EsgOutboxSms).order_by(EsgOutboxSms.createdAt.desc()))).scalars().first()
    code = re.match(r"(\d{6}) ", sms.body).group(1)
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(5):
        await api.post("/api/esg/portal/sp/auth/otp", headers={H: s2["session"]}, json={"code": wrong})
    r = await api.post("/api/esg/portal/sp/auth/otp", headers={H: s2["session"]}, json={"code": code})
    assert r.status_code == 429 and r.json()["detail"]["code"] == "OTP_LOCKED"


# ── only their own ─────────────────────────────────────────────────────────
async def test_supplier_sees_only_their_own_requests(api):
    p = await open_partner(api)
    await campaign_for(api, p, "own@supplier.demo")
    s = (await sign_in(api, token_in(await last_mail(api, "own@supplier.demo", "supplier.invite"))))["session"]
    db = await fresh(api)
    other = (await db.execute(select(M.SupplierQuestionnaire).where(M.SupplierQuestionnaire.partition == "KAVERI",
                                                                    M.SupplierQuestionnaire.partnerId != p["id"]))).scalars().first()
    page = (await db.execute(select(M.SupplierQuestionnaire).where(M.SupplierQuestionnaire.partition == "PAGE_DEMO"))).scalars().first()
    other_id, page_id = other.id, page.id
    for qid in (other_id, page_id, "nope"):
        for call in (api.get(f"/api/esg/portal/sp/requests/{qid}", headers={H: s}),
                     api.put(f"/api/esg/portal/sp/requests/{qid}/answers", headers={H: s}, json={"items": []}),
                     api.get(f"/api/esg/portal/sp/requests/{qid}/scorecard", headers={H: s})):
            assert (await call).status_code == 404
    assert (await api.get("/api/esg/portal/sp/me")).status_code == 401
    assert (await api.get("/api/esg/portal/sp/me", headers={H: "ss_forged"})).status_code == 401
    # another company's staff cannot see this company's supplier work
    await api.login(PAGE_ADMIN)
    db = await fresh(api)
    cam = (await db.execute(select(M.SupplierQuestionnaire.campaignId).where(M.SupplierQuestionnaire.partnerId == p["id"]))).scalar_one()
    assert (await api.get(f"/api/esg/suppliers/campaigns/{cam}")).status_code == 404
    assert (await api.get(f"/api/esg/suppliers/review/{other_id}")).status_code == 404
    assert all(i["partnerCode"] != p["code"] for i in (await api.get("/api/esg/suppliers/contacts")).json()["items"]
               if i["email"] == "own@supplier.demo")


async def test_flag_off_closes_both_sides(api):
    p = await open_partner(api)
    await campaign_for(api, p, "flag@supplier.demo")
    s = (await sign_in(api, token_in(await last_mail(api, "flag@supplier.demo", "supplier.invite"))))["session"]
    await set_flag(api.db, "KAVERI", "ff_supplier_portal", False, None)
    await api.db.flush()
    assert (await api.get("/api/esg/portal/sp/me", headers={H: s})).status_code == 401
    await api.login(PROC)
    assert (await api.get("/api/esg/suppliers/campaigns")).status_code == 404
    n = (await fresh(api)).execute(select(EsgOutboxEmail).where(EsgOutboxEmail.toAddress == "flag@supplier.demo"))
    before = len((await n).scalars().all())
    await api.post("/api/esg/portal/sp/auth/request", json={"email": "flag@supplier.demo"})
    after = len((await (await fresh(api)).execute(select(EsgOutboxEmail).where(EsgOutboxEmail.toAddress == "flag@supplier.demo"))).scalars().all())
    assert after == before, "no link while the portal is off"


# ── review rules ────────────────────────────────────────────────────────────
async def test_blocking_check_needs_reason_and_justification(api):
    await api.login(PROC)
    queue = (await api.get("/api/esg/suppliers/review")).json()
    blocked = [x for x in queue["items"] if x["blocking"]]
    assert len(blocked) >= 2, "seed leaves an audit contradiction and an order-of-magnitude flag waiting"
    qid = blocked[0]["questionnaireId"]
    r = await api.post(f"/api/esg/suppliers/review/{qid}/accept", json={})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "JUSTIFICATION_REQUIRED"
    r = await api.post(f"/api/esg/suppliers/review/{qid}/accept", json={"reasonCode": "VERIFIED_WITH_SITE", "justification": "too short"})
    assert r.status_code == 422
    r = await api.post(f"/api/esg/suppliers/review/{qid}/accept",
                       json={"reasonCode": "VERIFIED_WITH_SITE", "justification": "Checked the latest consent report with the plant head on a call."})
    assert r.status_code == 200, r.text
    db = await fresh(api)
    rows = (await db.execute(select(EsgSupplierAnomaly).where(EsgSupplierAnomaly.questionnaireId == qid))).scalars().all()
    assert rows and all(a.status == "OVERRIDDEN" for a in rows)
    assert all(a.reasonCode == "VERIFIED_WITH_SITE" and "consent report" in a.justification for a in rows)
    log = (await db.execute(select(EsgAuditLog).where(EsgAuditLog.entityId == qid, EsgAuditLog.action == "QUESTIONNAIRE_ACCEPT"))).scalar_one()
    assert log.reason.startswith("Verified with site") and log.afterJson == {"status": "REVIEWED"}
    assert (await api.post(f"/api/esg/suppliers/review/{qid}/accept", json={})).status_code == 409


async def test_value_chain_figures_use_accepted_answers_only(api):
    await api.login(PROC)
    up = (await api.get("/api/esg/value-chain/brsr")).json()["upstream"]
    assert up["respondents"] == 4 and up["awaitingReview"] == 3  # the fourth answer was sent back (seed/gap/polish.py)
    # a 2% partner's answer (the waiting ones carry a blocking check, so the reviewer gives a reason)
    queue = (await api.get("/api/esg/suppliers/review", params={"fy": "FY 2025-26"})).json()
    item = next(x for x in queue["items"] if x["partnerCode"] == "VCP-001")
    body = {"reasonCode": "VERIFIED_WITH_SITE", "justification": "Checked the figures with the supplier's plant head on a call."} \
        if item["blocking"] else {}
    r = await api.post(f"/api/esg/suppliers/review/{item['questionnaireId']}/accept", json=body)
    assert r.status_code == 200, r.text
    up = (await api.get("/api/esg/value-chain/brsr")).json()["upstream"]
    assert up["respondents"] == 5 and up["awaitingReview"] == 2


async def test_accepted_partner_is_not_asked_again(api):
    """A new campaign skips a partner whose answers for the year are already accepted."""
    await api.login(PROC)
    done = next(x for x in (await api.get("/api/esg/suppliers/review", params={"state": "ACCEPTED"})).json()["items"] if x["fy"] == "FY 2025-26")
    body = {"name": "Ask again", "fy": "FY 2025-26", "dueDate": (today() + timedelta(days=20)).isoformat(),
            "filter": {"partnerCodes": [done["partnerCode"]]}}
    cam = (await api.post("/api/esg/suppliers/campaigns", json=body)).json()
    r = await api.post(f"/api/esg/suppliers/campaigns/{cam['id']}/launch")
    assert r.status_code == 200, r.text
    assert r.json()["alreadyAccepted"] == [done["partnerCode"]] and r.json()["sent"] == 0 and r.json()["emails"] == 0


async def test_legacy_link_goes_through_review(api):
    """A link sent before the portal: submitting checks the answers, reviewing applies the figure."""
    await api.login(PROC)
    items = (await api.get("/api/esg/value-chain/partners", params={"flag": "NOT_SENT"})).json()["items"]
    p = items[0]
    sent = (await api.post(f"/api/esg/value-chain/partners/{p['id']}/questionnaire", json={})).json()
    answers = [{"questionCode": "S1S2_TCO2E", "numericValue": 1234.5}, {"questionCode": "RENEWABLE_PCT", "numericValue": 22},
               {"questionCode": "WATER_KL", "numericValue": 51000}, {"questionCode": "WASTEWATER_COMPLIANT", "answer": "Yes"},
               {"questionCode": "MRSL_CONFORMANCE", "answer": "Yes"}, {"questionCode": "LTIFR", "numericValue": 0.6},
               {"questionCode": "WOMEN_PCT", "numericValue": 48}]
    r = await api.post(f"/api/esg/portal/supplier/{sent['token']}/submit", json={"answers": answers})
    assert r.status_code == 200, r.text
    det = (await api.get(f"/api/esg/value-chain/partners/{p['id']}")).json()
    assert det["partner"]["supplierScope3Tco2e"] is None
    assert {a["reviewStatus"] for a in next(q for q in det["questionnaires"] if q["id"] == sent["id"])["answers"]} == {"PENDING"}
    r = await api.post(f"/api/esg/value-chain/questionnaires/{sent['id']}/review", json={"note": "ok"})
    assert r.status_code == 200 and r.json()["status"] == "REVIEWED"
    det = (await api.get(f"/api/esg/value-chain/partners/{p['id']}")).json()
    assert det["partner"]["supplierScope3Tco2e"] == 1234.5
    assert next(q for q in det["questionnaires"] if q["id"] == sent["id"])["review"]["note"] == "ok"
    assert (await api.post(f"/api/esg/portal/supplier/{sent['token']}/submit", json={"answers": answers})).status_code == 409
    assert (await api.get(f"/api/esg/portal/supplier/{sent['token']}")).json()["editable"] is False


# ── reminders over simulated days ───────────────────────────────────────────
async def test_reminders_fire_on_schedule(api):
    p = await open_partner(api)
    await api.login(PROC)
    lead = (await api.get("/api/esg/suppliers/people")).json()["items"]
    manager = next(u for u in lead if u["email"] == PROC)
    cam, contact = await campaign_for(api, p, "remind@supplier.demo", locale="ta", due_in=16, managers={"FABRIC_MILL": manager["id"]})
    db = await fresh(api)
    qid = (await db.execute(select(M.SupplierQuestionnaire.id).where(M.SupplierQuestionnaire.campaignId == cam["id"]))).scalar_one()
    due = today() + timedelta(days=16)
    for offset in range(1, 32):  # tomorrow to 15 days late, at the 09:30 IST slot, each day run twice
        day = today() + timedelta(days=offset)
        slot = datetime.combine(day, time(9, 30), IST)
        assert jobs.cron_matches("30 9 * * *", slot) and jobs.last_due("30 9 * * *", slot + timedelta(minutes=20)) == slot
        for _ in range(2):
            run = await jobs.run("supplier.reminders", {"partition": "KAVERI"}, now=slot, key=f"supplier.reminders@{slot.isoformat()}")
            assert run.status == "DONE", run.error
    db = await fresh(api)
    mails = (await db.execute(select(EsgOutboxEmail).where(EsgOutboxEmail.refId == qid).order_by(EsgOutboxEmail.scheduledFor))).scalars().all()
    to_supplier = [(m.template, (m.scheduledFor.astimezone(IST).date() - due).days) for m in mails if m.toAddress == "remind@supplier.demo"
                   and m.template != "supplier.invite"]
    assert to_supplier == [("supplier.reminder", -14), ("supplier.reminder", -7), ("supplier.reminder", -2),
                           ("supplier.overdue", 1), ("supplier.overdue", 8), ("supplier.overdue", 15)]
    assert all(m.locale == "ta" and m.headersJson.get("List-Unsubscribe") for m in mails if m.toAddress == "remind@supplier.demo")
    esc = [(m.toAddress, (m.scheduledFor.astimezone(IST).date() - due).days) for m in mails if m.template == "supplier.escalation"]
    assert esc == [(PROC, 1), (PROC, 8), (PROC, 15)]


async def test_stop_reminders_link(api):
    p = await open_partner(api)
    cam, contact = await campaign_for(api, p, "stop@supplier.demo", due_in=3)
    assert (await api.post("/api/esg/portal/sp/reminders", json={"c": contact["id"], "s": "forged"})).status_code == 404
    r = await api.post("/api/esg/portal/sp/reminders", json={"c": contact["id"], "s": auth.optout_sig(contact["id"])})
    assert r.status_code == 200 and r.json()["remindersOff"] is True
    slot = datetime.combine(today() + timedelta(days=1), time(9, 30), IST)  # T-2
    await jobs.run("supplier.reminders", {"partition": "KAVERI"}, now=slot)
    db = await fresh(api)
    assert not (await db.execute(select(EsgOutboxEmail).where(EsgOutboxEmail.toAddress == "stop@supplier.demo",
                                                             EsgOutboxEmail.template == "supplier.reminder"))).scalars().all()
    c = (await db.execute(select(EsgSupplierContact).where(EsgSupplierContact.id == contact["id"]))).scalar_one()
    assert c.remindersOff and c.remindersOffAt is not None


# ── versions, translations, outbox ──────────────────────────────────────────
async def test_versions_and_translations(api):
    await api.login(PROC)
    assert (await api.post("/api/esg/suppliers/templates/BRSR_CORE_LITE_APPAREL", json={"definition": T.V2})).status_code == 403
    await api.login(ADMIN)
    bad = dict(T.V2, sections=[])
    assert (await api.post("/api/esg/suppliers/templates/BRSR_CORE_LITE_APPAREL", json={"definition": bad})).status_code == 422
    v3 = {**T.V2, "title": "BRSR Core value-chain questionnaire (apparel, 2027)"}
    r = await api.post("/api/esg/suppliers/templates/BRSR_CORE_LITE_APPAREL", json={"definition": v3, "note": "New title"})
    ver = r.json()["version"]  # after the built-in versions (3 asks about all nine BRSR Core attributes)
    assert r.status_code == 200 and ver == T.LATEST + 1 and r.json()["status"] == "DRAFT"
    assert (await api.post(f"/api/esg/suppliers/templates/BRSR_CORE_LITE_APPAREL/{ver}/publish")).json()["status"] == "PUBLISHED"
    assert (await api.post(f"/api/esg/suppliers/templates/BRSR_CORE_LITE_APPAREL/{ver}/publish")).status_code == 409
    tr = (await api.get("/api/esg/suppliers/translations", params={"version": ver, "locale": "kn"})).json()
    assert tr["summary"].get("STALE") == 1 and tr["summary"]["MACHINE_DRAFT"] == len(tr["items"]) - 1, "only the changed title needs a new draft"
    r = await api.post("/api/esg/suppliers/translations/draft", json={"version": ver, "locales": ["kn"]})
    assert r.status_code == 200 and r.json()["kn"]["leftInEnglish"] == 1, "the offline stand-in only knows the built-in text"
    r = await api.put("/api/esg/suppliers/translations", json={"version": ver, "key": "title", "locale": "kn",
                                                              "text": "BRSR Core ಮೌಲ್ಯ ಸರಪಳಿ ಪ್ರಶ್ನಾವಳಿ (ಉಡುಪು, 2027)"})
    assert r.status_code == 200 and r.json()["status"] == "REVIEWED"
    db = await fresh(api)
    row = (await db.execute(select(EsgTranslation).where(EsgTranslation.partition == "KAVERI", EsgTranslation.key == "title",
                                                        EsgTranslation.locale == "kn"))).scalar_one()
    assert row.sourceHash == T.source_hash(v3["title"]) and row.reviewedById
    from app.esg.models_platform import EsgAiCall
    assert (await db.execute(select(EsgAiCall).where(EsgAiCall.purpose == "supplier.translate", EsgAiCall.partition == "KAVERI"))).scalars().first()


async def test_outbox_hides_links_once_mail_can_be_sent(api, monkeypatch):
    p = await open_partner(api)
    await campaign_for(api, p, "outbox@supplier.demo")
    mid = (await last_mail(api, "outbox@supplier.demo", "supplier.invite")).id
    await api.login(ADMIN)
    assert "signin?t=sl_" in (await api.get(f"/api/esg/admin/outbox/{mid}")).json()["body"], "local demo: the link is readable"
    monkeypatch.setenv("ESG_SMTP_HOST", "smtp.invalid")
    monkeypatch.setenv("ESG_MAIL_FROM", "esg@ktw.demo")
    shown = (await api.get(f"/api/esg/admin/outbox/{mid}")).json()
    assert shown["hidden"] and "sl_" not in shown["body"]
    sent = []
    monkeypatch.setattr(notify, "_send", lambda msgs: sent.extend(msgs))
    async with api.maker() as s:
        await notify.send_outbox(s, datetime.now(timezone.utc) + timedelta(minutes=1), {})
        await s.commit()
    mine = [x for x in sent if x["To"] == "outbox@supplier.demo"]
    assert mine and mine[0]["List-Unsubscribe"].startswith("<http") and "sl_" in mine[0].get_content()
    db = await fresh(api)
    after = await db.get(EsgOutboxEmail, mid)
    assert after.status == "SENT" and "sl_" not in after.body
