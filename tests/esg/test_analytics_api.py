"""WS8 through the API, in-process and rolled back: the cost curve, projects, scenarios and cited
benchmarks; roles, the flag and the other company."""

from __future__ import annotations

from sqlalchemy import select

from app.esg import models as M
from app.esg.flags import set_flag
from app.esg.models import EsgAuditLog

LEAD, ADMIN, CFO, CONTRIB = "sustainability.lead@ktw.demo", "esg.admin@ktw.demo", "cfo@ktw.demo", "contributor.s01@ktw.demo"
PAGE_ADMIN = "esg.admin@page.demo"
A = "/api/esg/analytics"


async def test_macc_orders_by_cost_and_moves_with_the_discount_rate(api):
    await api.login(LEAD)
    r = await api.get(f"{A}/macc")
    assert r.status_code == 200, r.text
    out = r.json()
    costs = [b["cost"] for b in out["bars"]]
    assert len(costs) >= 5 and costs == sorted(costs)
    x = 0.0
    for b in out["bars"]:                                       # widths are the annual abatement, laid end to end
        assert b["x0"] == x and abs(b["x1"] - b["x0"] - b["annual"]) < 1e-6
        x = b["x1"]
        assert b["validation"] in ("VALIDATED", "PENDING_VALIDATION", "REJECTED", "NOT_CLAIMED")
    assert out["discountRatePct"] == 10.0 and out["unit"] == "tCO2e"
    assert (await api.get(f"{A}/macc", params={"unit": "kL"})).json()["unit"] == "kL"
    one = (await api.get(f"{A}/macc", params={"status": "APPROVED"})).json()
    assert one["bars"] and all(b["status"] == "APPROVED" for b in one["bars"])

    await api.login(ADMIN)
    r = await api.put("/api/esg/admin/parameters/DISCOUNT_RATE", json={"value": 14.0, "source": "Board finance policy 2026"})
    assert r.status_code == 200, r.text
    await api.login(LEAD)
    dearer = {b["id"]: b["cost"] for b in (await api.get(f"{A}/macc")).json()["bars"]}
    solar = next(b for b in out["bars"] if b["lever"] == "SOLAR_ROOFTOP")
    assert dearer[solar["id"]] > solar["cost"]                  # savings later in life count for less


async def test_projects_need_a_scope_are_audited_and_need_the_strategy_permission(api):
    await api.login(LEAD)
    setup = (await api.get(f"{A}/setup")).json()
    site = setup["sites"][0]["id"]
    body = {"name": "Heat pump for dyeing", "lever": "HEAT_RECOVERY", "plantId": site, "capexInr": 4500000, "opexDeltaInr": -900000,
            "annualAbatement": 210.5, "abatementUnit": "tCO2e", "lifetimeYears": 12, "startYear": 2027, "status": "IDEA"}
    assert (await api.post(f"{A}/projects", json={**body, "scope": None})).status_code == 422
    r = await api.post(f"{A}/projects", json={**body, "scope": "S1"})
    assert r.status_code == 200, r.text
    p = r.json()
    assert p["code"].startswith("P-") and p["costPerUnit"] is not None and p["validation"] == "NOT_CLAIMED"
    assert any(b["id"] == p["id"] for b in (await api.get(f"{A}/macc")).json()["bars"])
    r = await api.put(f"{A}/projects/{p['id']}", json={**body, "scope": "S1", "status": "APPROVED", "capexInr": 5000000})
    assert r.status_code == 200 and r.json()["status"] == "APPROVED"
    log = (await api.db.execute(select(EsgAuditLog).where(EsgAuditLog.entityId == p["id"], EsgAuditLog.action == "ABATEMENT_PROJECT_EDIT"))).scalar_one()
    assert log.beforeJson == {"status": "IDEA", "capexInr": 4500000.0} and log.afterJson == {"status": "APPROVED", "capexInr": 5000000.0}

    await api.login(CFO)                                        # executives read the curve but do not edit projects
    assert (await api.get(f"{A}/macc")).status_code == 200
    assert (await api.post(f"{A}/projects", json={**body, "scope": "S1"})).status_code == 403


async def test_scenario_with_no_projects_is_the_issued_baseline(api):
    await api.login(LEAD)
    r = await api.post(f"{A}/scenarios/preview", json={"name": "Nothing changes", "assumptions": {"horizonYear": 2030}})
    assert r.status_code == 200, r.text
    body = r.json()
    years, base = body["outputs"]["years"], body["base"]
    assert years[0]["isBase"] and years[0]["fy"] == base["fy"]
    for y in years:
        assert y["scenario"] == y["baseline"] == years[0]["scenario"]
    s1 = await api.db.get(M.EsgCalcResult, base["resultIds"]["S1"])
    run = await api.db.get(M.EsgCalculationRun, s1.runId)
    assert years[-1]["scenario"]["S1"] == round(s1.value, 3) and base["runHash"] == run.outputsHash and run.kind in ("FINAL", "RESTATEMENT")

    # with growth and projects the baseline keeps growth but not the projects
    every = [p["id"] for p in (await api.get(f"{A}/projects")).json()["items"] if p["abatementUnit"] == "tCO2e"]
    r = await api.post(f"{A}/scenarios/preview", json={"name": "Plan", "assumptions": {
        "horizonYear": 2030, "productionGrowthPct": 4, "projectIds": every}})
    y = r.json()["outputs"]["years"][-1]
    assert y["scenario"]["S12_LB"] < y["baseline"]["S12_LB"] and y["baseline"]["S1"] > years[-1]["baseline"]["S1"]


