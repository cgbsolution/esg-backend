"""The social results of a calculation run (WS6).

Added to a run when the company uses the BRSR social forms (``Inputs.extras["social"]``
names the catalogue version, so the manifest says which tables the run worked
out). Every other result of the run is left exactly as the engine made it; a
result the engine already gives (POSH complaints, the share of wages paid to
women) is read, never made twice.

For each financial year: an entered figure is the year's approved entries,
added up (the latest one for a rate, a median or a yes / no); a worked-out cell
is ``catalog.evaluate`` over those figures. Each result lists the ledger entries
it came from, so lineage reaches the entry and, for the SafeOps360 figures, the
incidents behind it.
"""

from __future__ import annotations

from collections import defaultdict

from ..access import fy_of
from ..calc import Inputs, Result, _r
from . import catalog as C


def extras() -> dict:
    return {"catalogue": C.VERSION}


def extend(inp: Inputs, base: list[Result]) -> list[Result]:
    have = {(r.code, r.fy): r for r in base if r.plant is None and r.month is None}
    by_fy: dict[str, dict[str, list]] = defaultdict(lambda: defaultdict(list))
    for r in inp.records:
        if r.metric in C.INPUTS:
            by_fy[fy_of(r.month)][r.metric].append(r)
    out = list(base)
    for fy in inp.fys:
        recs = by_fy.get(fy, {})
        values: dict[str, float | None] = {code: r.value for (code, f), r in have.items() if f == fy}
        ids: dict[str, list[str]] = {code: list(r.inputs) for (code, f), r in have.items() if f == fy}
        for code, spec in C.INPUTS.items():
            if (code, fy) in have:
                continue
            rs = recs.get(code, [])
            if not rs:
                value = None
            elif spec.agg == "LAST":
                value = sorted(rs, key=lambda x: (x.month, x.plant or "", x.id))[-1].value
            else:
                value = _r(sum(x.value for x in rs))
            values[code], ids[code] = value, sorted(x.id for x in rs)
            how = "latest approved entry of the year" if spec.agg == "LAST" else "Σ approved entries of the year"
            out.append(Result(code, None, None, fy, value, spec.unit, how, ids[code], [],
                              None if value is not None else "Not reported for this financial year."))
        for code, (value, src, note, formula) in C.evaluate(values, ids).items():
            if (code, fy) in have:
                continue
            out.append(Result(code, None, None, fy, value, C.DERIVED_BY_CODE[code].unit, formula, src, [], note))
    return out
