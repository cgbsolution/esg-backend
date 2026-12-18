"""Switch every feature on (or off) for the demonstration company, with AI enabled, and score
the values already waiting for review. Each change is audited. Used by the demo reset (web/demo).

    python -m scripts.demo_features on
    python -m scripts.demo_features off

Works only on a company marked as a demonstration company, on a database on this machine.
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
from app.esg.flags import FLAGS, load_flags, set_flag
from app.esg.models import EsgTenantSetting
from app.esg.quality import service as quality
from app.esg.tenancy import tenant

ACTOR = "demo:features"


async def main(on: bool) -> None:
    async with AsyncSessionLocal() as db:
        demos = list((await db.execute(select(EsgTenantSetting).where(EsgTenantSetting.isDemo.is_(True)))).scalars())
        if not demos:
            sys.exit("No demonstration company. Run  python -m scripts.demo_prepare  first.")
        for s in demos:
            with tenant(db, s.partition):
                for code in FLAGS:
                    before = await set_flag(db, s.partition, code, on, None)
                    if bool(before) != on:
                        await audit(db, s.partition, None, "FLAG_UPDATE", "EsgFeatureFlag", code, None, ACTOR,
                                    before={"enabled": bool(before)}, after={"enabled": on})
                if on and not s.aiEnabled:
                    await audit(db, s.partition, None, "SETTINGS_UPDATE", "EsgTenantSetting", s.id, None, ACTOR,
                                before={"aiEnabled": False}, after={"aiEnabled": True})
                    s.aiEnabled = True
                await db.commit()
                scored = await quality.rescore_waiting(db, s.partition) if on else None
                if scored is not None:
                    await audit(db, s.partition, None, "QUALITY_RESCORE", "EsgEntryAnomaly", None, scored, ACTOR)
                await db.commit()
                flags = await load_flags(db, s.partition)
                print(f"{s.companyName}: {sum(flags.values())} of {len(flags)} features on, AI {'on' if s.aiEnabled else 'off'}"
                      + (f", re-scored {scored['entries']} waiting values ({scored['blocking']} blocked)" if scored else ""))
    await engine.dispose()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("state", choices=["on", "off"])
    a = ap.parse_args()
    host = urlparse(get_settings().async_database_url.replace("+asyncpg", "")).hostname
    if host not in ("127.0.0.1", "localhost", "::1") or not get_settings().is_local:
        sys.exit("Demo feature switches are for a database on this machine only.")
    asyncio.run(main(a.state == "on"))
