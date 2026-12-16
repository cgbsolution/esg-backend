"""WS5 board paper through the API, in-process and rolled back, with the offline AI: the seed year reads
"absolute up, intensity down" and its effects add up; a made-up number in the AI's rewording is
rejected and the template shown; the pack PDF names its runs; the flag, roles, sites and the other
company are kept apart."""

from __future__ import annotations

import hashlib

from sqlalchemy import select

from app.esg import models as M
from app.esg.ai import client as ai
from app.esg.common import site_map
from app.esg.flags import set_flag
from app.esg.models_board import EsgBoardNarrative, EsgBoardPack
from app.esg.models_platform import EsgAiCall

LEAD, CFO, CONTRIB = "sustainability.lead@ktw.demo", "cfo@ktw.demo", "contributor.s01@ktw.demo"
ASSESSOR, PAGE_ADMIN = "assessor@northgate-assurance.demo", "esg.admin@page.demo"
B = "/api/esg/board"
FY = "FY 2025-26"


async def _on(api, partition: str = "KAVERI") -> None:
    await set_flag(api.db, partition, "ff_board_v2", True, None)
    s = (await api.db.execute(select(M.EsgTenantSetting).where(M.EsgTenantSetting.partition == partition))).scalar_one()
    s.aiEnabled, s.aiProvider = True, "mock"
    await api.db.flush()


async def _paper(api, **q) -> dict:
    r = await api.get(f"{B}/paper", params={"fy": FY, **q})
    assert r.status_code == 200, r.text
    return r.json()


async def test_the_seed_year_reads_absolute_up_intensity_down_and_the_effects_add_up(api):
    await _on(api)
    await api.login(CFO)
    p = await _paper(api)
    d = p["decompositions"]["GHG_S12_LB_TCO2E"]
    assert d["available"] and d["changePct"] > 0 > d["intensityChangePct"]
    e = d["effects"]
    assert e["activity"] > 0 > e["intensity"]
    assert abs(e["activity"] + e["intensity"] - d["change"]) <= abs(d["change"]) * 0.0001
    text = p["narrative"]["text"]
    assert p["narrative"]["shown"] == "TEMPLATE" and text.startswith("Scope 1+2 emissions rose ")
    assert ", while intensity per ₹ crore of turnover fell " in text and "lower intensity removed" in text
    # the run behind every figure is named
    run = await api.db.get(M.EsgCalculationRun, p["runs"][-1]["runId"])
    assert p["runs"][-1]["runHash"] == run.outputsHash and run.kind in ("FINAL", "RESTATEMENT")
    tiles = {t["kind"] + ":" + t["code"]: t for t in p["tiles"]}
    s12 = tiles["DECOMPOSED:GHG_S12_LB_TCO2E"]
    assert s12["current"]["runHash"] == run.outputsHash
    row = await api.db.get(M.EsgCalcResult, s12["current"]["resultId"])
    assert row.value == s12["current"]["value"] and row.runId == run.id
    # targets on every tile: a glide-path value and a status, or none where no objective tracks the figure
    assert all("target" in t for t in p["tiles"])
    tg = s12["target"]
    assert tg["metricCode"] == "GHG_S12_LB_TCO2E" and tg["statusLabel"] in ("On track", "At risk", "Off track")
    assert tg["glideValue"] == round(tg["baselineValue"] + (tg["targetValue"] - tg["baselineValue"]) * tg["expectedPct"] / 100, 3)
    # intensity three ways; PPP names its factor and its set version
    keys = [i["key"] for i in s12["intensity"]]
    assert keys == ["REV", "PPP", "PIECE"]
    ppp = s12["intensity"][1]["factor"]
    assert ppp["code"] == "PPP_INR_PER_USD" and ppp["citation"] and isinstance(ppp["setVersion"], int)
    # the new tiles
    kinds = {t["kind"] for t in p["tiles"]}
    assert {"SCOPE3", "RE_ELECTRICITY", "WATER_SOURCES", "WASTE_SPLIT", "LTIFR", "WAGES"} <= kinds
    ltifr = next(t for t in p["tiles"] if t["kind"] == "LTIFR")
    v = ltifr["current"]["value"]
    assert v == round(v, 2) and "feed" in ltifr
    water = next(t for t in p["tiles"] if t["kind"] == "WATER_SOURCES")
    assert [s["key"] for s in water["bySource"]] == ["surface", "ground", "thirdParty", "rain"]
    assert abs(sum(s["kl"] for s in water["bySource"]) - water["current"]["value"]) < 1 and "waterStress" in water
    assert p["canPolish"] is True


async def test_production_basis_splits_by_site_with_a_mix_effect(api):
    await _on(api)
    await api.login(LEAD)
    p = await _paper(api, basis="PRODUCTION")
    d = p["decompositions"]["GHG_S12_LB_TCO2E"]
    assert d["level"] == "SITE" and d["sites"]["inBoth"] > 1 and d["effects"]["mix"] is not None
    assert round(sum(v for v in d["effects"].values() if v is not None), 3) == d["change"]
    w = p["decompositions"]["WATER_CONSUMPTION_KL"]
    assert w["level"] == "COMPANY" and "no site figures" in w["note"]


