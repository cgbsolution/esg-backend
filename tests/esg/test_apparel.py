"""Apparel standards (WS4) through the API: Higg FEM imports and ZDHC chemistry for suppliers.

The seed maps the five fictional facilities of the synthetic Higg FEM sample to five flagged
FY 2025-26 partners, imports the sample (five assessments waiting for review), uploads a
MRSL conformance register and gives three suppliers chemical inventories and two of them
wastewater tests. Every test is rolled back.
"""

from __future__ import annotations

import csv
import io

from sqlalchemy import delete, select, update

from app.esg import models as M
from app.esg.access import EsgCtx
from app.esg.apparel import higg as H
from app.esg.calc import run_calculation
from app.esg.flags import set_flag
from app.esg.models_apparel import (H_ACCEPTED, H_SUBMITTED, H_UNMAPPED, EsgHiggAssessment, EsgHiggImport, EsgSupplierChemical, EsgZdhcWwLimit)
from app.esg.models_supplier import EsgSupplierAnomaly, EsgSupplierPrefill
from app.esg.scope3.engine import Line, dqi
from app.esg.suppliers import service as S
from app.esg.suppliers import templates as T
from app.esg.tenancy import tenant
from app.models.user import User

LEAD, ADMIN, PROC = "sustainability.lead@ktw.demo", "esg.admin@ktw.demo", "procurement.owner@ktw.demo"
PAGE_PROC, PAGE_ADMIN, PAGE_LEAD = "procurement.owner@page.demo", "esg.admin@page.demo", "sustainability.lead@page.demo"
FY = "FY 2025-26"
HIGG = "/api/esg/apparel/higg"
CHEM = "/api/esg/chemistry"
CHEM_QUESTIONS = {"HAS_ETP", "WASTEWATER_COMPLIANT", "MRSL_CONFORMANCE", "CHEM_INVENTORY"}


async def ok(r, code: int = 200):
    assert r.status_code == code, r.text
    return r.json()


async def sample(api) -> tuple[list[str], list[dict]]:
    r = await api.get(f"{HIGG}/sample")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    rd = csv.DictReader(io.StringIO(r.content.decode()))
    return list(rd.fieldnames or []), list(rd)


def as_csv(header: list[str], rows: list[dict]) -> bytes:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=header, lineterminator="\n")
    w.writeheader()
    w.writerows(rows)
    return buf.getvalue().encode()


async def upload(api, content: bytes, name: str = "higg-export.csv", code: int = 200) -> dict:
    return await ok(await api.post(f"{HIGG}/imports", files={"file": (name, content, "text/csv")}), code)


async def clear_higg(api, partition: str = "KAVERI") -> None:
    """Take the seeded import away so a test can import the sample afresh."""
    with tenant(api.db, partition):
        await api.db.execute(delete(EsgHiggAssessment).where(EsgHiggAssessment.partition == partition))
        await api.db.execute(delete(EsgHiggImport).where(EsgHiggImport.partition == partition))
        await api.db.execute(delete(EsgSupplierPrefill).where(EsgSupplierPrefill.partition == partition, EsgSupplierPrefill.source == "HIGG_FEM"))
        await api.db.flush()


async def results(api, partition: str = "KAVERI") -> dict[str, float | None]:
    """Company-level results for FY 2025-26, calculated without saving a run."""
    uid = (await api.db.execute(select(User.id).where(User.email == LEAD))).scalar_one()
    async with api.maker() as s:
        with tenant(s, partition):
            _, res, _, _ = await run_calculation(s, partition, [FY], uid, persist=False)
    return {r.code: r.value for r in res if r.plant is None and r.month is None}


async def waiting(api) -> list[dict]:
    return (await ok(await api.get(f"{HIGG}/assessments")))["items"]


async def partner(api, code: str, fy: str = FY, partition: str = "KAVERI") -> M.ValueChainPartner:
    async with api.maker() as s:
        with tenant(s, partition):
            return (await s.execute(select(M.ValueChainPartner).where(M.ValueChainPartner.partition == partition, M.ValueChainPartner.code == code,
                                                                      M.ValueChainPartner.fyLabel == fy))).scalar_one()


