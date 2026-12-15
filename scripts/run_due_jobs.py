"""Run every scheduled job that is due. Use it from a scheduler when Inngest is
not configured:  python -m scripts.run_due_jobs [--at 2026-07-01T09:00+05:30]"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime

from app.core.db import engine
from app.esg import jobs


async def main(at: datetime | None) -> int:
    jobs.load_all()
    runs = await jobs.run_due(at)
    for r in runs:
        print(f"{r.job:<34} {r.status:<7} {r.resultJson or r.error or ''}")
    await engine.dispose()
    return 1 if any(r.status == "FAILED" for r in runs) else 0


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--at", type=datetime.fromisoformat, help="pretend it is this time (with offset)")
    raise SystemExit(asyncio.run(main(p.parse_args().at)))
