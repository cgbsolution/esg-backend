"""WS9 polish through the API: the assessor reads only, sees every override and restatement of its
engagement year, and the BRSR filing-readiness check for admins. Every test is rolled back."""

from __future__ import annotations

import re

import pytest
from fastapi.routing import APIRoute
from sqlalchemy import select, update

from app.esg import models as M
from app.esg.access import ASSESSOR_WRITES, fy_bounds
from app.esg.models_quality import AN_OVERRIDDEN, EsgEntryAnomaly
from app.main import app

ASSESSOR, PAGE_ASSESSOR = "assessor@northgate-assurance.demo", "assessor.page@northgate-assurance.demo"
ADMIN, LEAD, PAGE_ADMIN = "esg.admin@ktw.demo", "sustainability.lead@ktw.demo", "esg.admin@page.demo"
MAKER = "contributor.s01@ktw.demo"
FY = "FY 2025-26"
WRITE = {"POST", "PUT", "PATCH", "DELETE"}


async def ok(r, code: int = 200):
    assert r.status_code == code, r.text
    return r.json()


def _walk(routes):
    """Every APIRoute, also inside included routers (FastAPI keeps them nested)."""
    for r in routes:
        if isinstance(r, APIRoute):
            yield r
        elif hasattr(r, "original_router"):
            yield from _walk(r.original_router.routes)
        elif hasattr(r, "routes"):
            yield from _walk(r.routes)


def _staff_signed_in(route: APIRoute) -> bool:
    """Whether the route resolves the ESG staff context (require_esg), where the read-only rule lives."""
    def walk(dep) -> bool:
        return any(getattr(d.call, "__qualname__", "").startswith("require_esg.") or walk(d) for d in dep.dependencies)
    return walk(route.dependant)


# Routes with their own sign-in: the supplier portal (a link, a supplier session or a signed opt-out link),
# the signed bill inbox and the signed meter webhook.
OWN_SIGN_IN = (re.compile(r"^/api/esg/portal/"), re.compile(r"^/api/esg/intake/email$"),
               re.compile(r"^/api/esg/connectors/hooks/\{hook_id\}$"))


def esg_write_routes() -> list[tuple[str, str]]:
    routes = [r for r in _walk(app.routes) if r.path.startswith("/api/esg/") and r.methods & WRITE]
    other = sorted({r.path for r in routes if not _staff_signed_in(r)})
    # a staff route that skipped require_esg would escape the rule; only the portal and the inbox may
    assert other and all(any(p.match(x) for p in OWN_SIGN_IN) for x in other), other
    return sorted({(m, r.path) for r in routes if _staff_signed_in(r) for m in r.methods & WRITE})


def concrete(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "x", path)


async def engagement(api) -> dict:
    rows = await ok(await api.get("/api/esg/assessor/engagements"))
    return next(e for e in rows if e["fy"] == FY)


async def test_assessor_can_change_nothing_but_its_queries(api):
    """Every write route of the ESG API refuses an assessor, whatever the route itself checks, except
    raising and replying to its own queries and asking the read-only data chat."""
    await api.login(ASSESSOR)
    routes = esg_write_routes()
    assert len(routes) > 120  # the sweep really covers the API
    allowed, refused, leaked = [], [], []
    for method, path in routes:
        url = concrete(path)
        if any(p.match(url) for p in ASSESSOR_WRITES):
            allowed.append(path)
            continue
        r = await api.request(method, url, json={})
        (refused if r.status_code in (401, 403, 404, 405) else leaked).append((method, path, r.status_code))
    assert leaked == [], f"writes that did not refuse an assessor: {leaked}"
    assert sorted(allowed) == ["/api/esg/assessor/queries", "/api/esg/assessor/queries/{qid}/reply", "/api/esg/copilot/v2/ask"]
    # the refusal is the read-only rule, not an accident of the body
    r = await api.post("/api/esg/connectors", json={})
    assert r.status_code == 403 and "read-only" in r.json()["detail"]


async def test_assessor_reads_no_connector_credentials_or_internal_screens(api):
    """Connector credentials, the review queue, Copilot drafting and settings stay internal."""
    await api.login(ASSESSOR)
    for path in ("/api/esg/connectors", "/api/esg/review", "/api/esg/copilot/history", "/api/esg/settings", "/api/esg/value-chain/partners"):
        r = await api.get(path)
        assert r.status_code == 403, (path, r.status_code)


async def test_assessor_still_raises_and_tracks_queries(api):
    await api.login(ASSESSOR)
    e = await engagement(api)
    q = await ok(await api.post("/api/esg/assessor/queries", json={"engagementId": e["id"], "resultCode": "GHG_S1_TCO2E",
                                                                   "question": "Please share the DG set fuel logs behind this figure."}))
    await ok(await api.post(f"/api/esg/assessor/queries/{q['id']}/reply", json={"text": "Also the calibration certificate, please."}))
    mine = await ok(await api.get("/api/esg/assessor/queries", params={"engagementId": e["id"]}))
    assert any(x["id"] == q["id"] and len(x["thread"]) == 2 for x in mine)