async def open_checks(api, code: str, rule: str) -> list[EsgSupplierAnomaly]:
    p = await partner(api, code)
    async with api.maker() as s:
        with tenant(s, "KAVERI"):
            return (await s.execute(select(EsgSupplierAnomaly).join(M.SupplierQuestionnaire, M.SupplierQuestionnaire.id == EsgSupplierAnomaly.questionnaireId)
                                    .where(M.SupplierQuestionnaire.partnerId == p.id, EsgSupplierAnomaly.ruleCode == rule,
                                           EsgSupplierAnomaly.status == "OPEN"))).scalars().all()


# ── acceptance: Higg FEM ────────────────────────────────────────────────────
async def test_sample_import_files_five_prefills_and_lifts_the_supplier_specific_share(api):
    await clear_higg(api)
    with tenant(api.db, "KAVERI"):  # no supplier figure yet: category 1 is spend-based only
        await api.db.execute(update(M.ValueChainPartner).where(M.ValueChainPartner.partition == "KAVERI")
                             .values(scope3EmissionsTco2e=None, scope3Source=None, scope3Verified=False))
        await api.db.flush()
    before = await results(api)
    assert before["S3_SHARE_SUPPLIER_C1"] == 0.0

    await api.login(PROC)
    header, rows = await sample(api)
    out = await upload(api, as_csv(header, rows), "higg-fem-sample.csv")
    assert (out["rowsRead"], out["filed"], out["unmapped"], out["rejected"], out["duplicates"]) == (5, 5, 0, 0, 0)
    items = await waiting(api)
    assert len(items) == 5 and {a["status"] for a in items} == {H_SUBMITTED}
    assert {a["higgId"] for a in items} == {f[0] for f in H.SAMPLE_FACILITIES}
    assert {a["verification"] for a in items} == {"VERIFIED", "SELF_ASSESSED"}

    # provenance on every assessment; nothing is approved by the import
    rows_db = (await api.db.execute(select(EsgHiggAssessment).where(EsgHiggAssessment.partition == "KAVERI"))).scalars().all()
    assert all(a.sourceType == "higg_import" and a.rawPayloadHash and a.evidenceIds and a.ingestedById and a.sourceRef.startswith("higg-fem-sample.csv#row")
               for a in rows_db)
    assert all(p.scope3EmissionsTco2e is None for p in [await partner(api, a["partnerCode"]) for a in items])

    # the partners' questionnaires are pre-filled for the supplier to confirm
    pre = (await api.db.execute(select(EsgSupplierPrefill).where(EsgSupplierPrefill.partition == "KAVERI", EsgSupplierPrefill.source == "HIGG_FEM",
                                                                 EsgSupplierPrefill.fy == FY))).scalars().all()
    assert {p.partnerCode for p in pre} == {a["partnerCode"] for a in items}
    assert {"S1S2_TCO2E", "ENERGY_GJ", "WATER_KL", "WASTE_T", "RENEWABLE_PCT"} <= {p.questionCode for p in pre}
    verified_codes = {a["partnerCode"] for a in items if a["verification"] == "VERIFIED"}
    assert {p.partnerCode for p in pre if p.questionCode == "S1S2_VERIFIED"} == verified_codes

    # accepted, they become supplier-specific Scope 3 and lift category 1's supplier-specific share
    for a in items:
        r = await ok(await api.post(f"{HIGG}/assessments/{a['id']}/accept", json={"comment": "Matches the facility's Higg FEM"}))
        assert r["status"] == H_ACCEPTED and r["scope3"]["changed"]
    after = await results(api)
    assert after["S3_SHARE_SUPPLIER_C1"] > before["S3_SHARE_SUPPLIER_C1"]
    assert after["S3_DQI_C1"] < before["S3_DQI_C1"]
    p = await partner(api, items[0]["partnerCode"])
    acc = next(x for x in (await ok(await api.get(f"{HIGG}/assessments", params={"state": "ACCEPTED"})))["items"] if x["id"] == items[0]["id"])
    assert p.scope3Source == "higg_import" and p.scope3EmissionsTco2e == acc["allocatedTco2e"] > 0
    # FY 2025-26 is issued: the change waits for a restatement
    pend = await ok(await api.get("/api/esg/calc/pending"))
    assert pend["restatementRequired"] and "SCOPE3_DATA" in {c["reason"] for c in pend["changes"]}


