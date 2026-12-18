"""Apparel chemistry checks on the company's own sites, through the API and the rules behind it.

* Restricted substances are matched on every CAS number of a substance group, and on the tested
  concentration against the group's limit; a group CAS without a lab result needs one.
* Site wastewater results are judged against both limits (pH has a floor); every exceedance raises
  one CAPA, owned by the site's checker and due 30 days after the result was recorded.
* CAPA numbers are per company.

In-process (the ``api`` fixture): every test is rolled back.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from sqlalchemy import func, select

from app.esg import models as M
from app.esg.apparel import site_checks as SC
from app.esg.apparel import zdhc as Z
from app.esg.routers import value_chain as VC
from app.esg.tenancy import tenant
from app.models.plant import Plant
from app.models.user import User

P = "KAVERI"
LEAD, HR = "sustainability.lead@ktw.demo", "hr.owner@ktw.demo"
CHECKER_S05, CONTRIBUTOR_S05, CONTRIBUTOR_S06 = "checker.s05@ktw.demo", "contributor.s05@ktw.demo", "contributor.s06@ktw.demo"
CHEM = "/api/esg/chemistry"
NP_NPEO = "Nonylphenol and nonylphenol ethoxylates (NP, NPEO)"


async def ok(r, code: int = 200):
    assert r.status_code == code, r.text
    return r.json()


async def plant(api, code: str) -> str:
    return (await api.db.execute(select(Plant.id).where(Plant.code == code))).scalar_one()


async def checker_of(api, code: str) -> str:
    return (await api.db.execute(select(User.name).where(User.email == f"checker.{code[-3:].lower()}@ktw.demo"))).scalar_one()


def days(n: int) -> str:
    return (date.today() + timedelta(days=n)).isoformat()


def due_in_30(d: str) -> bool:
    # recorded "now" in UTC; the server's day may be a day ahead of UTC's
    return date.fromisoformat(d) - date.today() in (timedelta(days=29), timedelta(days=30))


def sub(list_code: str, cas: str, name: str, limit: float | None, unit: str = "mg/kg") -> M.EsgRestrictedSubstance:
    return M.EsgRestrictedSubstance(partition=P, listCode=list_code, listVersion="Company list 2026.1", casNumber=cas, substance=name,
                                    substanceGroup="x", limitValue=limit, limitUnit=unit)


# ── restricted substances ───────────────────────────────────────────────────
def test_group_members_are_judged_on_the_group_limit_and_the_tested_concentration():
    subs = [sub("MRSL", "9016-45-9", "Nonylphenol ethoxylates (NPEO)", 100), sub("MRSL", "25154-52-3", "Nonylphenol", 100),
            sub("MRSL", "335-67-1", "Perfluorooctanoic acid (PFOA)", 0.025), sub("MRSL", "1763-23-1", "PFOS", 1, "µg/m²"),
            sub("RSL", "92-87-5", "Benzidine", 0)]
    s = Z.Screen(subs, [], date.today())

    # branched NPEO: a member of the NP/NPEO group the list does not name, above and below the group's limit
    above = s.assess("Scouring agent", "Formulator", "127087-87-0", 250, "mg/kg")
    assert above.conformance == "NON_CONFORMANT" and above.failed_substance
    e = above.match.entry
    assert (e.group_code, e.group_name, e.cas, e.limit, e.unit) == ("NP_NPEO", NP_NPEO, "127087-87-0", 100, "mg/kg")
    assert e.row.casNumber in {"9016-45-9", "25154-52-3"} and "lab result 250 mg/kg" in above.note and "100 mg/kg" in above.note
    below = s.assess("Scouring agent", "Formulator", "127087-87-0", 60, "mg/kg")
    assert below.conformance == "CONFORMANT" and below.match.status == Z.WITHIN_LIMIT and not below.failed_substance

    # one listed CAS among several on a line; a salt of PFOA in another unit
    assert s.assess("X", "F", "7732-18-5; 9016-45-9", 101, "ppm").conformance == "NON_CONFORMANT"
    assert s.assess("X", "F", "3825-26-1", 30, "µg/kg").conformance == "NON_CONFORMANT"
    assert s.assess("X", "F", "3825-26-1", 20, "ppb").conformance == "CONFORMANT"

    # no lab result: it needs one, it is never conformant
    nt = s.assess("X", "F", "26027-38-3")
    assert nt.conformance == "NEEDS_TEST" and nt.match.status == Z.NEEDS_TEST and not nt.failed_substance
    assert "needs a lab result" in nt.note
    # a result in a unit the limit cannot be compared with needs one in the limit's unit
    assert s.assess("X", "F", "2795-39-3", 0.5, "mg/kg").conformance == "NEEDS_TEST"

    # a zero limit (not intentionally added): declared means present; a test that found none clears it
    assert s.assess("X", "F", "92-87-5").conformance == "NON_CONFORMANT"
    assert s.assess("X", "F", "119-93-7", 0, "mg/kg").conformance == "CONFORMANT"
    # a CAS number on no list
    assert s.assess("X", "F", "7732-18-5").conformance == "CONFORMANT"


async def test_site_lines_need_a_test_then_fail_above_the_limit_with_one_capa(api):
    s02 = await plant(api, "KTW-S02")
    with tenant(api.db, P):
        a, b = (await api.db.execute(select(M.EsgSiteChemical).where(M.EsgSiteChemical.partition == P, M.EsgSiteChemical.plantId == s02)
                                     .order_by(M.EsgSiteChemical.productName).limit(2))).scalars().all()
        a.casNumber, a.testedConcentration = "127087-87-0", None  # branched NPEO: in the NP/NPEO group, not named on the list
        b.casNumber, b.testedConcentration = "3825-26-1", None  # APFO: a salt of PFOA
        await api.db.flush()
        ids = (a.id, b.id)

    await api.login(LEAD)
    s = await ok(await api.post(f"{CHEM}/screen"))
    assert s["needsTest"] >= 2 and s["restrictedList"]["name"]
    need = {i["id"]: i for i in (await ok(await api.get(f"{CHEM}/inventory", params={"conformance": "NEEDS_TEST"})))["items"]}
    assert set(ids) <= set(need)
    assert need[ids[0]]["match"]["group"] == NP_NPEO and need[ids[0]]["match"]["casNumber"] == "127087-87-0" and need[ids[0]]["capa"] is None
    assert need[ids[1]]["match"]["group"] == "PFOA and its salts" and need[ids[1]]["match"]["limitValue"] == 0.025

    # a lab result above the group's limit: non-conformant, and its CAPA for the site's checker
    test = {"concentration": 250, "unit": "mg/kg", "reportRef": "CAL/RSL/2026/0777", "testedOn": days(-3)}
    r = await ok(await api.post(f"{CHEM}/inventory/{ids[0]}/test", json=test))
    assert r["conformance"] == "NON_CONFORMANT" and r["capaRaised"] and r["capa"]["ownerName"] == await checker_of(api, "KTW-S02")
    assert (r["match"]["status"], r["match"]["testedValue"], r["match"]["limitValue"]) == ("ABOVE_LIMIT", 250, 100)
    assert r["test"] == {"value": 250, "unit": "mg/kg", "reportRef": "CAL/RSL/2026/0777", "testedOn": days(-3)}
    # within the limit: the substance check passes, no CAPA
    r2 = await ok(await api.post(f"{CHEM}/inventory/{ids[1]}/test", json={**test, "concentration": 10, "unit": "µg/kg"}))
    assert r2["conformance"] in ("CONFORMANT", "NOT_FOUND") and r2["match"]["status"] == "WITHIN_LIMIT" and r2["capaRaised"] is None

    rows = (await ok(await api.get(f"{CHEM}/inventory", params={"conformance": "NON_CONFORMANT,NEEDS_TEST"})))["items"]
    row = next(i for i in rows if i["id"] == ids[0])
    assert row["matchedSubstance"]["group"] == NP_NPEO and row["capa"]["refNo"] == r["capaRaised"]
    again = await ok(await api.post(f"{CHEM}/screen"))
    assert r["capaRaised"] not in again["capasCreated"]
    assert any(f["chemicalId"] == ids[0] and f["group"] == NP_NPEO and f["testedValue"] == 250 for f in again["failures"])
    n = (await api.db.execute(select(func.count()).select_from(M.EsgIssueCapa).where(
        M.EsgIssueCapa.partition == P, M.EsgIssueCapa.sourceKind == "CHEMISTRY", M.EsgIssueCapa.sourceId == ids[0]))).scalar_one()
    assert n == 1

    assert (await api.post(f"{CHEM}/inventory/{ids[0]}/test", json={**test, "unit": "furlongs"})).status_code == 422
    assert (await api.post(f"{CHEM}/inventory/{ids[0]}/test", json={**test, "testedOn": days(3)})).status_code == 422
    await api.login(HR)
    assert (await api.post(f"{CHEM}/inventory/{ids[0]}/test", json=test)).status_code == 403


async def test_the_list_is_named_and_read_as_groups(api):
    await api.login(LEAD)
    d = await ok(await api.get(f"{CHEM}/rsl"))
    assert d["restrictedList"]["name"] and d["restrictedList"]["version"] and "ZDHC" not in d["restrictedList"]["name"]
    g = next(x for x in d["groups"] if x["code"] == "NP_NPEO")
    cas = {m["casNumber"] for m in g["members"]}
    assert {"25154-52-3", "9016-45-9", "127087-87-0", "68412-54-4"} <= cas and g["limitValue"] == 100 and g["limitUnit"] == "mg/kg"
    assert {m["casNumber"] for m in g["members"] if m["onList"]} == {"25154-52-3", "9016-45-9"}
    summ = await ok(await api.get(f"{CHEM}/summary"))
    assert summ["restrictedList"] == d["restrictedList"]

    # the header reads the company's own record of its list: name, version and the date it took effect
    with tenant(api.db, P):
        st = (await api.db.execute(select(M.EsgTenantSetting).where(M.EsgTenantSetting.partition == P))).scalar_one()
        st.settingsJson = {**(st.settingsJson or {}), "restrictedList": {
            "name": "KTW Restricted Substances List (RSL and MRSL)", "version": "2026.1", "effectiveFrom": "2026-04-01"}}
        await api.db.flush()
    lst = (await ok(await api.get(f"{CHEM}/summary")))["restrictedList"]
    assert lst["label"] == "KTW Restricted Substances List (RSL and MRSL), version 2026.1" and lst["effectiveFrom"] == "2026-04-01"


# ── wastewater ──────────────────────────────────────────────────────────────
async def test_a_failing_wastewater_result_raises_exactly_one_capa(api):
    s05 = await plant(api, "KTW-S05")
    checker = await checker_of(api, "KTW-S05")
    body = {"plantId": s05, "sampleDate": days(-4), "labName": "Coastline Analytical Labs", "reportRef": "CAL/WW/2026/1207",
            "results": [{"parameter": "COD", "value": 190, "unit": "mg/L"}, {"parameter": "Biochemical Oxygen Demand", "value": 12, "unit": "mg/l"},
                        {"parameter": "pH", "value": 7.2, "unit": "pH"}]}
    await api.login(CHECKER_S05)
    out = await ok(await api.post(f"{CHEM}/wastewater", json=body))
    assert out["failed"] == ["COD"] and len(out["capas"]) == 1
    capa = out["capas"][0]
    assert capa["ownerName"] == checker and due_in_30(capa["dueDate"]) and "COD" in capa["title"] and "KTW-S05" in capa["title"]
    cod = next(i for i in out["items"] if i["parameter"] == "COD")
    assert (cod["passed"], cod["side"], cod["limitMax"], cod["capa"]["refNo"]) == (False, "above", 150, capa["refNo"])
    assert next(i for i in out["items"] if i["parameter"] == "BOD5")["passed"] is True

    # the check again, and the next screening, raise nothing more
    with tenant(api.db, P):
        t = (await api.db.execute(select(M.EsgWastewaterTest).where(M.EsgWastewaterTest.id == cod["id"]))).scalar_one()
        assert t.recordedAt and t.reportRef == "CAL/WW/2026/1207"
        assert await SC.raise_ww_capas(api.db, P, None, [t], datetime.now(timezone.utc)) == []
    await api.login(LEAD)
    scr = await ok(await api.post(f"{CHEM}/screen"))
    assert capa["refNo"] not in scr["capasCreated"]
    n = (await api.db.execute(select(func.count()).select_from(M.EsgIssueCapa).where(
        M.EsgIssueCapa.partition == P, M.EsgIssueCapa.sourceKind == "WASTEWATER", M.EsgIssueCapa.sourceId == cod["id"]))).scalar_one()
    assert n == 1
    r = await api.post(f"{CHEM}/wastewater", json=body)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "ALREADY_RECORDED"

    # listed with the site CAPAs, shown on the result, closed like any other
    mine = next(c for c in (await ok(await api.get(f"{CHEM}/capas", params={"kind": "WASTEWATER"})))["items"] if c["refNo"] == capa["refNo"])
    assert mine["sourceKind"] == "WASTEWATER" and mine["wastewater"]["parameter"] == "COD" and mine["wastewater"]["value"] == 190
    assert mine["refNo"] in {c["refNo"] for c in (await ok(await api.get(f"{CHEM}/capas")))["items"]}
    ww = await ok(await api.get(f"{CHEM}/wastewater", params={"plantId": s05}))
    assert next(i for i in ww["items"] if i["id"] == cod["id"])["capa"]["ownerName"] == checker
    done = await ok(await api.post(f"{CHEM}/capas/{mine['id']}/close", json={"note": "Aeration blower repaired; retest within limits."}))
    assert done["status"] == "CLOSED"


async def test_the_seeded_exceedance_gets_its_capa_once(api):
    s11 = await plant(api, "KTW-S11")
    await api.login(LEAD)
    first = await ok(await api.post(f"{CHEM}/screen"))
    rows = (await ok(await api.get(f"{CHEM}/wastewater", params={"plantId": s11})))["items"]
    cod = [i for i in rows if i["parameter"] == "COD" and not i["passed"]]
    assert len(cod) == 1 and cod[0]["value"] == 171 and cod[0]["limit"] == "≤ 150 mg/L" and cod[0]["exceedancePct"] == 14.0
    assert cod[0]["capa"] and cod[0]["capa"]["ownerName"] == await checker_of(api, "KTW-S11")
    second = await ok(await api.post(f"{CHEM}/screen"))
    assert second["wastewaterCapasCreated"] == [] and cod[0]["capa"]["refNo"] not in second["capasCreated"]
    # raised by this screening, or already by the seed's run of the same check
    assert first["wastewaterCapasCreated"] in ([], [cod[0]["capa"]["refNo"]])
    summ = await ok(await api.get(f"{CHEM}/summary"))
    assert summ["totals"]["openCapasWastewater"] >= 1 and summ["totals"]["wastewaterFailures"] >= 1


async def test_ph_below_the_minimum_fails(api):
    s05 = await plant(api, "KTW-S05")
    await api.login(LEAD)
    out = await ok(await api.post(f"{CHEM}/wastewater", json={
        "plantId": s05, "sampleDate": days(-2), "labName": "Coastline Analytical Labs",
        "results": [{"parameter": "pH", "value": 5.4, "unit": "pH"}, {"parameter": "COD", "value": 140, "unit": "mg/L", "limitMax": 120}]}))
    assert sorted(out["failed"]) == ["COD", "pH"] and len(out["capas"]) == 2
    ph = next(i for i in out["items"] if i["parameter"] == "pH")
    assert (ph["passed"], ph["side"], ph["limitMin"], ph["limitMax"], ph["limit"]) == (False, "below", 6.0, 9.0, "6–9 pH")
    assert any("pH" in c["title"] and "below" in c["title"] for c in out["capas"])
    # a stricter consent limit given with the result is the one it is judged against
    assert next(i for i in out["items"] if i["parameter"] == "COD")["limitMax"] == 120

    # judged in code from the limits, both sides; a row from before two-sided limits keeps its single limit as the ceiling
    row = lambda v, lo, hi, single: M.EsgWastewaterTest(value=v, limitMin=lo, limitMax=hi, limitValue=single, unit="pH")  # noqa: E731
    assert not SC.ww_passed(row(5.9, 6.0, 9.0, 9.0)) and not SC.ww_passed(row(9.1, 6.0, 9.0, 9.0)) and SC.ww_passed(row(6.0, 6.0, 9.0, 9.0))
    assert SC.ww_passed(row(5.0, None, None, 9.0)) and not SC.ww_passed(row(9.5, None, None, 9.0))


async def test_who_may_record_a_site_result(api):
    s05 = await plant(api, "KTW-S05")
    body = {"plantId": s05, "sampleDate": days(-1), "labName": "Coastline Analytical Labs", "results": [{"parameter": "TSS", "value": 20, "unit": "mg/L"}]}
    for who in (CONTRIBUTOR_S06, HR):
        await api.login(who)
        assert (await api.post(f"{CHEM}/wastewater", json=body)).status_code == 403, who
    await api.login(CONTRIBUTOR_S05)
    assert (await ok(await api.post(f"{CHEM}/wastewater", json=body)))["failed"] == []
    await api.login(LEAD)
    bad = {**body, "sampleDate": days(-1), "results": [{"parameter": "Turbidity", "value": 4, "unit": "NTU"}]}
    assert (await api.post(f"{CHEM}/wastewater", json=bad)).status_code == 422
    assert (await api.post(f"{CHEM}/wastewater", json={**body, "sampleDate": days(2)})).status_code == 422
    assert (await api.post(f"{CHEM}/wastewater", json={**body, "results": [{"parameter": "COD", "value": 0.2, "unit": "g/L"}]})).status_code == 422


# ── numbering ───────────────────────────────────────────────────────────────
async def test_capa_numbers_are_per_company(api):
    async with api.maker() as s:  # not bound to a company: it sees every company's CAPAs
        kaveri = await SC.next_capa_no(s, "KAVERI")
        s.add(M.EsgIssueCapa(partition="PAGE_DEMO", refNo="ESG-CAPA-0420", sourceKind="DQ", sourceId="numbering-test", title="t", action="a",
                             ownerName="o", dueDate=date.today(), status="OPEN"))
        await s.flush()
        assert await SC.next_capa_no(s, "PAGE_DEMO") == 421
        assert await SC.next_capa_no(s, "KAVERI") == kaveri < 421
        assert await VC._next_capa_no(s, "KAVERI") == kaveri
