"""Foundation: pinned runs, append-only audit, tenant scoping."""

from __future__ import annotations

import uuid
from datetime import date

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError

from app.esg import models as M
from app.esg.calc import run_calculation
from app.esg.tenancy import CrossTenantWrite, bind_tenant

LEAD = "sustainability.lead@kaveri.demo"
ADMIN = "esg.admin@kaveri.demo"


async def test_every_issued_run_is_reproducible(api):
    await api.login(LEAD)
    runs = (await api.get("/api/esg/calc/runs")).json()
    assert {r["kind"] for r in runs} >= {"FINAL", "RESTATEMENT"}
    for r in runs:
        v = (await api.post(f"/api/esg/calc/runs/{r['id']}/verify")).json()
        assert v["reproducible"], (r["title"], v)


async def test_run_still_verifies_after_the_ledger_moves_on(api):
    await api.login(LEAD)
    run = (await api.get("/api/esg/calc/runs")).json()[0]
    assert (await api.post(f"/api/esg/calc/runs/{run['id']}/verify")).json()["reproducible"]
    old = (await api.db.execute(select(M.EsgActivityRecord).where(
        M.EsgActivityRecord.partition == "KAVERI", M.EsgActivityRecord.metricCode == "ELEC_GRID_KWH", M.EsgActivityRecord.isCurrent.is_(True),
        M.EsgActivityRecord.status == "APPROVED").limit(1))).scalar_one()
    old.isCurrent, old.status = False, "SUPERSEDED"
    await api.db.commit()
    assert (await api.post(f"/api/esg/calc/runs/{run['id']}/verify")).json()["reproducible"]


async def test_run_titles_read_like_sentences(api):
    await api.login(LEAD)
    runs = (await api.get("/api/esg/calc/runs")).json()
    for r in runs:
        assert r["title"] and "seed" not in r["title"].lower() and r["id"] not in r["title"]
        if r["kind"] == "RESTATEMENT":
            assert r["title"].startswith("Restatement: ") and r["reason"]


async def test_restatement_run_without_reason_is_refused(api):
    with pytest.raises(ValueError, match="reason"):
        await run_calculation(api.db, "KAVERI", ["FY 2025-26"], "u", kind="RESTATEMENT", reason="  ")


@pytest.mark.parametrize("sql", ['UPDATE "EsgAuditLog" SET action = \'X\'', 'DELETE FROM "EsgAuditLog"', 'TRUNCATE "EsgAuditLog"'])
async def test_audit_log_cannot_be_changed(api, sql):
    with pytest.raises(DBAPIError, match="append-only"):
        async with api.db.begin_nested():
            await api.db.execute(text(sql))


async def test_ledger_value_cannot_be_changed(api):
    with pytest.raises(DBAPIError, match="cannot be changed"):
        async with api.db.begin_nested():
            await api.db.execute(text('UPDATE "EsgActivityRecord" SET value = value + 1 WHERE id = (SELECT min(id) FROM "EsgActivityRecord")'))


async def _other_tenant(api) -> M.EsgActivityRecord:
    """A second company with one site, one month and one record."""
    from app.models.plant import Plant

    tag = uuid.uuid4().hex[:8]
    pl = Plant(code=f"OTH-{tag}", name="Other", location="X", state="Y", unitType="Z")
    api.db.add_all([pl, M.EsgTenantSetting(partition="OTHER", companyName="Other Ltd")])
    await api.db.flush()
    per = M.EsgReportingPeriod(partition="OTHER", fy="FY 2025-26", periodMonth=date(2025, 4, 1), status="LOCKED")
    api.db.add_all([M.EsgSiteProfile(plantId=pl.id, partition="OTHER", siteType="MANUFACTURING"), per])
    await api.db.flush()
    rec = M.EsgActivityRecord(partition="OTHER", plantId=pl.id, periodId=per.id, periodMonth=per.periodMonth, metricCode="ELEC_GRID_KWH", value=5,
                              unit="kWh", normalisedValue=5, normalisedUnit="kWh", sourceType="MANUAL", makerId="x", status="APPROVED")
    api.db.add(rec)
    await api.db.commit()
    return rec


async def test_other_tenants_rows_are_invisible(api):
    rec = await _other_tenant(api)
    await api.login(ADMIN)
    assert (await api.get(f"/api/esg/records/{rec.id}")).status_code == 404
    items = (await api.get("/api/esg/records", params={"month": "2025-04", "limit": 500})).json()
    assert rec.id not in str(items)

    # The net works without any filter in the query, by primary key, on columns and on bulk statements.
    async with api.maker() as s:
        bind_tenant(s, "KAVERI")
        assert await s.get(M.EsgActivityRecord, rec.id) is None
        assert (await s.execute(select(M.EsgActivityRecord.id).where(M.EsgActivityRecord.id == rec.id))).first() is None
        n = (await s.execute(update(M.EsgActivityRecord).where(M.EsgActivityRecord.id == rec.id).values(comment="x"))).rowcount
        assert n == 0
    async with api.maker() as s:
        bind_tenant(s, "OTHER")
        assert await s.get(M.EsgActivityRecord, rec.id) is not None


async def test_writing_another_tenants_row_is_refused(api):
    async with api.maker() as s:
        bind_tenant(s, "KAVERI")
        s.add(M.EsgDisclosureFlag(partition="OTHER", fy="FY 2025-26", resultCode="X", reason="X"))
        with pytest.raises(CrossTenantWrite):
            await s.flush()


async def test_user_without_a_site_belongs_to_no_tenant(api):
    from app.core.security import create_access_token
    from app.models.user import User

    u = User(email=f"{uuid.uuid4().hex}@nowhere.test", name="No site", passwordHash="x", role="ESG_ADMIN")
    api.db.add(u)
    await api.db.commit()
    r = await api.get("/api/esg/me", headers={"Authorization": f"Bearer {create_access_token(u.id)}"})
    assert r.status_code == 403
