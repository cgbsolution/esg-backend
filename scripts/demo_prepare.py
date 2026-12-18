"""Make a seeded local copy ready for a recorded walkthrough (web/demo). Safe to re-run.

    python -m scripts.demo_prepare                     # the KTW sample company
    python -m scripts.demo_prepare --company-name "Kaveri Threadworks Ltd"

1. Marks the company as a demonstration company (``isDemo``), the only kind demo mode works for.
2. Names it as the walkthrough does (a fictional company; nothing about it is real).

The walkthrough uploads the seed's own November bill for Unit 01 (``<ESG_DATA_DIR>/demo-uploads``); its
meter is registered by the seed (seed.gap.intake), so nothing is registered here.

Refuses any database that is not on this machine.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from urllib.parse import urlparse

from sqlalchemy import select

from app.core.config import get_settings
from app.core.db import AsyncSessionLocal, engine
from app.esg.access import audit
from app.esg.models import EsgNarrative, EsgTenantSetting
from app.esg.tenancy import tenant
from seed import tenants


async def main(slug: str, company_name: str | None) -> None:
    t = tenants.load(slug)
    async with AsyncSessionLocal() as db:
        with tenant(db, t.partition):
            s = (await db.execute(select(EsgTenantSetting).where(EsgTenantSetting.partition == t.partition))).scalar_one_or_none()
            if s is None:
                sys.exit(f"{slug} is not loaded. Run  python -m seed.esg_demo.generate --tenant {slug}  first.")
            before = {"isDemo": s.isDemo, "companyName": s.companyName}
            s.isDemo = True
            renamed = 0
            if company_name and company_name != s.companyName:
                # Narratives written by the seed name the company; they follow the new name.
                for n in (await db.execute(select(EsgNarrative).where(EsgNarrative.partition == t.partition,
                                                                      EsgNarrative.text.contains(s.companyName)))).scalars():
                    n.text = n.text.replace(s.companyName, company_name)
                    renamed += 1
                s.companyName = company_name
            await audit(db, t.partition, None, "demo.prepare", "EsgTenantSetting", s.id, None, "demo:prepare",
                        before=before, after={"isDemo": True, "companyName": s.companyName, "narrativesRenamed": renamed})
            await db.commit()
    await engine.dispose()
    print(f"{slug}: demonstration company '{s.companyName}', narratives renamed {renamed}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tenant", default="ktw", choices=tenants.SLUGS)
    ap.add_argument("--company-name", default=None, help="show the company under this (fictional) name")
    a = ap.parse_args()
    host = urlparse(get_settings().async_database_url.replace("+asyncpg", "")).hostname
    if host not in ("127.0.0.1", "localhost", "::1") or not get_settings().is_local:
        sys.exit("Demo preparation is for a database on this machine only.")
    asyncio.run(main(a.tenant, a.company_name))