async def test_assessor_sees_overrides_with_justification_and_restatements(api):
    await api.login(ASSESSOR)
    e = await engagement(api)
    d = await ok(await api.get("/api/esg/assessor/overrides", params={"engagementId": e["id"]}))
    assert d["fy"] == FY
    # the locked year's year-end review signed off one outlier per site, each with a reason and a justification
    assert d["overrides"], d
    assert all(o["justification"] and len(o["justification"]) >= 20 and o["reasonCode"] for o in d["overrides"])
    assert all(o["flags"] and o["reviewer"] and o["reviewedAt"] for o in d["overrides"])
    assert len({o["siteName"] for o in d["overrides"]}) == len(d["overrides"])
    assert d["restatements"] and all(r["reason"] for r in d["restatements"])
    # the count agrees with the anomaly table
    a, b = fy_bounds(FY)
    n = len({x.recordId for x in (await api.db.execute(select(EsgEntryAnomaly).where(
        EsgEntryAnomaly.partition == "KAVERI", EsgEntryAnomaly.status == AN_OVERRIDDEN,
        EsgEntryAnomaly.periodMonth >= a, EsgEntryAnomaly.periodMonth <= b))).scalars()})
    assert len(d["overrides"]) == n
    log = (await api.db.execute(select(M.EsgAuditLog).where(M.EsgAuditLog.action == "ASSESSOR_VIEW_OVERRIDES")
                                .order_by(M.EsgAuditLog.createdAt.desc()))).scalars().first()
    assert log is not None and log.detailJson["overrides"] == len(d["overrides"])


async def test_overrides_are_tenant_scoped_and_engagement_bound(api):
    await api.login(ASSESSOR)
    e = await engagement(api)
    await api.login(PAGE_ASSESSOR)
    r = await api.get("/api/esg/assessor/overrides", params={"engagementId": e["id"]})
    assert r.status_code == 404
    page_e = await engagement(api)
    d = await ok(await api.get("/api/esg/assessor/overrides", params={"engagementId": page_e["id"]}))
    assert all("KTW-" not in (o["siteName"] or "") for o in d["overrides"])
    await api.login(LEAD)  # internal people use the internal screens
    assert (await api.get("/api/esg/assessor/overrides", params={"engagementId": e["id"]})).status_code == 403


async def test_filing_readiness_names_what_is_missing(api, monkeypatch, tmp_path):
    await api.login(ADMIN)
    d = await ok(await api.get("/api/esg/brsr/filing-readiness", params={"fy": FY}))
    checks = {c["key"]: c for c in d["checks"]}
    # the report's content first, then the XBRL package
    assert set(checks) == {"narratives", "placeholders", "core", "evidence", "queries", "locked", "cin", "entry", "map"}
    assert d["ready"] is False and d["official"] is False
    assert d["ready"] == all(c["ok"] for c in d["checks"]) and d["contentReady"] == all(
        checks[k]["ok"] for k in ("narratives", "placeholders", "core", "evidence", "queries"))
    assert not checks["entry"]["ok"] and not checks["map"]["ok"]
    assert "demo" not in d["nextVersion"].lower()

    # the company's entry point is the one the export uses; with an element map the instance is official
    entry = "https://www.example.org/taxonomy/brsr/2026/brsr-entry.xsd"
    await ok(await api.patch("/api/esg/settings", json={"xbrlEntryPoint": entry}))
    emap = tmp_path / "map.json"
    emap.write_text('{"GHG_S1_TCO2E": "Scope1Emissions"}', encoding="utf-8")
    monkeypatch.setenv("ESG_BRSR_TAXONOMY_ELEMENT_MAP", str(emap))
    d = await ok(await api.get("/api/esg/brsr/filing-readiness", params={"fy": FY}))
    checks = {c["key"]: c for c in d["checks"]}
    assert checks["entry"]["ok"] and "company setting" in checks["entry"]["detail"]
    assert d["official"] is True and not checks["map"]["ok"] and checks["map"]["unmapped"]
    r = await api.get("/api/esg/brsr/export.xbrl", params={"fy": FY})
    assert r.status_code == 200 and entry in r.text and "Scope1Emissions" in r.text
    assert r.headers["X-Xbrl-Taxonomy-Version"] == f"Official taxonomy at {entry}"

    await api.login(LEAD)  # the reporting lead sees it too: it is about the report as much as the export
    assert (await api.get("/api/esg/brsr/filing-readiness", params={"fy": FY})).status_code == 200
    await api.login(MAKER)
    assert (await api.get("/api/esg/brsr/filing-readiness", params={"fy": FY})).status_code == 403


async def test_stored_taxonomy_label_no_longer_says_demo(api):
    await api.login(ADMIN)
    await api.db.execute(update(M.EsgTenantSetting).where(M.EsgTenantSetting.partition == "KAVERI").values(xbrlTaxonomyVersion=None))
    r = await api.get("/api/esg/brsr/export.xbrl", params={"fy": FY})
    assert r.status_code == 200
    assert "demo" not in r.headers["X-Xbrl-Taxonomy-Version"].lower()
    assert "demo" not in (await ok(await api.get("/api/esg/brsr/filing-readiness", params={"fy": FY})))["lastVersion"].lower()
