"""Factor library and Scope 3 by line item through the API (WS3).

The seed gives each company a library (IPCC defaults approved; CEA, DESNZ and EEIO
rows waiting for a source check), a relevance screen, the mapping table, the
category 1 purchase register for FY 2025-26 by supplier, a restatement run by
line item (engine 2), and three supplier-specific factors sent for approval by
the ESG admin. Every test is rolled back.
"""

from __future__ import annotations

from sqlalchemy import select, update

from app.esg import models as M
from app.esg.calc import S3_ENGINES
from app.esg.catalog import CEA_GRID
from app.esg import models_scope3 as S
from app.esg.flags import set_flag
from app.esg.tenancy import tenant
from app.models.user import User
from seed import clock

LEAD, ADMIN, PROC = "sustainability.lead@ktw.demo", "esg.admin@ktw.demo", "procurement.owner@ktw.demo"
PAGE_LEAD = "sustainability.lead@page.demo"
FY = "FY 2025-26"
LIB = "/api/esg/factors/library"
S3 = "/api/esg/scope3/v2"


async def as_(api, who: str):
    return await api.login(who)


async def ok(r, code: int = 200):
    assert r.status_code == code, r.text
    return r.json()


async def overview(api, fy: str = FY) -> dict:
    return await ok(await api.get(f"{S3}/overview", params={"fy": fy}))


async def run(api, kind: str = "FINAL", reason: str | None = None, code: int = 200) -> dict:
    body = {"kind": kind} | ({"reason": reason} if reason else {})
    return await ok(await api.post("/api/esg/calc/run", json=body), code)


async def supplier_factors(api) -> list[dict]:
    await as_(api, LEAD)
    items = (await ok(await api.get(LIB, params={"status": "SUBMITTED"})))["items"]
    return [f for f in items if f["level"] == "SUPPLIER"]


def c1(o: dict) -> dict:
    return next(c for c in o["categories"] if c["n"] == 1)


# ── acceptance ──────────────────────────────────────────────────────────────
async def test_spend_only_category_1_then_three_supplier_factors_then_restatement(api):
    # 1. spend only: no supplier reported its own figure
    async with api.maker() as s:
        with tenant(s, "KAVERI"):
            await s.execute(update(M.ValueChainPartner).where(M.ValueChainPartner.partition == "KAVERI").values(scope3EmissionsTco2e=None))
            await s.commit()
    await as_(api, LEAD)
    first = await run(api)
    o = await overview(api)
    assert o["run"]["id"] == first["runId"] and o["lineItems"]
    assert c1(o)["tco2e"] > 0 and c1(o)["shares"]["SPEND"] == 100.0 and c1(o)["shares"]["SUPPLIER_SPECIFIC"] == 0.0
    dqi_before, total_before = c1(o)["dqi"], o["total"]["tco2e"]

    # 2. three supplier-specific factors, each with its impact preview, approved by someone else
    sup = await supplier_factors(api)
    assert len(sup) == 3 and {f["kind"] for f in sup} == {"PER_UNIT", "ALLOCATION"}
    for f in sup:
        assert f["impact"]["summary"].startswith("This change would restate")
        live = await ok(await api.get(f"{LIB}/{f['id']}/impact"))
        assert live["changed"] > 0 and any(d["resultCode"] == "GHG_S3_C1" and d["fy"] == FY for d in live["diff"])
        out = await ok(await api.post(f"{LIB}/{f['id']}/approve", json={"note": "Matches the questionnaire"}))
        assert out["status"] == "APPROVED" and out["restatementRequired"] and out["checker"]

    # 3. no final run while the change waits; the restatement makes a new run
    blocked = await run(api, code=409)
    assert blocked["detail"]["restatementRequired"] and FY in blocked["detail"]["fys"]
    pend = await ok(await api.get("/api/esg/calc/pending"))
    assert pend["restatementRequired"] and {c["reason"] for c in pend["changes"]} == {"FACTOR_CHANGE"}
    await run(api, "RESTATEMENT", "short", code=422)
    second = await run(api, "RESTATEMENT", "Three suppliers' questionnaire figures approved for FY 2025-26.")
    assert second["kind"] == "RESTATEMENT" and second["resolved"] > 0
    assert not (await ok(await api.get("/api/esg/calc/pending")))["restatementRequired"]

    o2 = await overview(api)
    assert o2["run"]["id"] == second["runId"] and o2["run"]["kind"] == "RESTATEMENT"
    assert c1(o2)["shares"]["SUPPLIER_SPECIFIC"] > 0 and c1(o2)["shares"]["SPEND"] < 100.0
    assert c1(o2)["dqi"] < dqi_before
    assert o2["total"]["tco2e"] != total_before

    # 4. both runs reproduce from their manifests
    for rid in (first["runId"], second["runId"]):
        v = await ok(await api.post(f"/api/esg/calc/runs/{rid}/verify"))
        assert v["reproducible"] and v["inputsMatch"] and v["outputsMatch"], v

    # lineage of category 1 names the library factors and the lines
    cat = await ok(await api.get(f"{S3}/categories/1", params={"fy": FY}))
    lin = await ok(await api.get(f"/api/esg/calc/results/{cat['resultId']}/lineage"))
    assert {f["id"] for f in lin["libraryFactors"]} == {f["id"] for f in sup}
    assert lin["scope3LineCount"] == cat["lineCount"] > 90
    assert {ln["method"] for ln in lin["scope3Lines"]} == {"SUPPLIER_SPECIFIC", "SPEND"}
    flags = await ok(await api.get("/api/esg/flags", params={"fy": FY}))
    assert any(f["reason"] == "FACTOR_CHANGE" and f["resolvedRunId"] == second["runId"] for f in flags)


