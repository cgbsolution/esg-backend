"""Shared services: formatting, jobs, AI client, settings, flags, notifications."""

from __future__ import annotations

from datetime import date, datetime, timezone

import pytest
from sqlalchemy import select

from app.esg import formatting as F
from app.esg import jobs, params
from app.esg.ai import client as ai
from app.esg.ai.prompts import Prompt, obj
from app.esg.models_platform import EsgAiCall, EsgJobRun, EsgOutboxEmail
from app.esg.notify import email, people_with

LEAD, ADMIN, PAGE_ADMIN = "sustainability.lead@ktw.demo", "esg.admin@ktw.demo", "esg.admin@page.demo"


# ── formatting ──────────────────────────────────────────────────────────────
@pytest.mark.parametrize("v, dp, out", [(0, 2, "0"), (999, 0, "999"), (1000, 0, "1,000"), (3910990, 0, "39,10,990"), (123456789.5, 1, "12,34,56,789.5"),
                                        (-374210.456, 2, "-3,74,210.46"), (0.005, 2, "0.01"), (-0.001, 2, "0"), (None, 2, "–")])
def test_lakh_grouping(v, dp, out):
    assert F.num(v, dp) == out


def test_display_rules():
    assert F.value(0.4567, "per mn h", code="LTIFR") == "0.46 per mn h"
    assert F.value(0.5, "per mn h", code="LTIFR") == "0.50 per mn h"
    assert F.value(12.345, "tCO2e/₹ crore") == "12.35 tCO2e/₹ crore"
    assert F.value(61.04, "%") == "61.0%"
    assert F.value(382.4, "kWh") == "382.4 kWh"
    assert F.value(3910990.4, "kWh") == "39,10,990 kWh"
    assert F.value(1500000, "INR") == "₹15,00,000"
    assert F.value(None, "kWh") == "not available"
    assert F.value(61.04, "%", rules={"percent": 2}) == "61.04%"
    assert (F.inr_compact(1.21e10), F.inr_compact(2.5e5), F.inr_compact(900)) == ("₹1,210 crore", "₹2.5 lakh", "₹900")


def test_dates_are_shown_in_india():
    late = datetime(2026, 3, 31, 20, 0, tzinfo=timezone.utc)  # already 1 April in India
    assert (F.day(late), F.day(date(2026, 4, 5)), F.stamp(late)) == ("01-Apr-2026", "05-Apr-2026", "01-Apr-2026 01:30 IST")


# ── jobs ────────────────────────────────────────────────────────────────────
def test_schedule_is_india_time():
    nine = datetime(2026, 7, 6, 3, 30, tzinfo=timezone.utc)  # Monday 09:00 IST
    assert jobs.cron_matches("0 9 * * 1", nine) and not jobs.cron_matches("0 9 * * 2", nine)
    assert jobs.cron_matches("*/15 8-10 6,7 * *", nine) and not jobs.cron_matches("10 9 * * *", nine)
    assert jobs.last_due("0 9 * * 1", datetime(2026, 7, 8, tzinfo=timezone.utc)) == nine


async def test_job_retries_with_backoff_then_runs_once(api, monkeypatch):
    tries, waits = [], []

    async def flaky(db, now, payload):
        tries.append(payload["n"])
        if len(tries) < 3:
            raise ConnectionError("down")
        return {"n": payload["n"]}

    async def sleep(s):
        waits.append(s)

    monkeypatch.setitem(jobs.JOBS, "t.flaky", jobs.Job("t.flaky", flaky, None, 3))
    r = await jobs.run("t.flaky", {"n": 7}, key="k1", sleep=sleep)
    assert (r.status, r.attempt, r.resultJson, waits) == ("DONE", 3, {"n": 7}, [2.0, 8.0])
    assert (await jobs.run("t.flaky", {"n": 8}, key="k1")).id == r.id and len(tries) == 3


async def test_job_failure_is_recorded_and_permanent_errors_do_not_retry(api, monkeypatch):
    async def bad(db, now, payload):
        raise jobs.Permanent("wrong password")

    monkeypatch.setitem(jobs.JOBS, "t.bad", jobs.Job("t.bad", bad, None, 3))
    r = await jobs.run("t.bad")
    assert (r.status, r.attempt, r.error) == ("FAILED", 1, "Permanent: wrong password")
    assert (await api.db.execute(select(EsgJobRun.status).where(EsgJobRun.id == r.id))).scalar_one() == "FAILED"


