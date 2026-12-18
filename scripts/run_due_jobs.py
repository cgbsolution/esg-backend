"""Run every scheduled job that is due. The API process already does this every minute
(app/esg/jobs/scheduler.py) unless ESG_SCHEDULER=off; use this from an outside scheduler
instead, or to catch up by hand:  python -m scripts.run_due_jobs [--at 2026-07-01T09:00+05:30]
A slot that already ran is not run again, so running it alongside the API is safe."""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime

from app.core.db import engine
from app.esg import jobs
from app.esg.jobs import scheduler


async def main(at: datetime | None) -> int:
    jobs.load_all()
    runs = await jobs.run_due(at, retry_failed_after=scheduler.RETRY_FAILED_AFTER)
    for r in runs:
        print(f"{r.job:<34} {r.status:<7} {r.resultJson or r.error or ''}")
    await engine.dispose()
    return 1 if any(r.status == "FAILED" for r in runs) else 0


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--at", type=datetime.fromisoformat, help="pretend it is this time (with offset)")
    raise SystemExit(asyncio.run(main(p.parse_args().at)))
