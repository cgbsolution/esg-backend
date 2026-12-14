"""The calculation engine must keep reproducing the runs it has already issued.

``seed_runs.json.gz`` holds the exact inputs of the two runs that existed
before the gap-closure work: the original FINAL run and the RESTATEMENT that
followed it. Their hashes were read from the database, not computed here. If a
test below fails, the engine changed a published figure; fix the engine and
never the fixture.
"""

from __future__ import annotations

import gzip
import json
import random
from datetime import date
from pathlib import Path

import pytest

from app.esg import calc
from app.esg.access import fy_bounds, months_between

FIXTURE = Path(__file__).parents[1] / "fixtures" / "determinism" / "seed_runs.json.gz"

# Written out so that replacing the fixture cannot quietly move the baseline.
EXPECTED = {
    "FINAL": ("8446c38029b1ef4ccc6f605d18086d671f3e8d41bc80be4eb153f8617500bcef",
              "7b1d6cbda6346ab7302777204e289f9a6fbe6d20ce3b3da9434fcc5a32d1cfad"),
    "RESTATEMENT": ("b0ba62febd66284e263ec2837464a9e4ec73feee068c5e4a2222c416e94992b9",
                    "24df185dca8c6b4e5530b48946b07e4d0dc183cc1953e0bbb6fdc8dbe561e870"),
}


def _d(s: str | None) -> date | None:
    return date.fromisoformat(s) if s else None


@pytest.fixture(scope="module")
def snaps() -> dict[str, dict]:
    data = json.loads(gzip.decompress(FIXTURE.read_bytes()))
    pool = {r[0]: calc.Rec(r[0], r[1], _d(r[2]), r[3], r[4]) for r in data["records"]}
    out = {}
    for s in data["runs"]:
        out[s["kind"]] = {
            **s, "recs": [pool[i] for i in s["records"]],
            "fsets": [calc.FSet(f["id"], f["code"], f["version"], _d(f["from"]), _d(f["to"]), {k: tuple(v) for k, v in f["factors"].items()})
                      for f in s["sets"]],
            "ovs": [calc.Override(*o) for o in s["overrides"]],
        }
    return out


def _run(s: dict, recs=None):
    recs = s["recs"] if recs is None else recs
    res = calc.compute(recs, s["fsets"], s["siteTypes"], s["fys"], s["ovs"], {fy: months_between(*fy_bounds(fy)) for fy in s["fys"]})
    return calc.inputs_hash(recs, s["fsets"], s["ovs"]), calc.outputs_hash(res), res


@pytest.mark.parametrize("kind", ["FINAL", "RESTATEMENT"])
def test_stored_run_reproduces_exactly(snaps, kind):
    s = snaps[kind]
    assert (s["inputsHash"], s["outputsHash"]) == EXPECTED[kind]
    assert len(s["recs"]) == s["recordCount"]
    ih, oh, res = _run(s)
    assert ih == EXPECTED[kind][0]
    assert oh == EXPECTED[kind][1]
    assert len(res) == s["resultCount"]


def test_row_order_does_not_matter(snaps):
    """The database returns rows in no promised order."""
    s = snaps["FINAL"]
    for seed in (1, 2, 3):
        recs = list(s["recs"])
        random.Random(seed).shuffle(recs)
        assert _run(s, recs)[:2] == EXPECTED["FINAL"]


def test_a_changed_input_changes_both_hashes(snaps):
    s = snaps["FINAL"]
    i = next(i for i, r in enumerate(s["recs"]) if r.metric == "ELEC_GRID_KWH")
    recs = list(s["recs"])
    recs[i] = calc.Rec(recs[i].id, recs[i].plant, recs[i].month, recs[i].metric, recs[i].value + 1)
    ih, oh, _ = _run(s, recs)
    assert ih != EXPECTED["FINAL"][0] and oh != EXPECTED["FINAL"][1]


def test_a_missing_factor_is_reported_and_never_zero(snaps):
    s = dict(snaps["FINAL"])
    s["fsets"] = [calc.FSet(f.id, f.code, f.version, f.effective_from, f.effective_to,
                            {k: v for k, v in f.factors.items() if k != "GRID_ELEC_IN"}) for f in s["fsets"]]
    _, _, res = _run(s)
    total = next(r for r in res if r.code == "GHG_S2_LB_TCO2E" and r.plant is None and r.month is None)
    assert total.value is None and total.note.startswith("Cannot be computed")
