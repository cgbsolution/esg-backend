"""Write the synthetic bill golden set: tests/fixtures/bills/<name>.pdf and <name>.json (ground truth).

    python -m scripts.make_bill_fixtures

Deterministic: running it again rewrites the same bytes.
"""

from __future__ import annotations

import json
import os

from seed.gap.bills import BILLS, render, truth

OUT = os.path.join(os.path.dirname(__file__), "..", "tests", "fixtures", "bills")


def main() -> None:
    os.makedirs(OUT, exist_ok=True)
    for b in BILLS:
        with open(os.path.join(OUT, b.file), "wb") as fh:
            fh.write(render(b))
        with open(os.path.join(OUT, b.file.replace(".pdf", ".json")), "w", encoding="utf-8") as fh:
            json.dump(truth(b), fh, indent=2, sort_keys=True)
            fh.write("\n")
    print(f"{len(BILLS)} bills written to {os.path.normpath(OUT)}")


if __name__ == "__main__":
    main()