async def test_verified_ranks_above_self_assessed(api):
    line = Line("k", FY, 1, None, 1.0, "INR", reported=10.0)
    v, vp = dqi(Line("k", FY, 1, None, 1.0, "INR", reported=10.0, verified=True), None, "SUPPLIER_SPECIFIC")
    s, sp = dqi(line, None, "SUPPLIER_SPECIFIC")
    assert vp["reliability"] == 1 and sp["reliability"] == 3 and v < s

    await api.login(PROC)
    items = await waiting(api)
    ver = next(a for a in items if a["verification"] == "VERIFIED")
    sa = next(a for a in items if a["verification"] == "SELF_ASSESSED")
    for a in (ver, sa):
        await ok(await api.post(f"{HIGG}/assessments/{a['id']}/accept", json={}))
    p, q = await partner(api, ver["partnerCode"]), await partner(api, sa["partnerCode"])
    assert p.scope3Verified and p.scope3Source == "higg_import" and not q.scope3Verified and q.scope3Source == "higg_import"

    # in the restated run, the verified supplier's line scores better on reliability than the self-assessed one
    await api.login(LEAD)
    await ok(await api.post("/api/esg/calc/run", json={"kind": "RESTATEMENT", "reason": "Two suppliers' Higg FEM accepted for FY 2025-26."}))
    lines = (await ok(await api.get("/api/esg/scope3/v2/categories/1", params={"fy": FY})))["lines"]
    lv = next(x for x in lines if x["partnerId"] == p.id and x["method"] == "SUPPLIER_SPECIFIC")
    ls = next(x for x in lines if x["partnerId"] == q.id and x["method"] == "SUPPLIER_SPECIFIC")
    assert lv["dqiParts"]["reliability"] == 1 and ls["dqiParts"]["reliability"] == 3 and lv["dqi"] < ls["dqi"]
    assert lv["factorLabel"] == "Supplier's Higg FEM, accepted in review (verified)" and ls["factorLabel"] == "Supplier's Higg FEM, accepted in review"

    # a self-assessed figure from another source does not replace a verified one
    async with api.maker() as s:
        with tenant(s, "KAVERI"):
            proc = (await s.execute(select(User).where(User.email == PROC))).scalar_one()
            ctx = EsgCtx(user=proc, partition="KAVERI", setting=None, site_ids=[], all_sites=True)  # type: ignore[arg-type]
            pp = await s.get(M.ValueChainPartner, p.id)
            r = await S.set_supplier_figure(s, ctx, pp, 1.0, source="supplier_portal", verified=False, ref="questionnaire:x", cause_id="x", detail={})
            assert r.get("kept") and pp.scope3EmissionsTco2e == p.scope3EmissionsTco2e and pp.scope3Source == "higg_import"


