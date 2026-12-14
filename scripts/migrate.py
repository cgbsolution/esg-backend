"""Bring the database schema up to date. Safe to re-run.

    python -m scripts.migrate

Refuses any database that is not on this machine unless you pass --allow-remote.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from urllib.parse import urlparse

from app.core.config import get_settings
from app.core.db import engine
from app.esg import models_all  # noqa: F401  (register tables)
from app.esg.migrations import run


async def main() -> None:
    async with engine.begin() as conn:
        applied = await run(conn)
    await engine.dispose()
    print("applied: " + (", ".join(applied) or "nothing, already up to date"))


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--allow-remote", action="store_true")
    args = ap.parse_args()
    host = urlparse(get_settings().async_database_url.replace("+asyncpg", "")).hostname
    if host not in ("127.0.0.1", "localhost", "::1") and not args.allow_remote:
        sys.exit(f"Refusing to migrate {host}. Pass --allow-remote if that is really intended.")
    asyncio.run(main())