async def test_due_schedule_runs_one_time_per_slot(api, monkeypatch):
    n = []

    async def tick(db, now, payload):
        n.append(now)

    monkeypatch.setattr(jobs, "JOBS", {"t.tick": jobs.Job("t.tick", tick, "0 9 * * *", 1)})
    t = datetime(2026, 7, 6, 3, 30, tzinfo=timezone.utc)
    for at in (t, t.replace(hour=10), t.replace(day=7)):
        await jobs.run_due(at)
    assert len(n) == 2


# ── AI client ───────────────────────────────────────────────────────────────
PROMPT = Prompt("t_echo", "1", "Echo.", schema=obj({"v": {"type": "number"}}))


async def test_every_ai_call_is_logged_even_when_it_fails(api, monkeypatch):
    monkeypatch.setitem(ai.OFFLINE, "t_echo", lambda c: {"v": 1 / c["d"], "name": "Asha"})
    a = await ai.ask(PROMPT, partition="KAVERI", provider="mock", text="x", context={"d": 2}, redact=lambda d: {**d, "name": "***"})
    assert a.data["v"] == 0.5
    with pytest.raises(ai.AiError):
        await ai.ask(PROMPT, partition="KAVERI", provider="mock", text="x", context={"d": 0})
    # the whole test is one transaction, so both rows carry the same createdAt: put them in order by status
    rows = (await api.db.execute(select(EsgAiCall).where(EsgAiCall.purpose == "t_echo").order_by(EsgAiCall.status.desc()))).scalars().all()
    assert [r.status for r in rows] == ["OK", "ERROR"]
    assert rows[0].outputJson == {"v": 0.5, "name": "***"} and rows[0].inputHash == rows[1].inputHash


async def test_claude_request_and_refusal(api, monkeypatch):
    from types import SimpleNamespace as N

    sent, reply = {}, N(stop_reason="end_turn", usage=N(input_tokens=11, output_tokens=3),
                        content=[N(type="thinking", thinking=""), N(type="text", text='{"v": 4}')])

    async def create(**kw):
        sent.update(kw)
        return reply

    monkeypatch.setattr(ai, "_claude", lambda: N(beta=N(messages=N(create=create))))
    monkeypatch.delenv("ANTHROPIC_MODEL", raising=False)
    a = await ai.ask(PROMPT, partition="KAVERI", provider="anthropic", text="hi", images=[ai.Image(b"png")])
    assert a.data == {"v": 4} and sent["model"] == "claude-sonnet-5-5"
    assert sent["output_config"]["format"]["schema"] == PROMPT.schema and sent["messages"][0]["content"][0]["type"] == "image"
    log = (await api.db.execute(select(EsgAiCall).where(EsgAiCall.id == a.call_id))).scalar_one()
    assert (log.inputTokens, log.outputTokens, log.pages, log.model) == (11, 3, 1, "claude-sonnet-5-5")
    reply.stop_reason = "refusal"
    with pytest.raises(ai.AiError, match="declined"):
        await ai.ask(PROMPT, partition="KAVERI", provider="anthropic", text="hi")


async def test_copilot_answers_are_logged(api):
    await api.login(LEAD)
    r = await api.post("/api/esg/copilot/ask", json={"question": "What was our LTIFR?"})
    assert r.status_code == 200, r.text
    assert (await api.db.execute(select(EsgAiCall).where(EsgAiCall.purpose == "fact_answer"))).scalars().all()


# ── settings, flags, parameters ─────────────────────────────────────────────
async def test_me_carries_company_config(api):
    me = (await (await api.login(LEAD)).get("/api/esg/me")).json()
    assert me["shortName"] == "KTW" and me["flags"]["ff_anomaly"] and me["display"]["ltifr"] == 2
    assert me["currentFy"] == "FY 2026-27" and me["currentMonth"] == "2026-04-01" and "partition" not in me
    assert "KAVERI" not in str(me)  # the internal company key stays off the screen (the company's name may say Kaveri)


async def test_settings_need_admin_and_are_audited(api):
    assert (await (await api.login(LEAD)).patch("/api/esg/settings", json={"shortName": "X"})).status_code == 403
    await api.login(ADMIN)
    r = await api.patch("/api/esg/settings", json={"shortName": "New name", "display": {"ltifr": 3}})
    assert r.status_code == 200 and r.json()["display"]["ltifr"] == 3
    assert (await api.patch("/api/esg/settings", json={"display": {"ltifr": 9}})).status_code == 422
    a = (await api.get("/api/esg/audit?limit=1")).json()
    assert "SETTINGS_UPDATE" in str(a)


