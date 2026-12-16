"""Engine version 2: version 1 with Scope 3 calculated by line item.

Scope 1, Scope 2, energy, water, waste, safety and social results are version
1's, untouched. Every ``GHG_S3_*`` result is replaced by the line-item engine
(``scope3.engine``), which adds categories 2, 8, 10, 11, 13, 14 and 15, a data
quality score and the share of each method.

The extra inputs (approved import lines, approved library factors, the mapping
table, relevance, the GWP set, the end-of-life split) travel in
``Inputs.extras["s3"]`` as plain JSON. They are hashed line by line after the
version 1 inputs hash and stored in the run's manifest, so a version 2 run is
verified exactly like a version 1 run.
"""

from __future__ import annotations

import hashlib
import json

from .calc import Inputs, Result
from .scope3 import engine as S3


def _s3(inp: Inputs) -> dict:
    return inp.extras.get("s3") or {}


def extend(inp: Inputs, base: list[Result]) -> list[Result]:
    res, _ = S3.compute(inp.fys, inp.records, inp.sets, inp.overrides, _s3(inp))
    return [r for r in base if not r.code.startswith("GHG_S3_")] + res


def line_outputs(inp: Inputs) -> list[S3.LineOut]:
    """The line-level breakdown of a version 2 run (kept per run for hotspots and lineage)."""
    return S3.compute(inp.fys, inp.records, inp.sets, inp.overrides, _s3(inp))[1]


def _lines(value, prefix: str):
    """Canonical JSON lines for any extras value: dict keys sorted, list items sorted by their own text."""
    if isinstance(value, dict):
        for k in sorted(value):
            yield from _lines(value[k], f"{prefix}.{k}")
    elif isinstance(value, list):
        for item in sorted(json.dumps(v, sort_keys=True, separators=(",", ":")) for v in value):
            yield f"{prefix}[]={item}"
    else:
        yield f"{prefix}={json.dumps(value, sort_keys=True, separators=(',', ':'))}"


def extras_hash(h: str, inp: Inputs) -> str:
    x = hashlib.sha256(f"engine{inp.engine}|{h}\n".encode())
    for line in _lines(inp.extras, "x"):
        x.update(line.encode() + b"\n")
    return x.hexdigest()