async def test_factor_change_previews_and_waits_for_a_restatement(api):
    await as_(api, ADMIN)
    body = {"name": "Road freight, regional fleet (test)", "source": "CUSTOM", "activityType": "freight.road", "activityUnit": "tkm",
            "scope": "S3", "scope3Category": 4, "level": "DEFAULT", "region": "IN", "gases": {"CO2": 0.08, "CH4": 0.0001, "N2O": 0.00002},
            "validFrom": "2023-04-01", "citation": "Fleet operator's 2024 fuel records, test value."}
    pre = await ok(await api.post(f"{LIB}/impact", json=body))
    assert pre["changed"] > 0 and "restate" in pre["summary"]
    f = await ok(await api.post(LIB, json=body))
    assert f["status"] == "DRAFT" and f["co2eAr5"] and f["co2eAr6"] and f["co2eAr5"] != f["co2eAr6"]
    f = await ok(await api.post(f"{LIB}/{f['id']}/submit"))
    assert f["status"] == "SUBMITTED" and f["impact"]["changed"] == pre["changed"]
    assert (await api.post(f"{LIB}/{f['id']}/approve", json={})).status_code == 403  # the maker
    await as_(api, LEAD)
    out = await ok(await api.post(f"{LIB}/{f['id']}/approve", json={}))
    assert out["restatementRequired"]
    await run(api, code=409)
    r = await api.post("/api/esg/periods/2026-06/lock")
    assert r.status_code == 409
    await run(api, "RESTATEMENT", "Regional fleet factor for road freight approved.")
    await run(api)  # a final run is allowed again

    # the GWP set is a change of the same kind
    pre = await ok(await api.post(f"{S3}/settings/impact", json={"gwpSet": "AR6"}))  # a preview needs no reason
    assert pre["changed"] > 0
    assert (await api.put(f"{S3}/settings", json={"gwpSet": "AR6", "reason": "short"})).status_code == 422
    out = await ok(await api.put(f"{S3}/settings", json={"gwpSet": "AR6", "reason": "Move to AR6 values for FY 2026-27."}))
    assert out["restatementRequired"] and out["gwpSet"] == "AR6"
    pend = await ok(await api.get("/api/esg/calc/pending"))
    assert "GWP_CHANGE" in {c["reason"] for c in pend["changes"]}
    await run(api, code=409)


