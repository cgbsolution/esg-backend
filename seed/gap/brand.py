"""Names, branding and sign-in addresses from the tenant config, and the feature flags.

Also cleans a database that was seeded before the config existed: the old
company name is replaced wherever it was written into text. The audit log is
left as it is, because it cannot be edited."""

from __future__ import annotations

from sqlalchemy import String, Text, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.esg import models as M
from app.esg.flags import FLAGS, set_flag
from app.esg.models_all import ALL_TABLES
from app.esg.tenancy import tenant_user_ids
from app.models.benefit import EsgBenefit
from app.models.plant import Plant
from app.models.user import User
from seed.tenants import Tenant

_LEAVE = {"EsgAuditLog", "EsgTenantSetting", "EsgRunManifest"}


async def _replace_text(db: AsyncSession, t: Tenant, old: str, new: str) -> None:
    for table in {*ALL_TABLES, EsgBenefit}:
        if table.__tablename__ in _LEAVE or not hasattr(table, "partition"):
            continue
        for col in table.__table__.columns:
            if isinstance(col.type, String | Text) and col.name not in ("id", "partition", "storageKey") and not col.name.endswith("Id"):
                await db.execute(text(f'UPDATE "{table.__tablename__}" SET "{col.name}" = replace("{col.name}", :o, :n) '
                                      f'WHERE partition = :p AND "{col.name}" LIKE :like'),
                                 {"o": old, "n": new, "p": t.partition, "like": f"%{old}%"})


async def seed(db: AsyncSession, t: Tenant) -> str:
    s = (await db.execute(select(M.EsgTenantSetting).where(M.EsgTenantSetting.partition == t.partition))).scalar_one()
    before = s.companyName
    s.companyName, s.shortName, s.cin, s.fyStartMonth = t.companyName, t.shortName, t.cin, t.fyStartMonth
    s.settingsJson = {**(s.settingsJson or {}), "demo": True, "tenant": t.slug, "apparel": t.apparel}
    if before != t.companyName:
        stem = before.removesuffix(" Ltd")
        for old, new in ((before, t.companyName), (stem, t.companyName), (stem.split()[0], t.shortName)):
            await _replace_text(db, t, old, new)
    for site in t.sites:
        p = (await db.execute(select(Plant).where(Plant.code == t.code(site["code"])))).scalar_one_or_none()
        if p:
            p.name, p.location, p.state = site["name"], site["town"], site["state"]
            prof = (await db.execute(select(M.EsgSiteProfile).where(M.EsgSiteProfile.plantId == p.id))).scalar_one()
            prof.town, prof.state = site["town"], site["state"]
            await db.execute(text('UPDATE "EsgBenefit" SET "siteName" = :n WHERE "plantId" = :i'), {"n": p.name, "i": p.id})
    ids = await tenant_user_ids(db, t.partition)
    for u in (await db.execute(select(User).where(User.id.in_(ids)))).scalars():
        local = u.email.split("@")[0]
        u.email = t.assessorEmail if u.role == "ESG_ASSESSOR" else t.email(local)
    for code in FLAGS:
        await set_flag(db, t.partition, code, True if code != "ff_apparel" else t.apparel, None)
    return f"{t.companyName}: {len(t.sites)} sites, {len(ids)} people, {len(FLAGS)} flags"
