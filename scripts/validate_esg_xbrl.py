"""Validate the BRSR XBRL export with Arelle (F7 / verification gate).

Logs in to the running ESG API, downloads the instance
(GET /api/esg/brsr/export.xbrl) and its schema (GET /api/esg/brsr/esg-brsr-demo.xsd)
into a temp folder, runs Arelle's XBRL 2.1 validation on the instance and
writes the full validator output to the evidence file.

Arelle lives in its OWN virtualenv (never the backend venv):
    python -m venv .runtime\\arelle-venv
    .runtime\\arelle-venv\\Scripts\\pip install arelle-release

Usage (backend venv python, from esg-portal/api):
    python -m scripts.validate_esg_xbrl [--fy "FY 2025-26"] [--api http://127.0.0.1:8021]
        [--email sustainability.lead@kaveri.demo] [--out ...\\evidence\\xbrl-validation.txt]
        [--arelle ...\\arelle-venv\\Scripts\\arelleCmdLine.exe]

Offline resolution: the generated schema imports the XBRL 2.1 instance schema
from www.xbrl.org. Arelle ships those standard schemas in its bundled
``config/xbrl`` web cache, so the run uses ``--internetConnectivity offline``
and still resolves them — no network is needed. Exit code is 0 only when
Arelle reports no errors (and no inconsistencies).
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import httpx

ROOT = str(Path(__file__).resolve().parents[1] / ".runtime")
DEFAULT_ARELLE = os.path.join(ROOT, "arelle-venv", "Scripts", "arelleCmdLine.exe")
DEFAULT_OUT = os.path.join(ROOT, "evidence", "xbrl-validation.txt")


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--fy", default="FY 2025-26")
    ap.add_argument("--api", default=os.environ.get("ESG_API", "http://127.0.0.1:8021"))
    ap.add_argument("--email", default="sustainability.lead@kaveri.demo")
    ap.add_argument("--password", default="demo123")
    ap.add_argument("--arelle", default=os.environ.get("ARELLE_CMD", DEFAULT_ARELLE))
    ap.add_argument("--out", default=DEFAULT_OUT)
    a = ap.parse_args()

    with httpx.Client(base_url=a.api, timeout=300) as c:
        r = c.post("/api/auth/login", json={"email": a.email, "password": a.password})
        r.raise_for_status()
        h = {"Authorization": f"Bearer {r.json()['access_token']}"}
        fyq = quote(a.fy)
        inst = c.get(f"/api/esg/brsr/export.xbrl?fy={fyq}", headers=h)
        inst.raise_for_status()
        xsd = c.get(f"/api/esg/brsr/esg-brsr-demo.xsd?fy={fyq}", headers=h)
        xsd.raise_for_status()
    version = inst.headers.get("X-Xbrl-Taxonomy-Version", "(header missing)")

    tmp = tempfile.mkdtemp(prefix="esg-xbrl-")
    inst_path = os.path.join(tmp, "instance.xml")
    with open(inst_path, "wb") as fh:
        fh.write(inst.content)
    with open(os.path.join(tmp, "esg-brsr-demo.xsd"), "wb") as fh:
        fh.write(xsd.content)

    cmd = [a.arelle, "--file", inst_path, "--validate", "--internetConnectivity", "offline", "--logLevel", "info"]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    log = (proc.stdout or "") + (proc.stderr or "")
    errors = [ln for ln in log.splitlines() if re.match(r"^\[(?!info|INFO)[^\]]+\]", ln) and "] " in ln
              and not ln.startswith("[info]")]
    hard = [ln for ln in errors if not re.match(r"^\[(warning|WARNING)", ln)]

    text = inst.text
    contexts = re.findall(r'<xbrli:context id="([^"]+)"', text)
    facts = len(re.findall(r"contextRef=", text))
    header = "\n".join([
        "BRSR XBRL validation — ESG Portal (synthetic demo data)",
        f"Run at (UTC):        {datetime.now(timezone.utc).isoformat(timespec='seconds')}",
        f"API:                 {a.api}",
        f"Reporting FY:        {a.fy}",
        f"Taxonomy version:    {version}",
        "Taxonomy note:       the official SEBI BRSR taxonomy is NOT bundled; the instance references the",
        "                     catalogue-generated schema esg-brsr-demo.xsd (see app/esg/xbrl.py).",
        f"Instance bytes:      {len(inst.content)}  contexts: {len(contexts)} ({', '.join(contexts)})  facts: {facts}",
        f"Validator:           Arelle ({a.arelle})",
        f"Command:             {' '.join(cmd)}",
        "Offline resolution:  --internetConnectivity offline; xbrl.org standard schemas resolved from Arelle's bundled cache.",
        f"Arelle exit code:    {proc.returncode}",
        f"Error/inconsistency lines: {len(hard)}   warning lines: {len(errors) - len(hard)}",
        f"RESULT:              {'PASS — no XBRL errors reported' if proc.returncode == 0 and not hard else 'FAIL'}",
        "",
        "──────── full Arelle output ────────",
    ])
    os.makedirs(os.path.dirname(a.out), exist_ok=True)
    with open(a.out, "w", encoding="utf-8") as fh:
        fh.write(header + "\n" + log + "\n")
    print(header)
    print(log)
    return 0 if proc.returncode == 0 and not hard else 1


if __name__ == "__main__":
    sys.exit(main())
