"""F7 BRSR / BRSR Core, F8 frameworks, F9 Scope 3, F19 dashboards — live API
tests against the running ESG stack (http://127.0.0.1:8021).

Run (from esg-portal/api):
    .venv/Scripts/python.exe -m pytest tests/esg/test_reporting.py -q

Re-runnable: the only write is the Principle 7 narrative for FY 2025-26, which
is re-saved (DRAFT) and re-approved on every run.
"""

from __future__ import annotations

import os
import xml.etree.ElementTree as ET

import httpx
import pytest

BASE = os.environ.get("ESG_API", "http://127.0.0.1:8021")
PW = "demo123"
LEAD = "sustainability.lead@ktw.demo"
ADMIN = "esg.admin@ktw.demo"
EXEC = "cfo@ktw.demo"
PLANT_HEAD = "planthead.s01@ktw.demo"
MAKER = "contributor.s01@ktw.demo"
ASSESSOR = "assessor@northgate-assurance.demo"
FY = "FY 2025-26"
FY_OPEN = "FY 2026-27"
XBRLI = "{http://www.xbrl.org/2003/instance}"


@pytest.fixture(scope="module")
def c():
    with httpx.Client(base_url=BASE, timeout=300) as cl:
        yield cl


_tok: dict[str, dict] = {}


def auth(c: httpx.Client, email: str) -> dict:
    if email not in _tok:
        r = c.post("/api/auth/login", json={"email": email, "password": PW})
        assert r.status_code == 200, r.text
        _tok[email] = {"Authorization": f"Bearer {r.json()['access_token']}"}
    return _tok[email]


def get(c, email, path, **kw):
    return c.get(f"/api/esg{path}", headers=auth(c, email), **kw)


# ── F7: BRSR + Core ─────────────────────────────────────────────────────────
def test_core_has_nine_attributes_each_value_or_cannot_be_computed(c):
    for fy in (FY, FY_OPEN):
        r = get(c, LEAD, "/brsr/core", params={"fy": fy})
        assert r.status_code == 200, r.text
        attrs = r.json()["attributes"]
        assert [a["attribute"] for a in attrs] == list(range(1, 10))
        for a in attrs:
            assert a["figures"], a
            for f in a["figures"]:
                if f["computable"]:
                    assert f["value"] is not None and f["resultId"], f  # value with lineage
                else:
                    assert f["note"] and "cannot be computed" in f["note"].lower(), f
    # the locked FY is complete; the open FY explicitly says what cannot be computed
    full = get(c, LEAD, "/brsr/core", params={"fy": FY}).json()["attributes"]
    assert all(a["status"] == "COMPLETE" for a in full)
    open_ = get(c, LEAD, "/brsr/core", params={"fy": FY_OPEN}).json()["attributes"]
    assert any(not f["computable"] for a in open_ for f in a["figures"])


def test_core_figure_lineage_is_one_click(c):
    a1 = get(c, LEAD, "/brsr/core", params={"fy": FY}).json()["attributes"][0]
    rid = a1["figures"][0]["resultId"]
    r = get(c, LEAD, f"/calc/results/{rid}/lineage")
    assert r.status_code == 200, r.text


def test_brsr_sections_comparatives_and_lock_state(c):
    r = get(c, LEAD, "/brsr", params={"fy": FY})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["fys"] == ["FY 2023-24", "FY 2024-25", FY]
    assert {"A", "B"} <= set(d["sections"]) and {f"C.P{i}" for i in range(1, 10)} <= set(d["sections"])
    assert d["fyLocked"] is True
    e7 = next(x for x in d["rows"] if x["code"] == "C.P6.E7")
    s1 = next(f for f in e7["figures"] if f["resultCode"] == "GHG_S1_TCO2E")
    for fy in d["fys"]:  # 3-year comparatives, each with lineage + source badges
        cell = s1["byFy"][fy]
        assert cell and cell["resultId"] and cell["value"] is not None and cell["sources"], (fy, cell)
    assert get(c, LEAD, "/brsr", params={"fy": FY_OPEN}).json()["fyLocked"] is False