# ── library rules ───────────────────────────────────────────────────────────
async def test_source_check_rows_are_never_used_until_checked_and_approved(api):
    await as_(api, ADMIN)
    rows = (await ok(await api.get(LIB, params={"status": "NEEDS_SOURCE_CHECK"})))["items"]
    assert not any(f["code"] == "CEA_GRID_IN" for f in rows)
    # the grid factor holds the CEA versions released by the seed's date, the same values the factor sets use
    cea = sorted((f for f in (await ok(await api.get(LIB, params={"source": "CEA"})))["items"] if f["code"] == "CEA_GRID_IN"),
                 key=lambda f: f["version"])
    released = [x for x in CEA_GRID if x[3] <= clock.as_of()]
    assert [(f["status"], f["co2ePerUnit"], f["validFrom"]) for f in cea] == [("APPROVED", v, f"{y}-04-01") for y, v, _ver, _rel in released]
    assert all("To confirm" not in f["citation"] and f"version {ver}" in f["citation"] for f, (_y, _v, ver, _r) in zip(cea, released))
    eeio = next(f for f in rows if f["code"] == "EEIO_IN_FABRIC")
    assert (await api.post(f"{LIB}/{eeio['id']}/submit")).status_code == 409
    assert (await api.get(f"{LIB}/{eeio['id']}/impact")).status_code == 409
    body = {k: eeio[k] for k in ("name", "source", "region", "activityType", "activityUnit", "scope", "scope3Category", "level", "validFrom")}
    body |= {"co2ePerUnit": 0.0081, "citation": "To confirm: still to check"}
    assert (await ok(await api.put(f"{LIB}/{eeio['id']}", json=body)))["status"] == "NEEDS_SOURCE_CHECK"
    body["citation"] = "India EEIO 2019 table, sector 'Textiles', test value."
    f = await ok(await api.put(f"{LIB}/{eeio['id']}", json=body))
    assert f["status"] == "DRAFT"
    ipcc = next(f for f in (await ok(await api.get(LIB, params={"source": "IPCC"})))["items"] if f["code"] == "IPCC_STAT_DIESEL")
    assert ipcc["status"] == "APPROVED" and ipcc["gases"] == {"CH4": 3.0, "CO2": 74100.0, "N2O": 0.6}
    assert (await ok(await api.get(f"{LIB}/{ipcc['id']}/impact")))["changed"] == 0  # reference only


async def test_only_factor_managers_draft_and_only_a_different_approver_decides(api):
    await as_(api, LEAD)
    body = {"name": "Test factor", "activityType": "spend.services", "activityUnit": "INR", "scope3Category": 1, "co2ePerUnit": 0.002,
            "validFrom": "2025-04-01", "citation": "A test citation."}
    assert (await api.post(LIB, json=body)).status_code == 403
    await as_(api, ADMIN)
    bad = await api.post(LIB, json=body | {"activityUnit": "kg"})
    assert bad.status_code == 422 and "INR" in bad.json()["detail"]["message"]
    assert (await api.post(LIB, json=body | {"level": "SUPPLIER"})).status_code == 422
    assert (await api.post(LIB, json=body | {"kind": "ALLOCATION"})).status_code == 422
    f = await ok(await api.post(LIB, json=body | {"code": "TEST_SERVICES"}))
    assert (await api.post(LIB, json=body | {"code": "TEST_SERVICES"})).status_code == 409
    await ok(await api.post(f"{LIB}/{f['id']}/submit"))
    await as_(api, LEAD)
    assert (await api.post(f"{LIB}/{f['id']}/return", json={})).status_code == 422
    r = await ok(await api.post(f"{LIB}/{f['id']}/return", json={"note": "Cite the table and row."}))
    assert r["status"] == "RETURNED"
    await as_(api, ADMIN)
    await ok(await api.put(f"{LIB}/{f['id']}", json=body | {"citation": "EEIO table 4, row 'Services', test."}))
    await ok(await api.post(f"{LIB}/{f['id']}/submit"))
    await as_(api, LEAD)
    v1 = await ok(await api.post(f"{LIB}/{f['id']}/approve", json={}))
    await run(api, "RESTATEMENT", "Services factor approved for the test.")
    # a new version cuts the old one short from its start; the old one stays on record
    await as_(api, ADMIN)
    v2 = await ok(await api.post(LIB, json=body | {"supersedesId": v1["id"], "co2ePerUnit": 0.0025, "validFrom": "2026-04-01"}))
    assert v2["code"] == "TEST_SERVICES" and v2["version"] == 2
    await ok(await api.post(f"{LIB}/{v2['id']}/submit"))
    await as_(api, LEAD)
    await ok(await api.post(f"{LIB}/{v2['id']}/approve", json={}))
    d = await ok(await api.get(f"{LIB}/{v1['id']}"))
    assert d["validTo"] == "2026-04-01" and d["status"] == "APPROVED" and [v["version"] for v in d["versions"]] == [2, 1]
    assert {a["action"] for a in d["trail"]} >= {"FACTOR_CREATE", "FACTOR_SUBMIT", "FACTOR_RETURN", "FACTOR_UPDATE", "FACTOR_APPROVE"}
    out = await ok(await api.post(f"{LIB}/{v2['id']}/retire", json={"note": "Withdrawn by the source."}))
    assert out["status"] == "RETIRED"


