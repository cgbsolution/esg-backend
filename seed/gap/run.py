"""Load the gap-closure demo data. See seed/gap/__init__.py."""

from __future__ import annotations

import argparse
import asyncio
import sys
from urllib.parse import urlparse

from sqlalchemy import select

from app.core.config import get_settings
from app.core.db import AsyncSessionLocal, engine
from app.esg.frameworks import seed_catalogue
from app.esg.models import EsgTenantSetting
from app.esg.tenancy import tenant
from seed import tenants

from . import analytics, anomalies, apparel, brand, connectors, intake, polish, scope3, social, suppliers, timeline

# timeline is last: it dates what the other steps did on the seed's as-of day.
STEPS = [brand, anomalies, intake, connectors, scope3, suppliers, apparel, social, analytics, polish, timeline]


def _name(step) -> str:
    return step.__name__.rsplit(".", 1)[-1]


async def main(slugs: list[str], only: list[str] | None = None) -> None:
    # The disclosure catalogue is shared and holds no tenant data. A database set up before a
    # workstream added mappings (WS6 maps BRSR social cells) keeps the old ones until it is rebuilt.
    if not only or "catalogue" in only:
        async with AsyncSessionLocal() as db:
            n = await seed_catalogue(db)
            await db.commit()
        print(f"{'(shared)':<10} {'catalogue':<12} {n} disclosures")
    for slug in slugs:
        t = tenants.load(slug)
        async with AsyncSessionLocal() as db:
            if not (await db.execute(select(EsgTenantSetting.id).where(EsgTenantSetting.partition == t.partition))).scalar_one_or_none():
                print(f"{slug}: not loaded yet, run  python -m seed.esg_demo.generate --tenant {slug}")
                continue
            for step in STEPS:
                if only and _name(step) not in only:
                    continue
                with tenant(db, t.partition):
                    out = await step.seed(db, t)
                    await db.commit()
                print(f"{slug:<10} {_name(step):<12} {out}")
    await engine.dispose()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--tenant", choices=tenants.SLUGS)
    ap.add_argument("--only", nargs="+", choices=["catalogue", *(_name(s) for s in STEPS)], help="run these steps only (each is safe to run again)")
    a = ap.parse_args()
    host = urlparse(get_settings().async_database_url.replace("+asyncpg", "")).hostname
    if host not in ("127.0.0.1", "localhost", "::1") or not get_settings().is_local:
        sys.exit("Demo data is for this machine only.")
    asyncio.run(main([a.tenant] if a.tenant else list(tenants.SLUGS), a.only))
