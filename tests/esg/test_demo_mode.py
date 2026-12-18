"""Demo mode (app/esg/demo.py) and scoring values that waited while anomaly checks were off.

Demo mode must be unreachable for a customer: the routes answer 404 unless DEMO_MODE=true, the
server is local or a dedicated demo deployment, and the company is marked as a demonstration
company. When it works, a switch gives exactly the person's own session and is audited.
"""

from __future__ import annotations

import pytest
from sqlalchemy import delete, select, update

from app.core.config import get_settings
from app.core.security import safe_decode
from app.esg import models as M
from app.esg.models import EsgAuditLog
from app.esg.models_quality import EsgEntryAnomaly
from app.models.plant import Plant

KTW = "KAVERI"
LEAD, ADMIN = "sustainability.lead@ktw.demo", "esg.admin@ktw.demo"


async def _demo_company(api, on: bool) -> None:
    await api.db.execute(update(M.EsgTenantSetting).values(isDemo=False))
    if on:
        await api.db.execute(update(M.EsgTenantSetting).where(M.EsgTenantSetting.partition == KTW).values(isDemo=True))
    await api.db.flush()


@pytest.fixture
def demo_env(monkeypatch):
    monkeypatch.setenv("DEMO_MODE", "true")
    monkeypatch.delenv("DEPLOYMENT_KIND", raising=False)
    monkeypatch.delenv("NODE_ENV", raising=False)
    monkeypatch.setattr(get_settings(), "env", "local")


async def _routes_absent(api) -> None:
    r = await api.post("/api/demo/switch-role", json={"persona": "lead"})
    assert r.status_code == 404, r.text
    assert (await api.get("/api/demo/personas")).status_code == 404


async def test_switch_is_404_when_demo_mode_is_off(api, monkeypatch):
    monkeypatch.delenv("DEMO_MODE", raising=False)
    await _demo_company(api, True)
    await _routes_absent(api)
    await api.login(LEAD)
    await _routes_absent(api)
    monkeypatch.setenv("DEMO_MODE", "yes")  # only the exact word switches it on
    await _routes_absent(api)


async def test_switch_is_404_for_a_company_that_is_not_a_demo(api, demo_env):
    await _demo_company(api, False)
    await _routes_absent(api)
    await api.login(LEAD)
    await _routes_absent(api)


async def test_hosted_server_needs_a_dedicated_demo_deployment(api, demo_env, monkeypatch):
    await _demo_company(api, True)
    monkeypatch.setattr(get_settings(), "env", "production")
    await _routes_absent(api)
    monkeypatch.setenv("DEPLOYMENT_KIND", "demo")
    assert (await api.post("/api/demo/switch-role", json={"persona": "lead"})).status_code == 200
    monkeypatch.setattr(get_settings(), "env", "local")
    monkeypatch.setenv("NODE_ENV", "production")
    monkeypatch.setenv("DEPLOYMENT_KIND", "customer")
    await _routes_absent(api)


async def test_unknown_persona_is_404(api, demo_env):
    await _demo_company(api, True)
    for p in ("root", "superuser", "esg.admin", ""):
        r = await api.post("/api/demo/switch-role", json={"persona": p})
        assert r.status_code in (404, 422), (p, r.status_code)


async def test_switch_gives_the_persons_own_session_and_is_audited(api, demo_env):
    await _demo_company(api, True)
    await api.login(LEAD)
    r = await api.post("/api/demo/switch-role", json={"persona": "contributor_s01"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["persona"] == "contributor_s01" and body["user"]["email"] == "contributor.s01@ktw.demo"
    assert body["expires_in"] == 7200
    claims = safe_decode(body["access_token"])
    assert claims["exp"] - claims["iat"] == 7200

    # The new session is exactly the contributor's: their own entries, not the review queue.
    api.headers["Authorization"] = f"Bearer {body['access_token']}"
    me = (await api.get("/api/auth/me")).json()
    assert me["email"] == "contributor.s01@ktw.demo" and me["role"] == "ESG_PLANT_CONTRIBUTOR"
    assert (await api.get("/api/esg/review")).status_code == 403

    rows = (await api.db.execute(select(EsgAuditLog).where(EsgAuditLog.partition == KTW, EsgAuditLog.action == "demo.role_switch")
                                 .order_by(EsgAuditLog.createdAt.desc()))).scalars().all()
    assert rows, "every switch is audited"
    assert rows[0].detailJson == {"from": "lead", "to": "contributor_s01"}
    assert rows[0].beforeJson == {"persona": "lead"} and rows[0].afterJson == {"persona": "contributor_s01"}


async def test_personas_list_the_demo_company_people(api, demo_env):
    await _demo_company(api, True)
    r = await api.get("/api/demo/personas")
    assert r.status_code == 200, r.text
    got = {p["persona"]: p for p in r.json()["personas"]}
    assert {"lead", "contributor_s01", "checker_s07", "cfo", "assessor", "procurement_owner"} <= set(got)
    assert got["lead"]["name"] == "Meera Iyer"
    assert r.json()["current"] is None


async def test_turning_anomaly_checks_on_scores_values_already_waiting(api):
    """The live site switched ff_anomaly on after values were submitted, and they showed "No flags"."""
    await api.login(ADMIN)
    assert (await api.put("/api/esg/admin/flags/ff_anomaly", json={"enabled": False})).status_code == 200
    await api.db.execute(delete(EsgEntryAnomaly).where(EsgEntryAnomaly.partition == KTW))
    await api.db.flush()

    r = await api.put("/api/esg/admin/flags/ff_anomaly", json={"enabled": True})
    assert r.status_code == 200, r.text
    assert r.json()["rescore"]["entries"] > 0

    async def worst(site: str, metric: str) -> list[EsgEntryAnomaly]:
        plant = (await api.db.execute(select(Plant.id).where(Plant.code == site))).scalar_one()
        return list((await api.db.execute(select(EsgEntryAnomaly).where(
            EsgEntryAnomaly.partition == KTW, EsgEntryAnomaly.plantId == plant, EsgEntryAnomaly.metricCode == metric,
            EsgEntryAnomaly.severity == "BLOCK"))).scalars())

    s01 = await worst("KTW-S01", "ELEC_GRID_KWH")
    assert s01 and any(a.suggestionJson for a in s01), "Unit 01's MWh typed as kWh is blocked with the x1000 fix"
    assert await worst("KTW-S05", "ELEC_GRID_KWH")
    assert await worst("KTW-S09", "DG_RUN_HOURS")

    # Switching it on again does not score twice.
    again = await api.put("/api/esg/admin/flags/ff_anomaly", json={"enabled": True})
    assert "rescore" not in again.json()