def test_xbrl_export_has_contexts_for_three_fys(c):
    r = get(c, LEAD, "/brsr/export.xbrl", params={"fy": FY})
    assert r.status_code == 200, r.text
    assert r.headers.get("X-Xbrl-Taxonomy-Version")
    root = ET.fromstring(r.content)
    assert root.tag == f"{XBRLI}xbrl"
    ctxs = root.findall(f"{XBRLI}context")
    assert len(ctxs) == 3
    starts = sorted(cx.find(f"{XBRLI}period/{XBRLI}startDate").text for cx in ctxs)
    assert starts == ["2023-04-01", "2024-04-01", "2025-04-01"]
    facts = [el for el in root if el.get("contextRef")]
    assert len(facts) > 50
    assert {f.get("contextRef") for f in facts} == {cx.get("id") for cx in ctxs}
    xsd = get(c, LEAD, "/brsr/brsr-portal.xsd", params={"fy": FY})
    assert xsd.status_code == 200 and b"xs:schema" in xsd.content
    s = get(c, LEAD, "/settings").json()
    assert s["xbrlTaxonomyVersion"] == r.headers["X-Xbrl-Taxonomy-Version"]  # recorded on export


def test_pdf_and_csv_exports(c):
    p = get(c, LEAD, "/brsr/export.pdf", params={"fy": FY})
    assert p.status_code == 200 and p.content[:4] == b"%PDF" and len(p.content) > 5000
    v = get(c, LEAD, "/brsr/export.csv", params={"fy": FY})
    assert v.status_code == 200 and v.text.startswith("Code,Disclosure")
    assert get(c, MAKER, "/brsr/export.pdf", params={"fy": FY}).status_code == 403  # needs ESG.REPORT


def test_the_pdf_calls_the_data_sample_only_for_a_demo_company(c):
    import pypdfium2
    p = get(c, LEAD, "/brsr/export.pdf", params={"fy": FY})
    first = pypdfium2.PdfDocument(p.content)[0].get_textpage().get_text_range()
    assert "Every figure can be traced to its source records" in first
    assert "Synthetic" not in first and "Sample data" not in first  # this company is not marked as a demo


def test_narrative_needs_an_approver_other_than_the_author(c):
    text = ("KTW Garments engages with policy makers only through its industry associations. "
            "No political contributions were made during the year.")
    r = c.put("/api/esg/narratives", headers=auth(c, LEAD), json={"fy": FY, "slotKey": "NARR.P7", "text": text})
    assert r.status_code == 200, r.text
    nid = r.json()["id"]
    assert r.json()["status"] == "DRAFT"
    # the author holds ESG.REPORT_APPROVE but is refused — server-side
    r = c.post(f"/api/esg/narratives/{nid}/approve", headers=auth(c, LEAD))
    assert r.status_code == 403, r.text
    # a contributor cannot write narratives at all
    r = c.put("/api/esg/narratives", headers=auth(c, MAKER), json={"fy": FY, "slotKey": "NARR.P7", "text": "x"})
    assert r.status_code == 403
    r = c.post(f"/api/esg/narratives/{nid}/approve", headers=auth(c, ADMIN))
    assert r.status_code == 200, r.text
    n = next(x for x in get(c, LEAD, "/narratives", params={"fy": FY}).json() if x["slotKey"] == "NARR.P7")
    assert n["status"] == "APPROVED" and n["approvedBy"] and n["approvedBy"] != n["author"]


# ── F8: frameworks ──────────────────────────────────────────────────────────
def _fig(view: dict, code: str, fy: str):
    for row in view["rows"]:
        for f in row["figures"]:
            if f["kind"] == "METRIC" and f["resultCode"] == code and f["byFy"].get(fy):
                return f["byFy"][fy]
    return None


@pytest.mark.parametrize("fy", [FY, FY_OPEN])
def test_framework_values_consistent(c, fy):
    seen = {}
    for fw in ("BRSR", "GRI", "CDP", "ESRS_E1", "ISSB_S2"):
        r = get(c, LEAD, f"/frameworks/{fw}", params={"fy": fy})
        assert r.status_code == 200, r.text
        cell = _fig(r.json(), "GHG_S1_TCO2E", fy)
        assert cell is not None, fw
        seen[fw] = (cell["resultId"], cell["value"])
    assert len(set(seen.values())) == 1, seen  # same result row, same value, in every framework


