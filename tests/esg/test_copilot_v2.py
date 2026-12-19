"""WS8C Copilot through the API, in-process and rolled back, with the offline provider: answers come
from look-ups only, every figure is cited, a number no look-up returned is taken out, every turn
is logged, and roles, the flag, suppliers and the other company are kept out."""

from __future__ import annotations

import re

from sqlalchemy import select

from app.esg import models as M
from app.esg.ai import client as ai
from app.esg.copilot.facts import CITE, Facts, check
from app.esg.flags import set_flag
from app.esg.models_analytics import EsgCopilotTurn
from app.esg.models_platform import EsgAiCall
from app.esg.models_quality import AN_OPEN, EsgEntryAnomaly
from app.esg.quality.service import BLOCKING_STATES

LEAD, CONTRIB, ASSESSOR = "sustainability.lead@ktw.demo", "contributor.s01@ktw.demo", "assessor@northgate-assurance.demo"
PAGE_ADMIN = "esg.admin@page.demo"
C = "/api/esg/copilot/v2"


async def ask(api, q: str, cid: str | None = None) -> dict:
    r = await api.post(f"{C}/ask", json={"question": q, "conversationId": cid})
    assert r.status_code == 200, r.text
    return r.json()


async def test_why_scope2_rose_cites_the_run_hash_and_its_records(api):
    await api.login(LEAD)
    t = await ask(api, "Why did Scope 2 at KTW-S05 rise in April?")
    assert t["status"] == "OK" and t["removed"] == [] and "KTW-S05" in t["answer"]
    kinds = {c["kind"] for c in t["citations"]}
    assert {"result", "run", "record", "derived"} <= kinds
    run_cite = next(c for c in t["citations"] if c["kind"] == "run")
    res = next(c for c in t["citations"] if c["kind"] == "result")
    row = await api.db.get(M.EsgCalcResult, res["resultId"])
    run = await api.db.get(M.EsgCalculationRun, row.runId)
    assert run_cite["value"] == run.outputsHash and res["runHash"] == run.outputsHash and run.kind in ("FINAL", "RESTATEMENT")
    recs = [c for c in t["citations"] if c["kind"] == "record"]
    assert recs and all(c["recordId"] in (row.inputRecordIds or []) or c["href"].startswith("/records/") for c in recs)
    assert row.periodMonth.month == 4 and res["href"] == f"/lineage/{row.id}"
    # every citation in the text is one the look-ups gave
    assert set(CITE.findall(t["answer"])) == {c["ref"] for c in t["citations"]}
    assert [x["name"] for x in t["tools"]] == ["get_metric", "get_decomposition", "get_lineage"]
    # logged: the turn and the AI call it made
    turn = await api.db.get(EsgCopilotTurn, t["id"])
    call = (await api.db.execute(select(EsgAiCall).where(EsgAiCall.refKind == "EsgCopilotTurn", EsgAiCall.refId == t["id"]))).scalar_one()
    assert call.purpose == "copilot.answer" and call.status == "OK" and turn.aiCallId == call.id and call.provider == "mock"


async def test_a_corrected_value_is_no_longer_named_as_blocking(api):
    await api.login(LEAD)
    open_ = (await api.db.execute(select(EsgEntryAnomaly).join(M.EsgActivityRecord, M.EsgActivityRecord.id == EsgEntryAnomaly.recordId).where(
        EsgEntryAnomaly.partition == "KAVERI", EsgEntryAnomaly.status == AN_OPEN, EsgEntryAnomaly.severity == "BLOCK",
        M.EsgActivityRecord.isCurrent.is_(True), M.EsgActivityRecord.status.in_(BLOCKING_STATES)))).scalars().first()
    assert open_ is not None, "the sample data holds a blocked value"
    q = f"What is blocking the {open_.periodMonth:%B %Y} close?"
    cites = (await ask(api, q))["citations"]
    assert open_.recordId in {c.get("recordId") for c in cites}
    assert not [c["label"] for c in cites if open_.metricCode in c["label"]], "sources name the figure, not its code"
    rec = await api.db.get(M.EsgActivityRecord, open_.recordId)
    rec.isCurrent, rec.status = False, M.REC_SUPERSEDED     # a corrected value took its place
    await api.db.flush()
    assert open_.recordId not in {c.get("recordId") for c in (await ask(api, q))["citations"]}


