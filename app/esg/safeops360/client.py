"""Signed calls to a SafeOps360 instance.

Every request carries the company's SafeOps360 tenant, a key id, the time and an
HMAC-SHA256 signature over the method, the path with its query, the time, the
tenant and the SHA-256 of the body. SafeOps360 refuses a request signed for
another tenant, signed with another key, or more than five minutes old.

The secret is read from the environment (``ESG_SO360_<REF>_SECRET``, where REF is
the link's ``credentialsRef``), never from the database and never logged. With
no real instance configured (``mock://`` URL) the portal talks to the demo
instance in ``mock.py`` over the same signed HTTP, in process; if no secret is
set for it, both sides share one generated when the process starts.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import time

import httpx

MOCK_SCHEME = "mock://"
MAX_SKEW_S = 300
H_KEY, H_TENANT, H_TS, H_SIG = "X-SO360-Key", "X-SO360-Tenant", "X-SO360-Timestamp", "X-SO360-Signature"
_EPHEMERAL = secrets.token_bytes(32)


class Unavailable(Exception):
    """SafeOps360 did not answer, or answered that it is down."""


class Refused(Exception):
    """SafeOps360 answered but refused the request (key, signature, tenant)."""


def env_name(ref: str) -> str:
    return f"ESG_SO360_{re.sub(r'[^A-Z0-9]+', '_', ref.upper())}_SECRET"


def secret_for(ref: str, *, mock: bool) -> bytes | None:
    v = os.environ.get(env_name(ref))
    if v:
        return v.encode()
    return _EPHEMERAL if mock else None


def canonical(method: str, path_query: str, ts: str, tenant: str, body: bytes) -> bytes:
    return "\n".join([method.upper(), path_query, ts, tenant, hashlib.sha256(body).hexdigest()]).encode()


def sign(secret: bytes, method: str, path_query: str, ts: str, tenant: str, body: bytes = b"") -> str:
    return hmac.new(secret, canonical(method, path_query, ts, tenant, body), hashlib.sha256).hexdigest()


def verify(secret: bytes, method: str, path_query: str, headers, body: bytes, *, now: float | None = None) -> str | None:
    """Why a request is refused, or None when it is good. Constant-time comparison."""
    ts, tenant, sig = headers.get(H_TS), headers.get(H_TENANT), headers.get(H_SIG)
    if not (ts and tenant and sig):
        return "unsigned request"
    try:
        age = abs((now or time.time()) - float(ts))
    except ValueError:
        return "bad timestamp"
    if age > MAX_SKEW_S:
        return "request too old"
    good = sign(secret, method, path_query, ts, tenant, body)
    return None if hmac.compare_digest(good, sig) else "bad signature"


def _transport(base_url: str):
    if base_url.startswith(MOCK_SCHEME):
        from .mock import app

        return httpx.ASGITransport(app=app), "http://safeops360.mock"
    return None, base_url.rstrip("/")


async def get_json(*, base_url: str, tenant: str, key_id: str, credentials_ref: str, path: str, params: dict | None = None,
                   timeout: float = 20.0) -> dict:
    """GET a SafeOps360 path, signed. Raises ``Unavailable`` or ``Refused``."""
    secret = secret_for(credentials_ref, mock=base_url.startswith(MOCK_SCHEME))
    if secret is None:
        raise Refused(f"No secret is configured for SafeOps360 ({env_name(credentials_ref)}).")
    transport, base = _transport(base_url)
    req = httpx.Request("GET", base + path, params=params or {})
    path_query = req.url.raw_path.decode()
    ts = str(int(time.time()))
    headers = {H_KEY: key_id, H_TENANT: tenant, H_TS: ts, H_SIG: sign(secret, "GET", path_query, ts, tenant)}
    try:
        async with httpx.AsyncClient(transport=transport, timeout=timeout) as c:
            r = await c.get(base + path, params=params or {}, headers=headers)
    except (httpx.TransportError, httpx.TimeoutException) as e:
        raise Unavailable(f"SafeOps360 could not be reached ({type(e).__name__}).") from e
    if r.status_code in (401, 403):
        raise Refused(f"SafeOps360 refused the request ({r.status_code}): {_detail(r)}")
    if r.status_code >= 500 or r.status_code == 429:
        raise Unavailable(f"SafeOps360 is unavailable ({r.status_code}): {_detail(r)}")
    if r.status_code != 200:
        raise Refused(f"SafeOps360 answered {r.status_code}: {_detail(r)}")
    return r.json()


def _detail(r: httpx.Response) -> str:
    try:
        return str(r.json().get("detail", ""))[:200]
    except ValueError:
        return r.text[:200]