async def test_duplicates_are_skipped_unmapped_facilities_wait_and_a_return_withdraws_the_prefill(api):
    await api.login(PROC)
    header, rows = await sample(api)
    again = await upload(api, as_csv(header, rows))
    assert again["duplicates"] == 5 and again["filed"] == 0

    new = dict(rows[0])
    new[header[0]], new[header[1]] = "HGF-482399", "Bhavani Trims Unit 2"
    out = await upload(api, as_csv(header, [new]))
    assert out["unmapped"] == 1 and out["filed"] == 0 and "not mapped" in out["problems"][0]["message"]
    um = (await ok(await api.get(f"{HIGG}/assessments", params={"state": "UNMAPPED"})))["items"]
    assert [a["higgId"] for a in um] == ["HGF-482399"] and um[0]["status"] == H_UNMAPPED
    assert (await api.post(f"{HIGG}/assessments/{um[0]['id']}/accept", json={})).status_code == 409

    assert (await api.put(f"{HIGG}/facilities/HGF-482399", json={"partnerCode": "VCP-999", "sharePct": 30})).status_code == 422
    assert (await api.put(f"{HIGG}/facilities/HGF-482399", json={"partnerCode": "VCP-038", "sharePct": 130})).status_code == 422
    m = await ok(await api.put(f"{HIGG}/facilities/HGF-482399", json={"partnerCode": "VCP-038", "sharePct": 30}))
    assert m["filed"] == 1
    a = next(x for x in await waiting(api) if x["higgId"] == "HGF-482399")
    assert a["partnerCode"] == "VCP-038"
    pre = lambda: api.db.execute(select(EsgSupplierPrefill).where(EsgSupplierPrefill.partition == "KAVERI", EsgSupplierPrefill.partnerCode == "VCP-038",  # noqa: E731
                                                                  EsgSupplierPrefill.source == "HIGG_FEM"))
    assert (await pre()).scalars().all()

    assert (await api.post(f"{HIGG}/assessments/{a['id']}/return", json={"comment": "x"})).status_code == 422
    await ok(await api.post(f"{HIGG}/assessments/{a['id']}/return", json={"comment": "Wrong facility: this is the trims unit of another supplier."}))
    api.db.expire_all()
    assert not (await pre()).scalars().all()
    log = (await api.db.execute(select(M.EsgAuditLog).where(M.EsgAuditLog.entityId == a["id"], M.EsgAuditLog.action == "HIGG_RETURN"))).scalar_one()
    assert log.beforeJson == {"status": H_SUBMITTED} and log.afterJson == {"status": "RETURNED"}


async def test_a_blocking_check_needs_a_reason_and_a_justification(api):
    await api.login(PROC)
    header, rows = await sample(api)
    bad = dict(rows[0])
    water = next(h for h in header if h.startswith("Water - Municipal"))
    bad[water] = "-500"
    out = await upload(api, as_csv(header, [bad]))
    assert out["filed"] == 1
    a = next(x for x in await waiting(api) if x["higgId"] == bad[header[0]])
    assert any(c["rule"] == "NEGATIVE" and c["severity"] == "BLOCK" for c in a["checks"])
    assert len([x for x in await waiting(api) if x["higgId"] == bad[header[0]]]) == 1, "the changed row replaces the one waiting"

    r = await api.post(f"{HIGG}/assessments/{a['id']}/accept", json={})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "JUSTIFICATION_REQUIRED"
    r = await api.post(f"{HIGG}/assessments/{a['id']}/accept", json={"reasonCode": "VERIFIED_WITH_SITE", "justification": "too short"})
    assert r.status_code == 422
    done = await ok(await api.post(f"{HIGG}/assessments/{a['id']}/accept", json={
        "reasonCode": "VERIFIED_WITH_SITE", "justification": "The facility re-stated the water line by mail; the minus sign is a typo."}))
    assert done["overridden"] == ["NEGATIVE"]
    log = (await api.db.execute(select(M.EsgAuditLog).where(M.EsgAuditLog.entityId == a["id"], M.EsgAuditLog.action == "HIGG_ACCEPT"))).scalar_one()
    assert log.reason.startswith("Verified with site") and "typo" in log.reason


async def test_template_is_admin_only_and_audited(api):
    await api.login(PROC)
    t = await ok(await api.get(f"{HIGG}/template"))
    assert not t["canEdit"] and not t["problems"] and t["template"]["columns"]["higgId"]["header"] == "Higg Facility ID"
    body = {"columns": {"higgId": {"header": "Facility Higg ID"}}, "verifiedValues": ["Verified", "vFEM"], "reason": "Our export names it so"}
    assert (await api.put(f"{HIGG}/template", json=body)).status_code == 403
    await api.login(ADMIN)
    out = await ok(await api.put(f"{HIGG}/template", json=body))
    assert out["template"]["columns"]["higgId"]["header"] == "Facility Higg ID"
    assert (await api.put(f"{HIGG}/template", json={**body, "columns": {"higgId": {"header": ""}}})).status_code == 422
    log = (await api.db.execute(select(M.EsgAuditLog).where(M.EsgAuditLog.partition == "KAVERI", M.EsgAuditLog.action == "CONFIG_CHANGE")
                                .order_by(M.EsgAuditLog.createdAt.desc()).limit(1))).scalar_one()
    assert log.detailJson == {"setting": "higgColumns"} and log.reason == "Our export names it so"
    await api.login(PROC)
    header, _ = await sample(api)
    assert header[0] == "Facility Higg ID"