async def test_a_number_no_lookup_returned_is_taken_out(api, monkeypatch):
    async def made_up(ctx):
        m = await ctx["call"]("get_metric", {"metric": "scope 1", "site": None, "period": None})
        v = m["current"]["value"]
        return {"text": f"Scope 1 was {v} tCO2e [{m['current']['cite']}], and next year it will be 9,99,999.5 tCO2e [C99]."}
    monkeypatch.setitem(ai.OFFLINE, "copilot.answer", made_up)
    await api.login(LEAD)
    t = await ask(api, "How much Scope 1 next year?")
    assert t["removed"] == ["9,99,999.5"] and "9,99,999.5" not in t["answer"] and "[C99]" not in t["answer"]
    assert t["answer"].rstrip().endswith("because no look-up returned it.") and "Could not verify" in t["answer"]
    assert [c["ref"] for c in t["citations"]] == ["C1"]
    turn = await api.db.get(EsgCopilotTurn, t["id"])
    assert "9,99,999.5" in turn.draft and turn.removed == ["9,99,999.5"]


def test_the_check_cites_every_figure_and_spares_names_and_dates():
    f = Facts()
    f.add("Scope 2, KTW-S05, April 2025", 279.526, "tCO2e", "/lineage/a")
    f.add("Scope 2, KTW-S05, March 2025", 252.722, "tCO2e", "/lineage/b")
    f.add("Revenue", 812345678.0, "INR", "/lineage/c")
    text = ("Scope 2 at KTW-S05 in April 2025 was 279.5 tCO2e [C1], up from 252.722 tCO2e in FY 2024-25 terms. "
            "Revenue was ₹81.23 crore. Principle 6 and Scope 3 category 1 apply; see P6. It may reach 300 tCO2e.")
    out = check(text, f)
    assert out.removed == ["300"] and "252.722 tCO2e [C2]" in out.text and "81.23 crore [C3]" in out.text
    assert out.cited == ["C1", "C2", "C3"] and "Principle 6" in out.text and "KTW-S05" in out.text


async def test_the_suggested_questions_answer_from_lookups(api):
    await api.login(LEAD)
    qs = (await api.get(f"{C}/suggestions")).json()["questions"]
    assert len(qs) == 4 and "KTW-S05" in qs[0]
    for q in qs:
        t = await ask(api, q)
        assert t["status"] == "OK" and t["removed"] == [], (q, t["answer"])
        nums = [n for n in re.findall(r"\d[\d,]*\.?\d*", t["answer"])]
        assert nums and t["citations"], q
    # a conversation keeps its turns
    first = await ask(api, qs[1])
    second = await ask(api, "And what is blocking the April close?", first["conversationId"])
    conv = (await api.get(f"{C}/conversations/{first['conversationId']}")).json()
    assert [x["id"] for x in conv["turns"]] == [first["id"], second["id"]]


async def test_roles_flag_suppliers_and_the_other_company(api):
    await api.login(CONTRIB)                                    # no Copilot permission
    assert (await api.post(f"{C}/ask", json={"question": "What is Scope 1?"})).status_code == 403
    await api.login(LEAD)
    mine = await ask(api, "What was Scope 1 last year?")
    await api.login(PAGE_ADMIN)
    assert (await api.get(f"{C}/conversations/{mine['conversationId']}")).status_code == 404
    assert (await api.post(f"{C}/ask", json={"question": "More?", "conversationId": mine["conversationId"]})).status_code == 404
    t = await ask(api, "Why did Scope 2 at KTW-S05 rise in April?")    # another company's site is not found, not shown
    assert "no site called KTW-S05" in t["answer"].lower() or "there is no site" in t["answer"].lower()
    # suppliers sign in elsewhere: their session header does not open the Copilot
    api.headers.pop("Authorization", None)
    assert (await api.post(f"{C}/ask", json={"question": "What is Scope 1?"}, headers={"x-supplier-session": "ss_x"})).status_code == 401
    # an assessor asks read-only, and supplier details stay closed
    await api.login(ASSESSOR)
    r = await api.get(f"{C}/suggestions")
    if r.status_code == 200:
        assert all("supplier" not in q.lower() for q in r.json()["questions"])
        t = await ask(api, "Which suppliers are still on spend-based factors?")
        assert "permission" in t["answer"] and not t["citations"]
    await set_flag(api.db, "KAVERI", "ff_copilot_v2", False, None)
    await api.db.flush()
    await api.login(LEAD)
    assert (await api.post(f"{C}/ask", json={"question": "What is Scope 1?"})).status_code == 404