async def test_saved_scenarios_reproduce_compare_export_and_go_to_the_board_pack(api):
    await api.login(LEAD)
    a = {"horizonYear": 2035, "productionGrowthPct": 3, "turnoverGrowthPct": 7, "gridFactor": {"mode": "TREND", "trendPct": -2},
         "reShare": [{"year": 2030, "pct": 50}]}
    one = (await api.post(f"{A}/scenarios", json={"name": "Grid gets cleaner", "assumptions": a})).json()
    two = (await api.post(f"{A}/scenarios", json={"name": "Grid gets cleaner again", "assumptions": a})).json()
    assert one["reproduced"] and one["inputsHash"] == two["inputsHash"] and one["outputsHash"] == two["outputsHash"]
    got = (await api.get(f"{A}/scenarios/{one['id']}")).json()
    assert got["reproduced"] and got["baseRunIsLatest"] and got["outputs"]["years"][-1]["fy"] == "FY 2034-35"
    cmp = (await api.get(f"{A}/scenarios/compare", params={"ids": f"{one['id']},{two['id']}"})).json()
    assert [x["id"] for x in cmp["items"]] == [one["id"], two["id"]] and all(x["reproduced"] for x in cmp["items"])
    csv = await api.get(f"{A}/scenarios/{one['id']}/export.csv")
    assert csv.status_code == 200 and one["outputsHash"] in csv.text and "FY 2034-35" in csv.text
    r = await api.patch(f"{A}/scenarios/{one['id']}", json={"inBoardPack": True})
    assert r.status_code == 200 and r.json()["inBoardPack"]
    assert (await api.post(f"{A}/scenarios", json={"name": "Bad", "assumptions": {"horizonYear": 2040}})).status_code == 422

    # the stored outputs are checked against a fresh computation
    s = await api.db.get(M.EsgCalcResult, got["base"]["resultIds"]["S1"])
    assert s is not None
    from app.esg.models_analytics import EsgScenario
    row = await api.db.get(EsgScenario, one["id"])
    row.outputs = {**row.outputs, "years": row.outputs["years"][:-1]}
    await api.db.flush()
    assert (await api.get(f"{A}/scenarios/{one['id']}")).json()["reproduced"] is False


async def test_flag_roles_and_the_other_company(api):
    await api.login(LEAD)
    mine = (await api.get(f"{A}/scenarios")).json()["items"][0]["id"]
    project = (await api.get(f"{A}/projects")).json()["items"][0]
    await api.login(PAGE_ADMIN)
    assert (await api.get(f"{A}/scenarios/{mine}")).status_code == 404
    assert (await api.put(f"{A}/projects/{project['id']}", json={k: project[k] for k in (
        "name", "lever", "scope", "capexInr", "opexDeltaInr", "annualAbatement", "abatementUnit", "lifetimeYears", "startYear", "status")}
    )).status_code == 404
    assert mine not in {s["id"] for s in (await api.get(f"{A}/scenarios")).json()["items"]}
    await api.login(CONTRIB)                                    # a site contributor sees company-wide plans and their own site's only
    seen = (await api.get(f"{A}/projects")).json()["items"]
    assert seen and {p["siteCode"] for p in seen} <= {None, "KTW-S01"}
    assert len(seen) < len((await (await api.login(LEAD)).get(f"{A}/projects")).json()["items"])
    await api.login(CONTRIB)
    assert (await api.post(f"{A}/scenarios", json={"name": "Mine", "assumptions": {}})).status_code == 403
    await set_flag(api.db, "KAVERI", "ff_analytics", False, None)
    await api.db.flush()
    await api.login(LEAD)
    r = await api.get(f"{A}/macc")
    assert r.status_code == 404 and "switched off" in r.json()["detail"]


async def test_benchmarks_need_a_citation_and_the_page_waits_for_one(api):
    await api.login(ADMIN)
    me = (await api.get("/api/esg/me")).json()
    assert "/benchmarks" in me["hiddenPages"]
    good = {"metricCode": "GHG_INTENSITY_REV", "value": 41.2, "unit": "tCO2e/₹ crore", "statistic": "MEDIAN", "periodLabel": "FY 2024-25",
            "peerSet": "Listed Indian apparel makers filing BRSR Core, turnover ₹500–5,000 crore", "peerCount": 14,
            "publisher": "Example industry body", "title": "Apparel sector BRSR Core review", "publicationYear": 2026,
            "url": "https://example.org/report.pdf", "locator": "Table 4"}
    bad = {**good, "url": None, "locator": None}
    assert (await api.post(f"{A}/benchmarks", json=bad)).status_code == 422
    assert (await api.post(f"{A}/benchmarks", json={**good, "peerSet": "peers"})).status_code == 422
    r = await api.post(f"{A}/benchmarks", json=good)
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["needsSourceCheck"] and b["citation"]["publicationYear"] == 2026
    assert (await api.get("/api/esg/me")).json()["hiddenPages"] == []
    assert (await api.post(f"{A}/benchmarks/{b['id']}/checked", json={"checked": True})).status_code == 409
    out = (await api.get(f"{A}/benchmarks")).json()
    m = out["metrics"][0]
    assert m["code"] == "GHG_INTENSITY_REV" and m["own"]["resultId"] and m["benchmarks"][0]["citation"]["url"].startswith("https://")
    await api.login(PAGE_ADMIN)
    assert (await api.get(f"{A}/benchmarks")).json()["count"] == 0