def test_framework_coverage_report(c):
    r = get(c, LEAD, "/frameworks", params={"fy": FY})
    assert r.status_code == 200
    d = r.json()
    assert d["runId"]
    fws = {f["framework"]: f for f in d["frameworks"]}
    assert set(fws) == {"BRSR", "BRSR_CORE", "GRI", "SASB", "ISSB_S2", "CDP", "ESRS_E1"}
    for f in fws.values():
        assert f["full"] + f["partial"] + f["notCovered"] == f["total"] > 0
    assert fws["BRSR_CORE"]["full"] == 9
    assert get(c, LEAD, "/frameworks/NOPE").status_code == 404


# ── F9: Scope 3 ─────────────────────────────────────────────────────────────
def test_scope3_categories_methods_and_dq(c):
    d = get(c, LEAD, "/scope3", params={"fy": FY}).json()
    assert [x["category"] for x in d["categories"]] == [1, 3, 4, 5, 6, 7, 9, 12]
    for x in d["categories"]:
        assert x["methodText"]
        if x["computable"]:
            assert x["resultId"] and 1 <= x["dqScore"] <= 5
    total = sum(x["value"] for x in d["categories"] if x["computable"])
    assert d["total"]["value"] == pytest.approx(total, rel=1e-6)
    assert d["supplierOverrides"] and all(o["tco2e"] > 0 for o in d["supplierOverrides"])


# ── F19: dashboards ─────────────────────────────────────────────────────────
def test_board_dashboard(c):
    r = get(c, EXEC, "/dashboard/board", params={"fy": FY})
    assert r.status_code == 200, r.text
    d = r.json()
    assert len(d["missions"]) == 9 and sum(len(m["objectives"]) for m in d["missions"]) == 28
    assert all(m["rag"] in ("GREEN", "AMBER", "RED", "NOT_TRACKED") for m in d["missions"])
    s12 = next(k for k in d["kpis"] if k["code"] == "GHG_S12_LB_TCO2E")
    assert s12["current"]["value"] and s12["prior"]["value"] and s12["yoyPct"] is not None
    assert "openQueries" in d["assurance"] and d["closeReadiness"]["completenessPct"] >= 0
    # metric objectives read the same calculated result the reports show
    core = get(c, LEAD, "/brsr/core", params={"fy": FY}).json()
    wc = next(f for a in core["attributes"] for f in a["figures"] if f["resultCode"] == "WATER_CONSUMPTION_KL")
    m2 = next(o for m in d["missions"] for o in m["objectives"] if o["metricCode"] == "WATER_CONSUMPTION_KL")
    assert m2["latestActual"]["value"] == wc["value"]
    # the board and the mission pages score every objective the same way
    ms = get(c, EXEC, "/missions").json()
    if ms["asOfFy"] == d["missionsAsOfFy"]:
        pick = lambda src: [(o["code"], o["rag"], o["progressPct"]) for m in src["missions"] for o in m["objectives"]]  # noqa: E731
        assert pick(d) == pick(ms) and [m["rag"] for m in d["missions"]] == [m["rag"] for m in ms["missions"]]
    # savings in a unit that cannot be converted are shown but never scored
    for m in d["missions"]:
        for o in m["objectives"]:
            if o["benefitCount"] and o["conversionFactor"] is None:
                assert o["progressBasis"] != "VALIDATED_BENEFITS" and o["note"]
    assert get(c, ASSESSOR, "/dashboard/board").status_code == 403


def test_plant_dashboard_scope(c):
    sites = get(c, ADMIN, "/sites").json()
    s01 = next(s for s in sites if s["code"] == "KTW-S01")
    s02 = next(s for s in sites if s["code"] == "KTW-S02")
    r = get(c, PLANT_HEAD, "/dashboard/plant", params={"fy": FY})
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["site"]["id"] == s01["id"] and [s["id"] for s in d["sites"]] == [s01["id"]]
    assert {s["code"] for s in d["series"]} == {"GHG_S1_TCO2E", "GHG_S2_LB_TCO2E", "ENERGY_TOTAL_GJ", "WATER_WITHDRAWAL_KL", "WASTE_TOTAL_T"}
    assert len(d["trend"]) == 12
    # another site is refused server-side
    r = get(c, PLANT_HEAD, "/dashboard/plant", params={"fy": FY, "plantId": s02["id"]})
    assert r.status_code == 403, r.text
    # an all-sites user can open any site
    assert get(c, ADMIN, "/dashboard/plant", params={"fy": FY, "plantId": s02["id"]}).status_code == 200
