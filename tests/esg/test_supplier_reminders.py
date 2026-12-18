"""Supplier reminders that catch up, the in-process schedule, and the questionnaire
that asks about all nine BRSR Core attributes.

The rules are pure and tested directly; the rest runs in-process against the
seeded database and is rolled back.
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update

from app.esg import jobs
from app.esg import models as M
from app.esg.formatting import IST
from app.esg.jobs import scheduler
from app.esg.models_platform import EsgJobRun, EsgOutboxEmail
from app.esg.models_supplier import EsgSupplierCampaign
from app.esg.suppliers import service as S
from app.esg.suppliers import templates as T
from app.esg.suppliers.glossary import DRAFTS

PROC = "procurement.owner@ktw.demo"
LINK = re.compile(r"/esg-supplier/signin\?t=(sl_[A-Za-z0-9_\-]+)")
UTC = timezone.utc


@pytest.fixture(autouse=True)
def _quick(monkeypatch, tmp_path):
    monkeypatch.setenv("ESG_EVIDENCE_DIR", str(tmp_path))
    monkeypatch.setattr(jobs, "backoff", lambda attempt: 0)


def cam_of(days=(14, 7, 2), every=7):
    return SimpleNamespace(reminderDaysJson=list(days), overdueEveryDays=every)


def daily(cam, due: date, start: int, stop: int, last: date | None) -> dict[int, tuple]:
    """Run the rule once a day from due+start to due+stop, as the job does; what was sent, by day."""
    sent = {}
    for d in range(start, stop + 1):
        v = S.reminder_due(cam, due, due + timedelta(days=d), last)
        if v:
            sent[d], last = v, due + timedelta(days=d)
    return sent


# ── the rules ───────────────────────────────────────────────────────────────
def test_catch_up_before_the_due_date():
    due = date(2027, 3, 31)
    # the job did not run until 10 days before: the 14-day reminder is owed once, then the rest on time
    sent = daily(cam_of(), due, -10, -1, last=due - timedelta(days=40))
    assert sent == {-10: ("reminder", 10), -7: ("reminder", 7), -2: ("reminder", 2)}
    # nothing before the first threshold, and nothing right after the invitation
    assert S.reminder_due(cam_of(), due, due - timedelta(days=20), due - timedelta(days=40)) is None
    assert S.reminder_due(cam_of(), due, due - timedelta(days=9), due - timedelta(days=9)) is None, "invited today"
    # a reminder sent by hand after a threshold passed counts: no second one for that threshold
    assert S.reminder_due(cam_of(), due, due - timedelta(days=5), due - timedelta(days=6)) is None
    assert S.reminder_due(cam_of(), due, due - timedelta(days=5), due - timedelta(days=8)) == ("reminder", 5)


def test_catch_up_when_overdue():
    # the finding: due 31 July, 139 days late, reminders every 7 days, none ever sent
    due = date(2026, 7, 31)
    today = due + timedelta(days=139)
    assert S.reminder_due(cam_of(), due, today, last=date(2026, 6, 15)) == ("overdue", 139)
    sent = daily(cam_of(), due, 139, 160, last=date(2026, 6, 15))
    assert list(sent) == [139, 146, 153, 160]
    # the first day late always sends (the last reminder was before the due date) ...
    assert S.reminder_due(cam_of(), due, due + timedelta(days=1), due - timedelta(days=2)) == ("overdue", 1)
    # ... then not again within the interval
    assert S.reminder_due(cam_of(every=3), due, due + timedelta(days=3), due + timedelta(days=1)) is None
    assert S.reminder_due(cam_of(every=3), due, due + timedelta(days=4), due + timedelta(days=1)) == ("overdue", 4)


def test_no_double_send_on_the_same_day():
    due = date(2027, 1, 31)
    for day in (-14, -7, 1, 8):
        today = due + timedelta(days=day)
        assert S.reminder_due(cam_of(), due, today, today) is None, day


def test_escalation_follows_the_overdue_interval():
    due, cam = date(2027, 1, 31), SimpleNamespace(overdueEveryDays=7)
    q = SimpleNamespace(escalatedAt=None)
    assert not S.escalation_due(cam, q, due, due)
    assert S.escalation_due(cam, q, due, due + timedelta(days=1))
    q.escalatedAt = datetime.combine(due + timedelta(days=1), time(9, 30), IST)
    assert not S.escalation_due(cam, q, due, due + timedelta(days=7))
    assert S.escalation_due(cam, q, due, due + timedelta(days=8))


# ── version 3: the nine attributes ──────────────────────────────────────────
def test_v3_covers_all_nine_attributes():
    assert T.validate(T.V3) == [] and T.BUILT_IN[(T.CODE, 3)] is T.V3 and T.LATEST == 3
    cover = T.attribute_coverage(T.V3)
    assert cover["total"] == 9 and cover["asked"] == 9
    by_attr: dict[str, set[str]] = {}
    for q in T.questions(T.V3):
        if T.attribute_of(q):
            by_attr.setdefault(T.attribute_of(q), set()).add(q["code"])
    must = {"GHG": {"SCOPE1_TCO2E", "SCOPE2_TCO2E", "GHG_INTENSITY"},
            "WATER": {"WATER_KL", "WATER_CONSUMPTION_KL", "WATER_INTENSITY", "WATER_DISCHARGE_KL"},
            "ENERGY": {"ENERGY_GJ", "RENEWABLE_ENERGY_PCT", "ENERGY_INTENSITY"},
            "CIRCULARITY": {"WASTE_T", "WASTE_RECOVERED_T", "WASTE_DISPOSED_T", "WASTE_INTENSITY"},
            "WELLBEING": {"WELLBEING_SPEND_PCT", "LTIFR", "FATALITIES", "PERM_DISABILITY"},
            "GENDER": {"FEMALE_WAGES_PCT", "POSH_COMPLAINTS"},
            "INCLUSIVE": {"MSME_INPUT_PCT", "INDIA_INPUT_PCT", "SMALL_TOWN_WAGES_PCT"},
            "FAIRNESS": {"DATA_BREACHES", "CUSTOMER_COMPLAINTS"},
            "OPENNESS": {"PURCHASES_TRADING_PCT", "SALES_DEALERS_PCT", "RPT_PURCHASES_PCT", "RPT_SALES_PCT"}}
    for attr, codes in must.items():
        assert codes <= by_attr[attr], (attr, codes - by_attr[attr])
    # earlier versions keep working, and say what they do not ask
    assert T.attribute_coverage(T.V1)["asked"] == T.attribute_coverage(T.V2)["asked"] == 6
    # every string has a draft in each language the portal offers
    for english in T.text_keys(T.V3).values():
        assert {"hi", "kn", "ta"} <= set(DRAFTS.get(english, {})), english


def test_v3_works_out_totals_intensities_and_shares():
    got = T.derive(T.V3, {"SCOPE1_TCO2E": 120, "SCOPE2_TCO2E": 380, "REVENUE_CR": 250, "WATER_KL": 9000, "WATER_DISCHARGE_KL": 3000,
                          "ENERGY_GJ": 20000, "RENEWABLE_ENERGY_GJ": 5000, "WASTE_T": 50})
    assert got["S1S2_TCO2E"] == 500 and got["GHG_INTENSITY"] == 2 and got["WATER_CONSUMPTION_KL"] == 6000
    assert got["WATER_INTENSITY"] == 24 and got["RENEWABLE_ENERGY_PCT"] == 25 and got["ENERGY_INTENSITY"] == 80
    assert got["WASTE_INTENSITY"] == 0.2
    assert T.derive(T.V3, {"SCOPE1_TCO2E": 1})["S1S2_TCO2E"] is None, "a missing input leaves the total open"
    assert T.derive(T.V3, {"SCOPE1_TCO2E": 1, "SCOPE2_TCO2E": 1, "REVENUE_CR": 0})["GHG_INTENSITY"] is None
    bad = {"title": "x", "sections": [{"code": "A", "title": "A", "questions": [
        T._q("X", "number", "X", unit="t", units=["t"], derived={"add": ["Y"]}, required=True, attribute="NOPE")]}]}
    errs = " ".join(T.validate(bad))
    assert "cannot be required" in errs and "not a question asked before it" in errs and "attribute must be" in errs


# ── the schedule ────────────────────────────────────────────────────────────
def test_scheduler_runs_only_when_switched_on(monkeypatch):
    for k in ("INNGEST_EVENT_KEY", "INNGEST_SIGNING_KEY", "INNGEST_DEV"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("ESG_TEST", "0")
    monkeypatch.delenv("ESG_SCHEDULER", raising=False)
    assert not scheduler.enabled(), "a deployment opts in"
    monkeypatch.setenv("ESG_SCHEDULER", "on")
    assert scheduler.enabled()
    monkeypatch.setenv("ESG_SCHEDULER", "off")
    assert not scheduler.enabled()
    monkeypatch.setenv("ESG_SCHEDULER", "on")
    monkeypatch.setenv("ESG_TEST", "1")
    assert not scheduler.enabled()
    monkeypatch.setenv("ESG_TEST", "0")
    monkeypatch.setenv("INNGEST_DEV", "1")
    assert not scheduler.enabled(), "Inngest runs the schedule instead"


async def test_scheduler_slot_is_not_run_twice(api, monkeypatch):
    ran: list[datetime] = []

    async def tick(db, now, payload):
        ran.append(now)
        return {"n": len(ran)}

    monkeypatch.setattr(jobs, "JOBS", {"t.daily": jobs.Job("t.daily", tick, "30 9 * * *", 1)})
    slot = datetime(2027, 2, 1, 9, 30, tzinfo=IST)
    key = jobs.slot_key("t.daily", slot)
    # ticks a minute apart, and a second process asking for the same slot
    for at in (slot + timedelta(minutes=1), slot + timedelta(minutes=2)):
        assert len(await scheduler.tick(at)) == (1 if at == slot + timedelta(minutes=1) else 0)
    assert len((await jobs.run_due(slot + timedelta(hours=3)))) == 1 and len(ran) == 1
    rows = (await api.db.execute(select(EsgJobRun).where(EsgJobRun.idempotencyKey == key))).scalars().all()
    assert len(rows) == 1 and rows[0].status == "DONE"

    # another process holds the next slot: this one leaves it alone ...
    nxt = slot + timedelta(days=1)
    other = EsgJobRun(job="t.daily", idempotencyKey=jobs.slot_key("t.daily", nxt), status="RUNNING", startedAt=datetime.now(UTC))
    api.db.add(other)
    await api.db.flush()
    await scheduler.tick(nxt + timedelta(minutes=1))
    assert len(ran) == 1
    # ... unless that process stopped long ago
    await api.db.execute(update(EsgJobRun).where(EsgJobRun.id == other.id).values(startedAt=datetime.now(UTC) - timedelta(hours=3)))
    await scheduler.tick(nxt + timedelta(minutes=2))
    assert len(ran) == 2


async def test_failed_slot_is_tried_again_later_not_every_tick(api, monkeypatch):
    calls = []

    async def flaky(db, now, payload):
        calls.append(now)
        if len(calls) == 1:
            raise ConnectionError("down")
        return {}

    monkeypatch.setattr(jobs, "JOBS", {"t.flaky": jobs.Job("t.flaky", flaky, "0 8 * * *", 1)})
    slot = datetime(2027, 2, 2, 8, 0, tzinfo=IST)
    await scheduler.tick(slot)
    await scheduler.tick(slot + timedelta(minutes=1))
    assert len(calls) == 1, "not again on the next tick"
    key = jobs.slot_key("t.flaky", slot)
    await api.db.execute(update(EsgJobRun).where(EsgJobRun.idempotencyKey == key)
                         .values(finishedAt=datetime.now(UTC) - scheduler.RETRY_FAILED_AFTER - timedelta(minutes=1)))
    await scheduler.tick(slot + timedelta(minutes=2))
    assert len(calls) == 2
    assert (await api.db.execute(select(EsgJobRun.status).where(EsgJobRun.idempotencyKey == key))).scalar_one() == "DONE"


# ── through the API ─────────────────────────────────────────────────────────
def today() -> date:
    return datetime.now(IST).date()


async def open_partner(api) -> dict:
    await api.login(PROC)
    r = await api.get("/api/esg/value-chain/partners", params={"flag": "NOT_SENT"})
    assert r.status_code == 200, r.text
    return next(p for p in r.json()["items"] if p["category"] == "FABRIC_MILL")


async def launched(api, email: str, *, locale="en", due_in=20, **extra) -> tuple[dict, str]:
    p = await open_partner(api)
    c = await api.post("/api/esg/suppliers/contacts", json={"partnerCode": p["code"], "name": "Reminder Contact", "email": email,
                                                            "designation": "EHS Head", "locale": locale})
    assert c.status_code == 200, c.text
    r = await api.post("/api/esg/suppliers/campaigns", json={"name": f"Request {email}", "fy": "FY 2025-26",
                                                             "dueDate": (today() + timedelta(days=due_in)).isoformat(),
                                                             "filter": {"partnerCodes": [p["code"]]}, **extra})
    assert r.status_code == 200, r.text
    cam = r.json()
    assert (await api.post(f"/api/esg/suppliers/campaigns/{cam['id']}/launch")).status_code == 200
    api.db.expire_all()
    qid = (await api.db.execute(select(M.SupplierQuestionnaire.id).where(M.SupplierQuestionnaire.campaignId == cam["id"]))).scalar_one()
    return cam, qid


async def test_new_campaign_asks_version_3_and_shows_its_schedule(api):
    cam, qid = await launched(api, "v3.default@supplier.demo")
    assert cam["templateVersion"] == T.LATEST == 3
    d = (await api.get(f"/api/esg/suppliers/campaigns/{cam['id']}")).json()
    assert d["attributes"]["asked"] == 9 and d["attributes"]["total"] == 9
    plan = d["reminders"]
    due = date.fromisoformat(d["dueDate"])
    assert [b["days"] for b in plan["before"]] == [14, 7, 2] and plan["before"][0]["on"] == (due - timedelta(days=14)).isoformat()
    assert plan["overdueEveryDays"] == 7 and plan["time"] == "09:30" and plan["nextRun"]
    row = next(r for r in d["board"] if r["questionnaireId"] == qid)
    assert row["lastReminderAt"] is None and row["nextReminderOn"] == (due - timedelta(days=14)).isoformat()
    assert row["attributesAsked"] == 9 and row["attributesAnswered"] == 0
    listed = next(x for x in (await api.get("/api/esg/suppliers/campaigns")).json()["items"] if x["id"] == cam["id"])
    assert listed["attributesAsked"] == 9 and listed["attributesTotal"] == 9
    v3 = next(t for t in (await api.get("/api/esg/suppliers/templates")).json()["items"] if t["version"] == 3)
    assert v3["status"] == "PUBLISHED" and v3["attributesAsked"] == 9
    # an earlier version can still be chosen
    other = await api.post("/api/esg/suppliers/campaigns", json={"name": "Old form", "fy": "FY 2025-26", "templateVersion": 2,
                                                                 "dueDate": (today() + timedelta(days=30)).isoformat(),
                                                                 "filter": {"flag": "TOP_TEN"}})
    assert other.status_code == 200 and other.json()["templateVersion"] == 2


async def test_overdue_reminder_catches_up_once_and_escalates(api):
    """The finding: due long ago, never reminded. The next run sends one overdue reminder and
    tells the buyer; running again the same day sends nothing more."""
    email = "late.supplier@supplier.demo"
    cam, qid = await launched(api, email)
    due = today() - timedelta(days=139)
    await api.db.execute(update(EsgSupplierCampaign).where(EsgSupplierCampaign.id == cam["id"]).values(
        dueDate=due, launchedAt=datetime.combine(due - timedelta(days=45), time(10), IST)))
    await api.db.execute(update(M.SupplierQuestionnaire).where(M.SupplierQuestionnaire.id == qid).values(dueDate=due))
    await api.db.flush()
    now = datetime.now(UTC)
    first = await jobs.run("supplier.reminders", {"partition": "KAVERI"}, now=now, key="t:reminders:a")
    again = await jobs.run("supplier.reminders", {"partition": "KAVERI"}, now=now + timedelta(hours=2), key="t:reminders:b")
    assert first.status == again.status == "DONE", (first.error, again.error)
    # the seeded campaign's late suppliers are reminded too: count this one's mail below
    assert first.resultJson["overdue"] >= 1 and again.resultJson["overdue"] == 0 and again.resultJson["reminder"] == 0
    api.db.expire_all()
    mails = (await api.db.execute(select(EsgOutboxEmail).where(EsgOutboxEmail.refId == qid))).scalars().all()
    overdue = [m for m in mails if m.template == "supplier.overdue"]
    assert len(overdue) == 1 and overdue[0].toAddress == email and overdue[0].status == "HELD" and "139 days overdue" in overdue[0].body
    assert len({m.toAddress for m in mails if m.template == "supplier.escalation"}) == len([m for m in mails if m.template == "supplier.escalation"]) >= 1
    q = (await api.db.execute(select(M.SupplierQuestionnaire).where(M.SupplierQuestionnaire.id == qid))).scalar_one()
    assert q.lastReminderAt is not None and q.escalatedAt is not None
    d = (await api.get(f"/api/esg/suppliers/campaigns/{cam['id']}")).json()
    row = next(r for r in d["board"] if r["questionnaireId"] == qid)
    assert row["lastReminderAt"] and row["nextReminderOn"] == (today() + timedelta(days=7)).isoformat()


async def test_v3_answers_in_kannada_with_worked_out_figures(api):
    from app.esg.suppliers import auth

    email = "v3.kn@supplier.demo"
    cam, qid = await launched(api, email, locale="kn")
    api.db.expire_all()
    invite = (await api.db.execute(select(EsgOutboxEmail).where(EsgOutboxEmail.toAddress == email,
                                                                EsgOutboxEmail.template == "supplier.invite"))).scalars().first()
    token = LINK.search(invite.body).group(1)
    s = (await api.post("/api/esg/portal/sp/auth/consume", json={"token": token})).json()["session"]
    H = {auth.HEADER: s}
    d = (await api.get(f"/api/esg/portal/sp/requests/{qid}", headers=H)).json()
    assert d["template"]["version"] == 3 and d["translation"]["english"] == 0, "every built-in string is in Kannada"
    assert d["attributes"]["asked"] == 9 and d["attributes"]["answered"] == 0
    qs = {q["code"]: q for sec in d["template"]["sections"] for q in sec["questions"]}
    assert qs["GHG_INTENSITY"]["derived"] and qs["SCOPE1_TCO2E"]["text"] == DRAFTS[T.by_code(T.V3)["SCOPE1_TCO2E"]["text"]]["kn"]
    items = [{"questionCode": "REVENUE_CR", "numericValue": 25000, "unit": "₹ lakh"},  # 250 crore
             {"questionCode": "SCOPE1_TCO2E", "numericValue": 120}, {"questionCode": "SCOPE2_TCO2E", "numericValue": 380000, "unit": "kgCO2e"},
             {"questionCode": "S1S2_TCO2E", "numericValue": 1}]  # typed into a worked-out figure: ignored
    r = await api.put(f"/api/esg/portal/sp/requests/{qid}/answers", json={"items": items}, headers=H)
    assert r.status_code == 200, r.text
    got = {x["questionCode"]: x["numericValue"] for x in r.json()["derived"]}
    assert got["S1S2_TCO2E"] == 500 and got["GHG_INTENSITY"] == 2 and got["WATER_INTENSITY"] is None
    assert r.json()["attributes"]["answered"] == 1
    # taking back an input clears what was worked out from it
    r = await api.put(f"/api/esg/portal/sp/requests/{qid}/answers", json={"items": [{"questionCode": "SCOPE1_TCO2E", "numericValue": None}]},
                      headers=H)
    got = {x["questionCode"]: x["numericValue"] for x in r.json()["derived"]}
    assert got["S1S2_TCO2E"] is None and got["GHG_INTENSITY"] is None
