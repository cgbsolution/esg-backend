"""What is new in the standalone portal: sign-in, the benefit sign-off and
the absence of anything that is not ESG. Live API, default port 8021."""

from __future__ import annotations

import os
import uuid

import httpx
import pytest

from seed.esg_demo.generate import PASSWORD

BASE = os.environ.get("ESG_API", "http://127.0.0.1:8021")
LEAD, CFO = "sustainability.lead@kaveri.demo", "cfo@kaveri.demo"


@pytest.fixture(scope="module")
def c():
    with httpx.Client(base_url=BASE, timeout=120) as cl:
        yield cl


def auth(c, email):
    r = c.post("/api/auth/login", json={"email": email, "password": PASSWORD})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def test_wrong_password_and_unknown_account_look_the_same(c):
    a = c.post("/api/auth/login", json={"email": CFO, "password": "nope"})
    b = c.post("/api/auth/login", json={"email": f"{uuid.uuid4().hex}@kaveri.demo", "password": "nope"})
    assert a.status_code == b.status_code == 401 and a.json() == b.json()


def test_repeated_failures_are_blocked(c):
    email = f"{uuid.uuid4().hex}@kaveri.demo"
    codes = [c.post("/api/auth/login", json={"email": email, "password": "x"}).status_code for _ in range(9)]
    assert codes[:8] == [401] * 8 and codes[8] == 429


def test_me_needs_a_valid_token_and_returns_the_role_landing(c):
    assert c.get("/api/auth/me").status_code == 401
    assert c.get("/api/auth/me", headers={"Authorization": "Bearer not.a.token"}).status_code == 401
    me = c.get("/api/auth/me", headers=auth(c, CFO)).json()
    assert me["landing"] == "/dashboard" and not any("password" in k.lower() for k in me)


def test_only_esg_routes_exist(c):
    paths = set(c.get("/openapi.json").json()["paths"])
    assert paths and all(p.startswith(("/api/esg", "/api/auth")) or p == "/health" for p in paths)


def _pending(c, h):
    for m in c.get("/api/esg/missions", headers=h).json()["missions"]:
        for o in m["objectives"]:
            if not o["benefitCount"]:
                continue
            for b in c.get(f"/api/esg/missions/objectives/{o['id']}", headers=h).json()["benefits"]:
                if b["status"] == "PENDING_VALIDATION":
                    return b
    pytest.skip("no pending benefit left; reseed to restore them")


def test_benefit_sign_off_rules(c):
    """Only refusals are exercised, so the demo's pending benefit survives."""
    lead = auth(c, LEAD)
    b = _pending(c, lead)
    url = f"/api/esg/benefits/{b['benefitId']}/validate"
    assert c.post(url, json={"accept": True, "realizedValue": 1}).status_code == 401
    assert c.post(url, headers=auth(c, CFO), json={"accept": True, "realizedValue": 1}).status_code == 403
    assert c.post(url, headers=lead, json={"accept": True}).status_code == 422  # no measured value
    assert c.post(url, headers=lead, json={"accept": False}).status_code == 422  # no reason
    assert c.post(url, headers=lead, json={"accept": True, "realizedValue": -5}).status_code == 422
