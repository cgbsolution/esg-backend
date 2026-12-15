"""Gate: the ESG demo runs with the network disabled on ai_provider=mock.

Every outbound socket to a non-loopback address raises. The app is driven
in-process (ASGI transport); the only network it may touch is the local demo
Postgres on 127.0.0.1. Exercises AI bill extraction, the copilot (when
present), a full calculation run, DQ and the BRSR exports.

    python -m pytest tests/esg/test_offline_mock.py -q
"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import socket
import uuid

import httpx
import pytest

_real_connect = socket.socket.connect
_real_getaddrinfo = socket.getaddrinfo
BLOCKED: list[str] = []


def _is_loopback(host: str) -> bool:
    if host in ("localhost",):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _guard_connect(self, addr):
    host = addr[0] if isinstance(addr, tuple) else str(addr)
    if not _is_loopback(host):
        BLOCKED.append(host)
        raise OSError(f"network disabled for this test: {host}")
    return _real_connect(self, addr)


def _guard_getaddrinfo(host, *a, **k):
    if host and not _is_loopback(str(host)):
        BLOCKED.append(str(host))
        raise socket.gaierror(f"network disabled for this test: {host}")
    return _real_getaddrinfo(host, *a, **k)


@pytest.fixture(scope="module", autouse=True)
def no_network():
    os.environ["ESG_AI_PROVIDER"] = "mock"
    socket.socket.connect = _guard_connect  # type: ignore[assignment]
    socket.getaddrinfo = _guard_getaddrinfo  # type: ignore[assignment]
    yield
    socket.socket.connect = _real_connect  # type: ignore[assignment]
    socket.getaddrinfo = _real_getaddrinfo  # type: ignore[assignment]


def test_demo_paths_work_offline():
    from app.main import app

    async def run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://esg.local", timeout=300) as c:
            async def login(email):
                r = await c.post("/api/auth/login", json={"email": email, "password": "demo123"})
                assert r.status_code == 200, r.text
                return {"Authorization": f"Bearer {r.json()['access_token']}"}

            lead = await login("sustainability.lead@ktw.demo")
            maker = await login("contributor.s16@ktw.demo")  # not Unit 01: its May grid task is the F1 demo item
            me = (await c.get("/api/esg/me", headers=lead)).json()
            assert me["aiProvider"] == "mock"
            # AI extraction on a stored bill (mock provider, fixture or PDF-text path)
            tasks = (await c.get("/api/esg/tasks", headers=maker)).json()["items"]
            open_grid = [t for t in tasks if t["metricCode"] == "ELEC_GRID_KWH" and t["status"] in ("OPEN", "RETURNED")]
            if open_grid:
                pdf = open(os.path.join(os.environ["ESG_DATA_DIR"], "demo-uploads", "electricity-bill-KTW-S01-2026-05.pdf"), "rb").read()
                up = await c.post(f"/api/esg/tasks/{open_grid[0]['id']}/evidence", headers=maker,
                                  files={"file": ("offline-test-bill.pdf", pdf + b"%offline-test-" + uuid.uuid4().hex.encode(), "application/pdf")})
                assert up.status_code == 200, up.text
                ex = await c.post(f"/api/esg/tasks/{open_grid[0]['id']}/extract", headers=maker, json={"evidenceId": up.json()["id"]})
                assert ex.status_code == 200, ex.text
                assert ex.json()["provider"] == "mock" and ex.json()["fields"]
            # copilot (if the router is installed)
            d = await c.post("/api/esg/copilot/draft", headers=lead, json={"slotKey": "NARR.P6", "fy": "FY 2025-26"})
            assert d.status_code in (200, 404, 405), d.text
            # calculation + DQ + exports
            r = await c.post("/api/esg/calc/run", headers=lead, json={"fys": ["FY 2025-26"]})
            assert r.status_code == 200, r.text
            v = await c.post(f"/api/esg/calc/runs/{r.json()['runId']}/verify", headers=lead)
            assert v.json()["reproducible"] is True
            assert (await c.post("/api/esg/dq/run", headers=lead, json={"months": ["2026-04"]})).status_code == 200
            assert (await c.get("/api/esg/brsr/export.xbrl?fy=FY%202025-26", headers=lead)).status_code == 200
            pdf = await c.get("/api/esg/brsr/export.pdf?fy=FY%202025-26", headers=lead)
            assert pdf.status_code == 200 and pdf.content[:4] == b"%PDF"

    asyncio.run(run())
    assert BLOCKED == [], f"outbound network attempted: {sorted(set(BLOCKED))}"
