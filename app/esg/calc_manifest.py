"""Pins the inputs of a calculation run so it can be re-run exactly as it was.

Ledger values, published factors and supplier figures used by a run never
change in place, but which of them are *current* does: a restatement supersedes
a record, a new factor set ends the old one, a supplier sends a better figure.
The manifest therefore stores the choice the run made: record ids, factor sets
with the dates they had, supplier overrides, site types and engine version.
``replay`` rebuilds the inputs from it and runs the engine again.
"""

from __future__ import annotations

import json
import zlib
from datetime import date

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from . import calc
from . import models as M
from .formatting import count
from .models_platform import EsgRunManifest


def pack(inp: calc.Inputs) -> bytes:
    body = {
        "engine": inp.engine, "fys": inp.fys, "records": sorted(r.id for r in inp.records),
        "sets": [{"id": s.id, "from": s.effective_from.isoformat(), "to": s.effective_to.isoformat() if s.effective_to else None}
                 for s in sorted(inp.sets, key=lambda s: s.id)],
        "overrides": [[o.partner_id, o.category_metric, o.spend_inr, o.tco2e, *([o.verified, o.source] if o.tagged else [])]
                      for o in inp.overrides],
        "siteTypes": dict(sorted(inp.site_types.items())),
    }
    if inp.extras:
        body["extras"] = inp.extras
    return zlib.compress(json.dumps(body, separators=(",", ":")).encode(), 9)


async def unpack(db: AsyncSession, partition: str, payload: bytes) -> calc.Inputs:
    b = json.loads(zlib.decompress(payload))
    ids = b["records"]
    recs: list[calc.Rec] = []
    R = M.EsgActivityRecord
    for i in range(0, len(ids), 5000):
        rows = (await db.execute(select(R.id, R.plantId, R.periodMonth, R.metricCode, R.normalisedValue)
                                 .where(R.partition == partition, R.id.in_(ids[i:i + 5000])))).all()
        recs += [calc.Rec(r[0], r[1], r[2], r[3], float(r[4])) for r in rows]
    if len(recs) != len(ids):
        gone = len(ids) - len(recs)
        raise LookupError(f"{count(gone, 'record')} used by this run {'is' if gone == 1 else 'are'} no longer in the ledger.")
    sets = []
    for s in b["sets"]:
        row = await db.get(M.EmissionFactorSet, s["id"])
        if row is None:
            raise LookupError("A factor set used by this run no longer exists.")
        fs = (await db.execute(select(M.EmissionFactor).where(M.EmissionFactor.setId == row.id))).scalars().all()
        sets.append(calc.FSet(row.id, row.code, row.version, date.fromisoformat(s["from"]), date.fromisoformat(s["to"]) if s["to"] else None,
                              {f.factorCode: (f.id, f.value) for f in fs}))
    return calc.Inputs(records=sorted(recs, key=lambda r: r.id), sets=sets, overrides=[calc.Override(*o) for o in b["overrides"]],
                       site_types=b["siteTypes"], fys=b["fys"], engine=b["engine"], extras=b.get("extras") or {})


async def _rebuild(db: AsyncSession, run: M.EsgCalculationRun) -> calc.Inputs:
    """Best reconstruction of a run issued before manifests existed, from when each record was approved."""
    R = M.EsgActivityRecord
    rows = (await db.execute(select(R).where(R.partition == run.partition, R.status.in_([M.REC_APPROVED, M.REC_SUPERSEDED]),
                                             R.periodMonth >= run.fyFrom, R.periodMonth <= run.fyTo))).scalars().all()
    then = [r for r in rows if (r.reviewedAt or r.createdAt) <= run.createdAt or not r.restatementId]
    replaced = {r.supersedesId for r in then if r.supersedesId}
    later = {r.supersedesId for r in rows if r.restatementId and r not in then}
    keep = [r for r in then if r.id not in replaced and (r.isCurrent or r.id in later)]
    sets = [s for s in await calc.load_sets(db, run.partition, statuses=(M.FACTOR_PUBLISHED, M.FACTOR_SUPERSEDED)) if s.id in set(run.factorSetIds)]
    fys = (run.totalsJson or {}).get("fys") or []
    ovs = [o for fy in fys for o in await calc.load_overrides(db, run.partition, fy)]
    return calc.Inputs(records=sorted((calc.Rec(r.id, r.plantId, r.periodMonth, r.metricCode, float(r.normalisedValue)) for r in keep), key=lambda r: r.id),
                       sets=sets, overrides=ovs, site_types=await calc.site_types(db, run.partition), fys=fys, engine=run.engineVersion)


async def inputs_of(db: AsyncSession, run: M.EsgCalculationRun) -> calc.Inputs | None:
    """The run's own inputs. None when it predates manifests and cannot be rebuilt with certainty."""
    man = await db.get(EsgRunManifest, run.id)
    if man is not None:
        return await unpack(db, run.partition, man.payload)
    inp = await _rebuild(db, run)
    if calc.hash_inputs(inp) != run.inputsHash:
        return None
    db.add(EsgRunManifest(runId=run.id, partition=run.partition, payload=pack(inp)))
    return inp


async def replay(db: AsyncSession, run: M.EsgCalculationRun) -> dict:
    """Run the engine again on the run's own inputs and compare both hashes."""
    stored = {"inputsHash": run.inputsHash, "outputsHash": run.outputsHash}
    try:
        inp = await inputs_of(db, run)
    except LookupError as e:
        return {"runId": run.id, "stored": stored, "recomputed": None, "inputsMatch": False, "outputsMatch": False, "reproducible": False, "note": str(e)}
    if inp is None:
        return {"runId": run.id, "stored": stored, "recomputed": None, "inputsMatch": False, "outputsMatch": False, "reproducible": False,
                "note": "This run was made before inputs were pinned, and they cannot be rebuilt with certainty."}
    ih, oh = calc.hash_inputs(inp), calc.outputs_hash(calc.compute_inputs(inp))
    ok_i, ok_o = ih == run.inputsHash, oh == run.outputsHash
    return {"runId": run.id, "stored": stored, "recomputed": {"inputsHash": ih, "outputsHash": oh}, "inputsMatch": ok_i, "outputsMatch": ok_o,
            "reproducible": ok_i and ok_o, "records": len(inp.records), "engineVersion": inp.engine,
            "note": None if ok_i and ok_o else "The recalculation does not match what was stored. Report this before using the figures."}