# ── acceptance: ZDHC ────────────────────────────────────────────────────────
async def test_a_chemical_not_on_the_list_is_flagged_and_contradicts_the_mrsl_answer(api):
    await api.login(LEAD)
    lst = await ok(await api.get(f"{CHEM}/zdhc/list"))
    assert lst["current"]["kind"] == "MRSL_CONFORMANCE" and "conformance register" in lst["current"]["version"]
    seeded = {s["partnerCode"]: s for s in (await ok(await api.get(f"{CHEM}/suppliers")))["items"]}
    assert seeded["VCP-001"]["notFound"] == 1 and seeded["VCP-001"]["findings"] >= 1

    assert (await api.post(f"{CHEM}/suppliers/VCP-999/inventory", json={"productName": "X product", "formulator": "Y co"})).status_code == 404
    assert (await api.post(f"{CHEM}/suppliers/VCP-036/inventory", json={"productName": "X product", "formulator": "Y co",
                                                                         "casNumber": "not-a-cas"})).status_code == 422
    line = await ok(await api.post(f"{CHEM}/suppliers/VCP-036/inventory", json={
        "productName": "Unlisted Levelling Agent LV-3", "formulator": "Tunga Speciality Chemicals", "quantityKg": 140, "usage": "Dyeing"}))
    assert line["conformance"] == "UNSCREENED" and line["provenance"]["sourceType"] == "manual"
    assert not await open_checks(api, "VCP-036", "AUDIT_CONTRADICTION")
    out = await ok(await api.post(f"{CHEM}/suppliers/VCP-036/screen"))
    assert out["findings"] == 1

    detail = await ok(await api.get(f"{CHEM}/suppliers/VCP-036"))
    nf = next(c for c in detail["chemicals"] if c["id"] == line["id"])
    assert nf["conformance"] == "NOT_FOUND" and "Not on the ZDHC conformance list" in nf["screenNote"]
    assert [f["area"] for f in detail["findings"] if f["source"] == "ZDHC"] == ["Chemical management"]
    blocks = await open_checks(api, "VCP-036", "AUDIT_CONTRADICTION")
    assert [b.questionCode for b in blocks] == ["MRSL_CONFORMANCE"] and "ZDHC screening" in blocks[0].explanation
    assert blocks[0].severity == "BLOCK"

    # the site screen still finds the three lines above their group's limit, the one without a lab result, and reports the suppliers alongside
    s = await ok(await api.post(f"{CHEM}/screen"))
    assert s["nonConformant"] == 3 and s["needsTest"] == 1 and s["notFound"] == 0 and s["suppliers"]["notFound"] >= 2

    # the product taken off the inventory clears the finding and the contradiction
    with tenant(api.db, "KAVERI"):
        await api.db.execute(delete(EsgSupplierChemical).where(EsgSupplierChemical.id == line["id"]))
        await api.db.flush()
    await ok(await api.post(f"{CHEM}/suppliers/VCP-036/screen"))
    assert not await open_checks(api, "VCP-036", "AUDIT_CONTRADICTION")


async def test_supplier_inventory_upload_replaces_the_last_upload(api):
    await api.login(LEAD)
    body = as_csv(["Product Name", "Formulator", "CAS Number", "Quantity (kg)"],
                  [{"Product Name": "Nirspin SP-3", "Formulator": "Nirmal Auxichem LLP", "CAS Number": "", "Quantity (kg)": "1,200"},
                   {"Product Name": "Unlabelled Finishing Oil", "Formulator": "Tunga Speciality Chemicals", "CAS Number": "50-00-0", "Quantity (kg)": "15"},
                   {"Product Name": "Bad line", "Formulator": "x", "CAS Number": "12", "Quantity (kg)": "1"}])
    up = lambda: api.post(f"{CHEM}/suppliers/VCP-037/inventory/upload", files={"file": ("inventory.csv", body, "text/csv")})  # noqa: E731
    first = await ok(await up())
    assert first["lines"] == 2 and first["replaced"] == 0 and len(first["problems"]) == 1
    second = await ok(await up())
    assert second["lines"] == 2 and second["replaced"] == 2
    await ok(await api.post(f"{CHEM}/suppliers/VCP-037/screen"))
    d = await ok(await api.get(f"{CHEM}/suppliers/VCP-037"))
    conf = {c["productName"]: c["conformance"] for c in d["chemicals"]}
    # formaldehyde declared, no lab result: it needs one, and it is still a finding on the partner
    assert conf == {"Unlabelled Finishing Oil": "NEEDS_TEST", "Nirspin SP-3": "CONFORMANT"}
    assert any(f["source"] == "ZDHC" and "CAS 50-00-0" in f["note"] for f in d["findings"])


