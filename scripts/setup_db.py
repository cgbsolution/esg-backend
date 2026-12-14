"""Create the portal's tables and load its fixed catalogues. Safe to re-run.

    python -m scripts.setup_db

Refuses any database that is not on this machine unless you pass --allow-remote,
so a wrong ESG_DATABASE_URL cannot create tables somewhere unexpected.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from urllib.parse import urlparse

from app.core.config import get_settings
from app.core.db import AsyncSessionLocal, Base, engine
from app.esg import migrations, models_all  # noqa: F401  (register tables)
from app.esg.catalog import METRICS
from app.esg.frameworks import seed_catalogue
from app.esg.models import EsgMetricDefinition
from app.esg.rbac import ensure_rbac


async def main() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await migrations.run(conn)
    async with AsyncSessionLocal() as db:
        t = EsgMetricDefinition.__table__
        existing = {m["code"] for m in (await db.execute(t.select())).mappings()}
        for m in METRICS:
            if m["code"] in existing:
                await db.execute(t.update().where(EsgMetricDefinition.code == m["code"]).values(**m))
            else:
                db.add(EsgMetricDefinition(**m))
        disclosures = await seed_catalogue(db)
        roles = await ensure_rbac(db)
        await db.commit()
    await engine.dispose()
    print(f"tables: {len(Base.metadata.tables)}  metrics: {len(METRICS)}  disclosures: {disclosures}  roles: {len(roles)}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--allow-remote", action="store_true")
    args = ap.parse_args()
    host = urlparse(get_settings().async_database_url.replace("+asyncpg", "")).hostname
    if host not in ("127.0.0.1", "localhost", "::1") and not args.allow_remote:
        sys.exit(f"Refusing to create tables on {host}. Pass --allow-remote if that is really intended.")
    asyncio.run(main())