async def test_factor_csv_import_makes_drafts_and_explains_rejects(api):
    await as_(api, ADMIN)
    csv = ("code,name,source,activity_type,activity_unit,scope,scope3_category,level,supplier_code,kind,co2e_per_unit,gas_co2,valid_from,citation\n"
           "TEST_A,Yarn by weight,CUSTOM,material.yarn,kg,S3,1,DEFAULT,,PER_UNIT,6.1,,2025-04-01,Study X table 2\n"
           "TEST_B,Cotton fabric,CUSTOM,material.cotton_fabric,kg,S3,1,DEFAULT,,PER_UNIT,,,01-04-2025,TODO find the source\n"
           "TEST_C,Unknown,CUSTOM,spend.unknown,INR,S3,1,DEFAULT,,PER_UNIT,0.1,,2025-04-01,Somewhere\n"
           "TEST_D,Supplier,SUPPLIER,*,INR,S3,1,SUPPLIER,NOPE-1,PER_UNIT,0.1,,2025-04-01,Questionnaire\n"
           "TEST_E,No date,CUSTOM,material.yarn,kg,S3,1,DEFAULT,,PER_UNIT,6,,,Study\n")
    out = await ok(await api.post(f"{LIB}/import", files={"file": ("factors.csv", csv.encode(), "text/csv")}))
    assert [(c["code"], c["status"]) for c in out["created"]] == [("TEST_A", "DRAFT"), ("TEST_B", "NEEDS_SOURCE_CHECK")]
    why = {r["row"]: r["reason"] for r in out["rejected"]}
    assert set(why) == {4, 5, 6} and "spend.unknown" in why[4] and "NOPE-1" in why[5] and "valid_from" in why[6]
    assert (await api.post(f"{LIB}/import", files={"file": ("x.csv", b"name,citation\nA,B\n", "text/csv")})).status_code == 422


# ── Scope 3 screens ─────────────────────────────────────────────────────────
async def test_overview_lists_all_15_categories_with_relevance_methods_and_dqi(api):
    await as_(api, LEAD)
    o = await overview(api)
    assert [c["n"] for c in o["categories"]] == list(range(1, 16))
    assert o["lineItems"] and o["run"]["engineVersion"] in S3_ENGINES and o["screened"] == 14 and o["relevant"] == 9
    cats = {c["n"]: c for c in o["categories"]}
    assert cats[8]["relevance"] == "NOT_RELEVANT" and cats[8]["justification"] and cats[8]["tco2e"] is None
    assert cats[2]["relevance"] == "RELEVANT" and cats[2]["tco2e"] is None and "no data" in cats[2]["note"]
    assert cats[1]["lines"] == 95 and 1 <= cats[1]["dqi"] <= 5
    assert abs(sum(v for v in cats[1]["shares"].values()) - 100) < 0.2
    assert abs(o["total"]["tco2e"] - sum(c["tco2e"] or 0 for c in o["categories"])) < 0.01
    n = await ok(await api.get(f"{S3}/narrative", params={"fy": FY}))
    assert "14 of the 15" in n["text"] and "Cat 8" in n["text"] and "tCO2e" in n["text"]
    assert "FY FY" not in n["text"] and ".;" not in n["text"] and ".." not in n["text"]