async def test_a_failed_wastewater_test_becomes_a_finding_in_the_year_it_was_sampled(api):
    await api.login(LEAD)
    lim = await ok(await api.get(f"{CHEM}/zdhc/limits"))
    cod = next(x for x in lim["items"] if x["parameter"] == "COD")
    assert cod["limitMax"] == 150 and cod["status"] == "verified" and "V2.2" in cod["citation"]

    body = {"facilityName": "Noyyal Yarn Spinners", "sampleDate": "2025-10-02", "labName": "Greenfield Environmental Laboratory",
            "results": [{"parameter": "COD", "value": 210, "unit": "mg/L"}, {"parameter": "pH", "value": 7.1, "unit": "pH"},
                        {"parameter": "Biochemical Oxygen Demand", "value": 12, "unit": "mg/l"}, {"parameter": "Turbidity", "value": 4, "unit": "NTU"}]}
    out = await ok(await api.post(f"{CHEM}/suppliers/VCP-036/wastewater", json=body))
    assert out["failed"] == ["COD"] and out["noLimit"] == ["Turbidity"]
    assert {t["parameter"] for t in out["items"]} == {"COD", "pH", "BOD5", "Turbidity"}
    cur, last = await partner(api, "VCP-036"), await partner(api, "VCP-036", "FY 2024-25")
    ww = [f for f in (cur.auditFindingSummary or {}).get("findings", []) if f.get("source") == "ZDHC_WASTEWATER"]
    assert len(ww) == 1 and ww[0]["area"] == "Wastewater" and ww[0]["result"] == "NC" and "COD 210" in ww[0]["note"]
    assert not [f for f in (last.auditFindingSummary or {}).get("findings", []) if f.get("source") == "ZDHC_WASTEWATER"]
    assert "WASTEWATER_COMPLIANT" in {b.questionCode for b in await open_checks(api, "VCP-036", "AUDIT_CONTRADICTION")}

    old = await ok(await api.post(f"{CHEM}/suppliers/VCP-036/wastewater", json={**body, "sampleDate": "2024-12-01", "results": body["results"][:1]}))
    assert old["failed"] == ["COD"]
    last = await partner(api, "VCP-036", "FY 2024-25")
    assert [f["area"] for f in last.auditFindingSummary["findings"] if f.get("source") == "ZDHC_WASTEWATER"] == ["Wastewater"]

    r = await api.post(f"{CHEM}/suppliers/VCP-036/wastewater", json={**body, "results": [{"parameter": "COD", "value": 0.2, "unit": "g/L"}]})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "UNIT_MISMATCH"
    assert (await api.post(f"{CHEM}/suppliers/VCP-036/wastewater", json={**body, "sampleDate": "2099-01-01"})).status_code == 422


async def test_limit_changes_are_admin_only_and_audited(api):
    await api.login(LEAD)
    cod = next(x for x in (await ok(await api.get(f"{CHEM}/zdhc/limits")))["items"] if x["parameter"] == "COD")
    body = {"limitMax": 120, "status": "verified", "citation": "Company consent order 2026", "reason": "Our consent is stricter"}
    assert (await api.put(f"{CHEM}/zdhc/limits/{cod['id']}", json=body)).status_code == 403
    await api.login(ADMIN)
    assert (await ok(await api.put(f"{CHEM}/zdhc/limits/{cod['id']}", json=body)))["limitMax"] == 120
    log = (await api.db.execute(select(M.EsgAuditLog).where(M.EsgAuditLog.entityId == cod["id"]))).scalar_one()
    assert log.beforeJson["limitMax"] == 150 and log.afterJson["limitMax"] == 120 and log.reason == "Our consent is stricter"