async def test_a_made_up_number_in_the_rewording_is_rejected_and_the_template_shown(api, monkeypatch):
    await _on(api)

    def made_up(ctx):
        return {"text": ctx["draft"].replace(f"{ctx['draft'].split(' added ')[1].split(' ')[0]}", "4,999.9", 1)}

    monkeypatch.setitem(ai.OFFLINE, "board.polish", made_up)
    await api.login(CFO)
    r = await api.post(f"{B}/narrative/polish", json={"fy": FY})
    assert r.status_code == 200, r.text
    n = r.json()
    assert n["accepted"] is False and n["shown"] == "TEMPLATE" and n["text"] == n["template"]
    assert n["lastAttempt"]["unknownNumbers"] == ["4,999.9"] and "not in the facts" in n["lastAttempt"]["rejected"]
    row = await api.db.get(EsgBoardNarrative, n["lastAttempt"]["id"])
    assert row.shown == "TEMPLATE" and "4,999.9" in row.polished and row.unknownNumbers == ["4,999.9"]
    call = (await api.db.execute(select(EsgAiCall).where(EsgAiCall.refKind == "EsgBoardNarrative", EsgAiCall.refId == row.id))).scalar_one()
    assert call.purpose == "board.polish" and call.id == row.aiCallId and call.provider == "mock"
    audit = (await api.db.execute(select(M.EsgAuditLog).where(M.EsgAuditLog.entityId == row.id))).scalar_one()
    assert audit.action == "BOARD_NARRATIVE_POLISH" and audit.detailJson["shown"] == "TEMPLATE"
    # the paper keeps showing the template, and says why
    p = await _paper(api)
    assert p["narrative"]["shown"] == "TEMPLATE" and p["narrative"]["lastAttempt"]["rejected"]


async def test_a_rewording_that_keeps_every_number_is_shown(api):
    await _on(api)
    await api.login(LEAD)
    n = (await api.post(f"{B}/narrative/polish", json={"fy": FY})).json()
    assert n["accepted"] is True and n["shown"] == "POLISHED" and n["text"] != n["template"] and "went up" in n["text"]
    p = await _paper(api)
    assert p["narrative"]["shown"] == "POLISHED" and p["narrative"]["text"] == n["text"]
    # on the other basis the facts differ, so the template is shown there
    assert (await _paper(api, basis="PRODUCTION"))["narrative"]["shown"] == "TEMPLATE"


async def test_the_pack_names_the_run_behind_its_figures_and_is_kept(api):
    await _on(api)
    await api.login(CFO)
    p = await _paper(api)
    r = await api.get(f"{B}/pack.pdf", params={"fy": FY})
    assert r.status_code == 200 and r.headers["content-type"] == "application/pdf"
    body = r.content
    assert body.startswith(b"%PDF")
    for run in p["runs"]:
        assert run["runHash"].encode() in body
    assert b"Why scope 1+2 emissions moved" in body and b"Open assurance queries" in body and b"Missions" in body
    sha = hashlib.sha256(body).hexdigest()
    assert r.headers["x-board-pack-sha256"] == sha
    row = await api.db.get(EsgBoardPack, r.headers["x-board-pack-id"])
    assert row.sha256 == sha and row.bytes == len(body) and row.pages >= 5 and row.partition == "KAVERI"
    assert {x["runHash"] for x in row.runs} == {x["runHash"] for x in p["runs"]}
    assert (await _paper(api))["packs"][0]["id"] == row.id


async def test_one_site_gets_the_same_split_and_other_sites_stay_closed(api):
    await _on(api)
    sites = await site_map(api.db, "KAVERI")
    s01 = next(pid for pid, s in sites.items() if s["code"].endswith("-S01"))
    s02 = next(pid for pid, s in sites.items() if s["code"].endswith("-S02"))
    await api.login(CONTRIB)
    r = await api.get(f"{B}/site", params={"plantId": s01, "fy": FY})
    assert r.status_code == 200, r.text
    sp = r.json()
    g = next(x for x in sp["series"] if x["key"] == "GHG_S12")
    d = g["decomposition"]
    assert d and round(d["effects"]["activity"] + d["effects"]["intensity"], 3) == d["change"]
    assert d["activityLabel"] == "production" and sp["production"]["after"] > 0
    assert (await api.get(f"{B}/site", params={"plantId": s02, "fy": FY})).status_code == 403
    # reading is allowed, rewording is not
    assert (await api.post(f"{B}/narrative/polish", json={"fy": FY})).status_code == 403


async def test_flag_roles_and_the_other_company(api):
    await _on(api)
    await _on(api, "PAGE_DEMO")
    await api.login(LEAD)
    await api.post(f"{B}/narrative/polish", json={"fy": FY})
    ktw = await _paper(api)
    # an assessor has no board paper
    await api.login(ASSESSOR)
    assert (await api.get(f"{B}/paper", params={"fy": FY})).status_code == 403
    # the other company sees its own runs and none of this company's headlines or sites
    await api.login(PAGE_ADMIN)
    page = await _paper(api)
    assert page["companyName"] != ktw["companyName"]
    assert not {r["runHash"] for r in page["runs"]} & {r["runHash"] for r in ktw["runs"]}
    assert page["narrative"]["lastAttempt"] is None
    ktw_site = next(iter(await site_map(api.db, "KAVERI")))
    assert (await api.get(f"{B}/site", params={"plantId": ktw_site, "fy": FY})).status_code in (403, 404)
    # switched off: gone
    await set_flag(api.db, "KAVERI", "ff_board_v2", False, None)
    await api.db.flush()
    await api.login(LEAD)
    assert (await api.get(f"{B}/paper", params={"fy": FY})).status_code == 404
    assert (await api.get(f"{B}/pack.pdf", params={"fy": FY})).status_code == 404
