"""Sample files for the walkthrough video, made from the portal's own templates (no real data).

    python -m scripts.demo_assets <out-dir>

Writes into <out-dir> (the web app's demo/assets):
  higg-fem-sample.csv     the Higg FEM sample export, in the default import template's layout (app.esg.apparel.higg)
  erp-fuel-grn-sample.csv the ERP fuel goods-receipt template's sample rows for Kaveri plants, plus one row in
                          gallons, which the template rejects as BAD_UNIT
The walkthrough's bill is not made here: it is the seed's own November bill for Unit 01, which web/demo copies
from <ESG_DATA_DIR>/demo-uploads. Nothing here touches a database.
"""

from __future__ import annotations

import argparse
import csv
import io
from datetime import date
from pathlib import Path

from app.esg.apparel.higg import sample_csv
from app.esg.connectors.library import sample_rows
from seed import tenants
from seed.gap.connectors import erp_plants

SAMPLE_MONTH = date(2026, 5, 1)


def higg(out: Path) -> Path:
    p = out / "higg-fem-sample.csv"
    p.write_bytes(sample_csv())
    return p


def erp(out: Path) -> Path:
    t = tenants.load("ktw")
    plants = [code for code, site in erp_plants(t).items() if not site.endswith(("-CO", "-WH1", "-WH2"))][:3]
    rows = sample_rows("erp_fuel_grn", plants, SAMPLE_MONTH)
    bad = {**rows[-1], "GRN No": "50001999", "Quantity": "400", "UoM": "GAL"}  # gallons: not a unit the template maps
    rows.append(bad)
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=list(rows[0]), lineterminator="\n")
    w.writeheader()
    w.writerows(rows)
    p = out / "erp-fuel-grn-sample.csv"
    p.write_text(buf.getvalue(), encoding="utf-8")
    return p


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("out", type=Path)
    a = ap.parse_args()
    a.out.mkdir(parents=True, exist_ok=True)
    for p in (higg(a.out), erp(a.out)):
        print(f"wrote {p.name} ({p.stat().st_size:,} bytes)")


if __name__ == "__main__":
    main()
