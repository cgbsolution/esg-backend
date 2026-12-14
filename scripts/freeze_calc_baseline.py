"""Freeze the exact inputs of stored calculation runs as a regression fixture.

    python -m scripts.freeze_calc_baseline --run <id> --run <id> --out tests/fixtures/determinism/seed_runs.json.gz

Reads a local database only. The stored run hashes are copied as they are; the
test in ``tests/esg/test_determinism.py`` recomputes them from the fixture, so
the fixture must never be regenerated to make a failing test pass.
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import json
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.engine import make_url

from app.core.config import get_settings
from app.core.db import AsyncSessionLocal
from app.esg import calc
from app.esg import models as M


async def snapshot(db, run: M.EsgCalculationRun) -> dict:
    """Rebuild the inputs of ``run`` as they stood when it was created."""
    rows = (await db.execute(select(M.EsgActivityRecord).where(
        M.EsgActivityRecord.partition == run.partition,
        M.EsgActivityRecord.status.in_([M.REC_APPROVED, M.REC_SUPERSEDED]),
        M.EsgActivityRecord.periodMonth >= run.fyFrom, M.EsgActivityRecord.periodMonth <= run.fyTo))).scalars().all()
    replaced_before = {r.supersedesId for r in rows if r.restatementId and r.createdAt <= run.createdAt}
    replaced_after = {r.supersedesId for r in rows if r.restatementId and r.createdAt > run.createdAt}
    keep = [r for r in rows if not (r.restatementId and r.createdAt > run.createdAt)
            and r.id not in replaced_before and (r.isCurrent or r.id in replaced_after)]
    sets = [s for s in await calc.load_sets(db, run.partition) if s.id in set(run.factorSetIds)]
    fys = run.totalsJson["fys"]
    overrides = [o for fy in fys for o in await calc.load_overrides(db, run.partition, fy)]
    return {
        "runId": run.id, "kind": run.kind, "inputsHash": run.inputsHash, "outputsHash": run.outputsHash,
        "recordCount": run.recordCount, "resultCount": run.resultCount, "fys": fys,
        "records": [[r.id, r.plantId, r.periodMonth.isoformat(), r.metricCode, float(r.normalisedValue)] for r in keep],
        "sets": [{"id": s.id, "code": s.code, "version": s.version, "from": s.effective_from.isoformat(),
                  "to": s.effective_to.isoformat() if s.effective_to else None, "factors": {k: list(v) for k, v in s.factors.items()}} for s in sets],
        "overrides": [[o.partner_id, o.category_metric, o.spend_inr, o.tco2e] for o in overrides],
        "siteTypes": await calc.site_types(db, run.partition),
    }


async def main(run_ids: list[str], out: Path) -> None:
    if make_url(get_settings().async_database_url).host not in ("127.0.0.1", "localhost"):
        raise SystemExit("Refusing to read a non-local database.")
    async with AsyncSessionLocal() as db:
        snaps = []
        for rid in run_ids:
            run = await db.get(M.EsgCalculationRun, rid)
            if run is None:
                raise SystemExit(f"No run {rid}")
            snaps.append(await snapshot(db, run))
    # Records shared by several runs are stored once.
    pool: dict[str, list] = {}
    for s in snaps:
        for r in s["records"]:
            pool[r[0]] = r
        s["records"] = [r[0] for r in s["records"]]
    with gzip.GzipFile(out, "wb", mtime=0) as fh:
        fh.write(json.dumps({"records": list(pool.values()), "runs": snaps}, separators=(",", ":")).encode())
    print(f"{out}: {len(pool)} records, {len(snaps)} runs, {out.stat().st_size:,} bytes")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", action="append", required=True)
    ap.add_argument("--out", type=Path, required=True)
    a = ap.parse_args()
    asyncio.run(main(a.run, a.out))