async def test_relevance_needs_a_reason_to_exclude_and_is_audited(api):
    await as_(api, LEAD)
    assert (await api.put(f"{S3}/relevance/{FY}/14", json={"relevance": "NOT_RELEVANT"})).status_code == 422
    await ok(await api.put(f"{S3}/relevance/{FY}/14", json={"relevance": "NOT_RELEVANT", "justification": "The company has no franchises."}))
    o = await overview(api)
    assert next(c for c in o["categories"] if c["n"] == 14)["relevance"] == "NOT_RELEVANT"
    assert next(c for c in o["categories"] if c["n"] == 8)["relevance"] == "NOT_RELEVANT"  # other categories still inherit
    earlier = await overview(api, "FY 2024-25")
    assert next(c for c in earlier["categories"] if c["n"] == 14)["relevance"] == "UNDECIDED"
    rows = (await api.db.execute(select(M.EsgAuditLog).where(M.EsgAuditLog.partition == "KAVERI", M.EsgAuditLog.action == "S3_RELEVANCE",
                                                            M.EsgAuditLog.reason == "The company has no franchises."))).scalars().all()
    assert len(rows) == 1 and rows[0].beforeJson is None and rows[0].afterJson["relevance"] == "NOT_RELEVANT"
    await as_(api, PROC)
    assert (await api.put(f"{S3}/relevance/{FY}/14", json={"relevance": "RELEVANT"})).status_code == 403


async def test_hotspots_rank_suppliers_and_point_at_spend_based_lines(api):
    await as_(api, LEAD)
    h = await ok(await api.get(f"{S3}/hotspots", params={"fy": FY}))
    sup = h["suppliers"]
    assert 0 < len(sup) <= 20 and [s["tco2e"] for s in sup] == sorted((s["tco2e"] for s in sup), reverse=True)
    assert len(h["materials"]) >= 4 and h["upgrades"]
    assert all(u["advice"] for u in h["upgrades"]) and h["upgrades"][0]["tco2e"] >= h["upgrades"][-1]["tco2e"]
    reported = {s["partnerId"] for s in sup if s["mainMethod"] == "SUPPLIER_SPECIFIC"}
    assert reported and not reported & {u["partnerId"] for u in h["upgrades"]}


async def test_line_batch_import_maker_checker_and_closed_year_restatement(api):
    await as_(api, PROC)
    csv = ("category,description,supplier_code,material_group,activity_type,quantity,unit,completeness\n"
           "4,Inbound yarn,,,freight.road,1500,tkm,2\n"
           "4,Inbound fabric,,Road,,800,tkm,\n"
           "5,Cutting waste,,,waste.landfill,2500,kg,\n"
           "4,Bad unit,,,freight.road,10,kL,\n"
           "1,Unknown supplier,NOPE-9,Fabric,,100,INR,\n"
           "1,No activity,,,,5,INR,\n"
           "16,Bad category,,,freight.road,1,tkm,\n")
    b = await ok(await api.post(f"{S3}/batches/import", data={"fy": FY, "name": "Freight test"},
                                files={"file": ("lines.csv", csv.encode(), "text/csv")}))
    assert b["status"] == "SUBMITTED" and b["rowCount"] == 3 and {r["row"] for r in b["rejected"]} == {5, 6, 7, 8}
    d = await ok(await api.get(f"{S3}/batches/{b['id']}"))
    waste = next(x for x in d["lines"] if x["category"] == 5)
    assert waste["quantity"] == 2.5 and waste["unit"] == "t" and "2,500 kg × 0.001 = 2.5 t" == waste["converted"]
    assert (await api.post(f"{S3}/batches/{b['id']}/approve", json={})).status_code == 403  # the maker
    await as_(api, LEAD)
    before = await overview(api)
    out = await ok(await api.post(f"{S3}/batches/{b['id']}/approve", json={"note": "Checked against the freight invoices."}))
    assert out["status"] == "APPROVED" and out["restatementRequired"]  # FY 2025-26 is closed
    assert {d["resultCode"] for d in out["diff"]} >= {"GHG_S3_C4", "GHG_S3_C5"}
    await run(api, code=409)
    await run(api, "RESTATEMENT", "Inbound freight and waste lines for FY 2025-26.")
    after = await overview(api)
    c4 = lambda o: next(c for c in o["categories"] if c["n"] == 4)  # noqa: E731
    assert c4(after)["tco2e"] != c4(before)["tco2e"] and c4(after)["lines"] == 2
    # returning needs a reason; a decided batch cannot be decided again
    assert (await api.post(f"{S3}/batches/{b['id']}/return", json={"note": "x"})).status_code == 409