async def test_flags_are_per_company(api):
    await api.login(ADMIN)
    assert (await api.put("/api/esg/admin/flags/ff_anomaly", json={"enabled": False})).status_code == 200
    assert (await api.get("/api/esg/me")).json()["flags"]["ff_anomaly"] is False
    await api.login(PAGE_ADMIN)
    assert (await api.get("/api/esg/me")).json()["flags"]["ff_anomaly"] is True


async def test_parameter_without_a_source_is_not_verified(api):
    await api.login(ADMIN)
    r = await api.put("/api/esg/admin/parameters/PPP_FACTOR", json={"value": 20.0})
    assert r.json()["status"] == "needs_source_check" and r.json()["version"] == 1
    r = await api.put("/api/esg/admin/parameters/PPP_FACTOR", json={"value": 21.0, "source": "Example source", "sourceYear": "2025"})
    assert (r.json()["status"], r.json()["version"]) == ("verified", 2)
    assert await params.value(api.db, "KAVERI", "PPP_FACTOR") == 21.0 and await params.value(api.db, "PAGE_DEMO", "PPP_FACTOR") is None


async def test_email_is_queued_once_and_stays_held_without_a_mail_server(api, monkeypatch):
    monkeypatch.delenv("ESG_SMTP_HOST", raising=False)
    for expected in (True, False):
        assert await email(api.db, "KAVERI", "a@supplier.demo", "t", "Hello", "Body", dedupe="d1") is expected
    await api.db.commit()
    assert (await jobs.run("mail.send")).resultJson["sent"] == 0
    assert (await api.db.execute(select(EsgOutboxEmail.status).where(EsgOutboxEmail.dedupeKey == "d1"))).scalar_one() == "HELD"
    leads = {u.email for u in await people_with(api.db, "KAVERI", "ESG.CLOSE")}
    assert LEAD in leads and not any("page.demo" in e for e in leads)


async def test_working_month_ignores_a_month_reopened_further_back(api):
    """A restatement reopens an old month; the period control must still open on the month being worked."""
    me = (await (await api.login(LEAD)).get("/api/esg/me")).json()
    open_months = [p["month"] for p in me["periods"] if p["status"] in ("OPEN", "IN_REVIEW")]
    closed = [p["month"] for p in me["periods"] if p["status"] in ("LOCKED", "RESTATED")]
    assert me["currentMonth"] in open_months and me["currentMonth"] > max(closed)


async def test_compare_year_is_chosen_by_the_page(api):
    await api.login(LEAD)
    d = (await api.get("/api/esg/dashboard/board?fy=FY 2025-26")).json()
    assert d["priorFy"] == "FY 2024-25"
    d = (await api.get("/api/esg/dashboard/board?fy=FY 2025-26&compare=FY 2023-24")).json()
    assert d["priorFy"] == "FY 2023-24" and all(k["priorFy"] == "FY 2023-24" for k in d["kpis"])
    assert (await api.get("/api/esg/dashboard/board?fy=FY 2025-26&compare=last year")).status_code == 422


async def test_data_quality_issues_filter_by_year(api):
    await api.login(LEAD)
    every = (await api.get("/api/esg/dq/issues?state=")).json()
    fys = {i["periodMonth"][:7] for i in every if i["periodMonth"]}
    one = (await api.get("/api/esg/dq/issues?state=&fy=FY 2025-26")).json()
    assert all("2025-04" <= i["periodMonth"][:7] <= "2026-03" for i in one)
    assert len(one) <= len(every) and fys


async def test_contributors_get_tamil_metric_names(api):
    await api.login("contributor.co@ktw.demo")
    items = (await api.get("/api/esg/tasks")).json()["items"]
    grid = next(i for i in items if i["metricCode"] == "ELEC_GRID_KWH")
    assert grid["metricNameTa"] == "கிரிட் மின்சாரம்" and grid["metricNameHi"] and grid["metricNameKn"]


async def test_sign_in_page_lists_roles_per_company(api):
    accounts = (await api.get("/api/auth/demo-accounts")).json()
    companies = {a["company"] for a in accounts}
    assert {"Kaveri Threadworks Ltd", "Page Demo (sample data)"} <= companies
    assert not any("KAVERI" in a["email"] + a["company"] or "kaveri" in a["email"] for a in accounts)  # names, never the internal key