# ── switched off, and nothing crosses companies ─────────────────────────────
async def test_switched_off_hides_apparel_routes_and_questions(api):
    defn = await S.definition(api.db, "KAVERI", T.CODE, 2)
    assert CHEM_QUESTIONS <= {q["code"] for s in defn["sections"] for q in s["questions"]}
    with tenant(api.db, "KAVERI"):
        await set_flag(api.db, "KAVERI", "ff_apparel", False, None)
        await api.db.flush()
    await api.login(PROC)
    for url in (f"{HIGG}/assessments", f"{HIGG}/facilities", f"{HIGG}/template", f"{HIGG}/imports"):
        assert (await api.get(url)).status_code == 404, url
    await api.login(LEAD)
    for url in (f"{CHEM}/summary", f"{CHEM}/inventory", f"{CHEM}/suppliers", f"{CHEM}/zdhc/list", f"{CHEM}/zdhc/limits"):
        assert (await api.get(url)).status_code == 404, url
    assert (await api.post(f"{CHEM}/screen")).status_code == 404
    defn = await S.definition(api.db, "KAVERI", T.CODE, 2)
    assert not CHEM_QUESTIONS & {q["code"] for s in defn["sections"] for q in s["questions"]}
    assert all(s["questions"] for s in defn["sections"])
    await api.login(PAGE_LEAD)
    assert (await api.get(f"{CHEM}/suppliers")).status_code == 200


async def test_nothing_crosses_companies(api):
    await api.login(PROC)
    mine = await waiting(api)
    await api.login(LEAD)
    lim = (await ok(await api.get(f"{CHEM}/zdhc/limits")))["items"][0]
    chems = (await ok(await api.get(f"{CHEM}/suppliers/VCP-001")))["chemicals"]
    await api.login(PAGE_PROC)
    theirs = await waiting(api)
    assert len(theirs) == 5 and not {a["id"] for a in mine} & {a["id"] for a in theirs}
    assert (await api.get(f"{HIGG}/assessments/{mine[0]['id']}")).status_code == 404
    assert (await api.post(f"{HIGG}/assessments/{mine[0]['id']}/accept", json={})).status_code == 404
    assert (await api.post(f"{HIGG}/assessments/{mine[0]['id']}/return", json={"comment": "not yours at all"})).status_code == 404
    await api.login(PAGE_LEAD)
    page_chems = (await ok(await api.get(f"{CHEM}/suppliers/VCP-001")))["chemicals"]
    assert not {c["id"] for c in chems} & {c["id"] for c in page_chems}
    await api.login(PAGE_ADMIN)
    assert (await api.put(f"{CHEM}/zdhc/limits/{lim['id']}", json={"limitMax": 1, "status": "verified", "citation": "x" * 6,
                                                                   "reason": "not yours"})).status_code == 404
    kaveri_limit = await api.db.get(EsgZdhcWwLimit, lim["id"])
    assert kaveri_limit.partition == "KAVERI" and kaveri_limit.limitMax == lim["limitMax"]


# ── determinism ─────────────────────────────────────────────────────────────
async def test_runs_made_before_still_verify_and_a_restatement_with_higg_data_reproduces(api):
    await api.login(LEAD)
    runs = await ok(await api.get("/api/esg/calc/runs"))
    for r in runs[:3]:
        v = await ok(await api.post(f"/api/esg/calc/runs/{r['id']}/verify"))
        assert v["reproducible"] and v["inputsMatch"] and v["outputsMatch"], v
    await api.login(PROC)
    ver = next(a for a in await waiting(api) if a["verification"] == "VERIFIED")
    await ok(await api.post(f"{HIGG}/assessments/{ver['id']}/accept", json={}))
    await api.login(LEAD)
    out = await ok(await api.post("/api/esg/calc/run", json={"kind": "RESTATEMENT", "reason": "Verified Higg FEM accepted for a fabric mill."}))
    v = await ok(await api.post(f"/api/esg/calc/runs/{out['runId']}/verify"))
    assert v["reproducible"] and v["inputsMatch"] and v["outputsMatch"], v
    assert out["runId"] != runs[0]["id"]