async def test_mapping_changes_are_flagged_for_closed_years(api):
    await as_(api, ADMIN)
    maps = await ok(await api.get(f"{S3}/mappings"))
    fabric = next(m for m in maps if m["category"] == 1 and m["keyValue"] == "Fabric")
    assert (await api.put(f"{S3}/mappings", json={"category": 1, "keyValue": "Fabric", "activityType": "freight.road"})).status_code == 422
    out = await ok(await api.put(f"{S3}/mappings", json={"category": 1, "keyValue": "fabric", "activityType": "spend.yarn"}))
    assert out["id"] == fabric["id"] and out["restatementRequired"]
    await as_(api, LEAD)
    assert (await ok(await api.get("/api/esg/calc/pending")))["restatementRequired"]


async def test_factor_set_approval_no_longer_runs_a_calculation(api):
    await as_(api, ADMIN)
    sets = await ok(await api.get("/api/esg/factors/sets"))
    base = next(s for s in sets if s["status"] == "PUBLISHED" and s["effectiveTo"] is None)
    d = await ok(await api.post("/api/esg/factors/sets", json={"baseSetId": base["id"], "name": "Grid update (test)", "effectiveFrom": "2026-04-01",
                                                              "changes": [{"factorCode": "GRID_ELEC_IN", "value": 0.71, "citation": "Test value"}]}))
    runs_before = len(await ok(await api.get("/api/esg/calc/runs")))
    await as_(api, LEAD)
    assert (await api.post(f"/api/esg/factors/sets/{d['id']}/approve")).status_code == 422  # a reason is required
    out = await ok(await api.post(f"/api/esg/factors/sets/{d['id']}/approve", json={"reason": "CEA baseline database update"}))
    assert out["reason"] == "CEA baseline database update"
    assert "runId" not in out and out["recalculated"] == 0 and out["restatementRequired"] and out["changed"] > 0
    assert len(await ok(await api.get("/api/esg/calc/runs"))) == runs_before
    await run(api, code=409)


# ── tenancy and the flag ────────────────────────────────────────────────────
async def test_nothing_crosses_companies(api):
    await as_(api, LEAD)
    f = (await ok(await api.get(LIB)))["items"][0]
    b = (await ok(await api.get(f"{S3}/batches")))[0]
    m = (await ok(await api.get(f"{S3}/mappings")))[0]
    sup = await supplier_factors(api)
    await as_(api, PAGE_LEAD)
    assert f["id"] not in {x["id"] for x in (await ok(await api.get(LIB)))["items"]}
    for url in (f"{LIB}/{f['id']}", f"{LIB}/{f['id']}/impact", f"{S3}/batches/{b['id']}"):
        assert (await api.get(url)).status_code == 404, url
    assert (await api.post(f"{LIB}/{sup[0]['id']}/approve", json={})).status_code == 404
    assert (await api.post(f"{S3}/batches/{b['id']}/return", json={"note": "not yours"})).status_code == 404
    await as_(api, "esg.admin@page.demo")
    assert (await api.delete(f"{S3}/mappings/{m['id']}")).status_code == 404
    assert (await api.put(f"{LIB}/{f['id']}", json={"name": "x" * 5, "activityType": "spend.yarn", "activityUnit": "INR", "validFrom": "2025-04-01",
                                                    "citation": "x" * 5})).status_code == 404


async def test_switched_off(api):
    lead = (await api.db.execute(select(User).where(User.email == LEAD))).scalar_one()
    with tenant(api.db, "KAVERI"):
        await set_flag(api.db, "KAVERI", "ff_scope3_v2", False, lead.id)
        await api.db.commit()
    await as_(api, LEAD)
    assert (await api.get(LIB)).status_code == 404
    assert (await api.get(f"{S3}/overview")).status_code == 404
    out = await run(api)
    runs = await ok(await api.get("/api/esg/calc/runs"))
    assert next(r for r in runs if r["id"] == out["runId"])["engineVersion"] not in S3_ENGINES  # line items off: no Scope 3 engine
    v = await ok(await api.post(f"/api/esg/calc/runs/{out['runId']}/verify"))
    assert v["reproducible"]
    old = await ok(await api.get("/api/esg/scope3", params={"fy": FY}))
    assert [c["category"] for c in old["categories"]] == [1, 3, 4, 5, 6, 7, 9, 12]


async def test_line_results_are_kept_per_run_and_scoped(api):
    rows = (await api.db.execute(select(S.EsgScope3LineResult.partition).distinct())).scalars().all()
    assert set(rows) == {"KAVERI", "PAGE_DEMO"}
