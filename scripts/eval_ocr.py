"""Field-level accuracy of bill reading on the golden set (tests/fixtures/bills).

    python -m scripts.eval_ocr                      # offline reader (mock provider), no network
    python -m scripts.eval_ocr --provider anthropic # Claude: needs ANTHROPIC_API_KEY, sends the 18 synthetic bills, billed

Prints precision and recall per field and the two targets of the brief: units
consumed and billing period read right on at least 95% of the electricity bills.
Exits 1 when a target is missed. Calls are not written to the database.
"""

from __future__ import annotations

import argparse
import asyncio
import glob
import json
import os
import sys
from collections import defaultdict

from app.esg.ai import client
from app.esg.intake.doctypes import DOC_TYPES
from app.esg.intake.parse import same
from app.esg.intake.pdf import MAX_PAGES, render_pages, text_layers
from app.esg.intake.reader import read

FIXTURES = os.path.join(os.path.dirname(__file__), "..", "tests", "fixtures", "bills")
TARGET = 0.95


async def _no_record(**_kw) -> str:
    return "eval"


async def evaluate(provider: str) -> dict:
    client.record = _no_record  # an evaluation is not tenant data
    stats: dict[str, dict[str, int]] = defaultdict(lambda: {"truth": 0, "read": 0, "right": 0})
    docs, type_ok, rows = 0, 0, []
    units = {"n": 0, "ok": 0}
    period = {"n": 0, "ok": 0}
    for path in sorted(glob.glob(os.path.join(FIXTURES, "*.json"))):
        gt = json.load(open(path, encoding="utf-8"))
        content = open(path.replace(".json", ".pdf"), "rb").read()
        layers = text_layers(content, "application/pdf")
        images = [png for png, _, _ in render_pages(content, "application/pdf")] if provider == "anthropic" else []
        r = await read(partition="EVAL", provider=provider, layers=layers, images=images, pages=min(len(layers) or 1, MAX_PAGES))
        docs += 1
        type_ok += r.doc_type == gt["docType"]
        dt = DOC_TYPES[gt["docType"]]
        missed = []
        for f in dt.fields:
            want, got = gt["fields"].get(f.name), (r.fields.get(f.name) or {}).get("value") if r.doc_type == gt["docType"] else None
            s = stats[f"{gt['docType']}.{f.name}"]
            s["truth"] += want is not None
            s["read"] += got is not None
            ok = want is not None and got is not None and same(f.kind, got, want)
            s["right"] += ok
            if (want is not None or got is not None) and not ok:
                missed.append(f"{f.name}: read {got!r}, expected {want!r}")
        if gt["docType"] == "ELECTRICITY_BILL":
            units["n"] += 1
            units["ok"] += same("number", (r.fields.get("unitsKwh") or {}).get("value"), gt["fields"]["unitsKwh"])
            period["n"] += 1
            period["ok"] += all(same("date", (r.fields.get(k) or {}).get("value"), gt["fields"][k]) for k in ("periodStart", "periodEnd"))
        if gt.get("tod"):
            got_tod = [t["value"] for t in r.tod]
            s = stats["ELECTRICITY_BILL.tod"]
            s["truth"] += len(gt["tod"])
            s["read"] += len(got_tod)
            s["right"] += sum(1 for a, b in zip(got_tod, gt["tod"]) if same("number", a, b))
        rows.append((gt["file"], r.doc_type, missed))
    return {"docs": docs, "typeOk": type_ok, "stats": stats, "units": units, "period": period, "rows": rows}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--provider", choices=["mock", "anthropic"], default="mock")
    a = ap.parse_args()
    res = asyncio.run(evaluate(a.provider))
    print(f"Golden set: {res['docs']} documents, provider {a.provider}")
    print(f"Document type right: {res['typeOk']}/{res['docs']}\n")
    print(f"{'field':<44}{'truth':>6}{'read':>6}{'right':>7}{'precision':>11}{'recall':>8}")
    for name, s in sorted(res["stats"].items()):
        if not s["truth"] and not s["read"]:
            continue
        prec = s["right"] / s["read"] if s["read"] else 0.0
        rec = s["right"] / s["truth"] if s["truth"] else 0.0
        print(f"{name:<44}{s['truth']:>6}{s['read']:>6}{s['right']:>7}{prec:>10.1%}{rec:>8.1%}")
    print()
    for file, got, missed in res["rows"]:
        for m in missed:
            print(f"  {file} ({got}): {m}")
    ok = True
    for label, t in (("Units consumed (electricity bills)", res["units"]), ("Billing period (electricity bills)", res["period"])):
        rate = t["ok"] / t["n"] if t["n"] else 0.0
        ok &= rate >= TARGET
        print(f"{label}: {t['ok']}/{t['n']} = {rate:.1%}  {'PASS' if rate >= TARGET else 'FAIL'} (target {TARGET:.0%})")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
