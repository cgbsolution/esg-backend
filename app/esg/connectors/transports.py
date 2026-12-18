"""Where a connector's rows come from.

Credentials are never stored with the connector. ``credentialsRef`` names a
secret; its parts are read from the environment (or the secret store that
fills it) when a run starts, and never written to a log, a run or an error:

    ESG_CONN_<REF>_USERNAME, _PASSWORD          SFTP / basic auth
    ESG_CONN_<REF>_PRIVATE_KEY                  SFTP key (PEM text)
    ESG_CONN_<REF>_HOST_KEY                     SFTP server key, "ssh-ed25519 AAAA..." (required: unknown servers are refused)
    ESG_CONN_<REF>_TOKEN                        HTTPS / OData bearer token
    ESG_CONN_<REF>_HMAC                         webhook signing secret
"""

from __future__ import annotations

import base64
import fnmatch
import io
import json
import os
import re
import stat
from dataclasses import dataclass

from ..jobs import Permanent

SECRET_PARTS = ("USERNAME", "PASSWORD", "PRIVATE_KEY", "HOST_KEY", "TOKEN", "HMAC")
MAX_FILE = 25 * 1024 * 1024
MAX_PAGES = 50


class SourceError(Exception):
    """The source could not be reached; trying again later may work."""


@dataclass
class Fetched:
    name: str
    content: bytes
    kind: str  # "table" (CSV / Excel bytes) or "json" (rows already decoded)
    rows: list[dict] | None = None


def ref_name(ref: str | None) -> str:
    return re.sub(r"[^A-Z0-9]", "_", (ref or "").upper()).strip("_")


def secret(ref: str | None, part: str) -> str | None:
    if not ref:
        return None
    return os.environ.get(f"ESG_CONN_{ref_name(ref)}_{part}") or None


def secret_status(ref: str | None) -> dict[str, bool]:
    """Which parts of a secret are set, for the admin screen. Never the values."""
    return {p: bool(secret(ref, p)) for p in SECRET_PARTS}


# What each part of a connector's secret is called on screen (the server's own names stay off it).
PART_LABEL = {"USERNAME": "user name", "PASSWORD": "password", "PRIVATE_KEY": "private key", "HOST_KEY": "server host key",
              "TOKEN": "access token", "HMAC": "signing secret"}


def _where(ref: str | None) -> str:
    return f"credentials reference {ref_name(ref)}" if ref_name(ref) else "this connector (no credentials reference set)"


def _need(ref: str | None, *parts: str) -> None:
    missing = [PART_LABEL.get(p, p.lower()) for p in parts if not secret(ref, p)]
    if missing:
        what = missing[0] if len(missing) == 1 else ", ".join(missing[:-1]) + " and " + missing[-1]
        raise Permanent(f"The connector's {what} {'is' if len(missing) == 1 else 'are'} not set on the server for {_where(ref)}.")


def _safe(e: Exception) -> str:
    """An error message without anything that might be a secret in it."""
    return type(e).__name__


# ── SFTP ────────────────────────────────────────────────────────────────────
def sftp_fetch(config: dict, ref: str | None, seen: set[str]) -> list[Fetched]:
    """New files in the folder that match the pattern, oldest first. ``seen`` holds
    "name|size|mtime" of files read before, so a file is read once."""
    try:
        import paramiko
    except ImportError as e:  # pragma: no cover - a deployment without the package
        raise Permanent("SFTP needs the paramiko package on the server.") from e
    host, port = config.get("host"), int(config.get("port") or 22)
    if not host:
        raise Permanent("Set the SFTP host for this connector.")
    _need(ref, "USERNAME", "HOST_KEY")
    if not (secret(ref, "PASSWORD") or secret(ref, "PRIVATE_KEY")):
        _need(ref, "PASSWORD")
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.RejectPolicy())
    try:
        key_type, key_b64 = secret(ref, "HOST_KEY").split()[:2]
        client.get_host_keys().add(f"[{host}]:{port}" if port != 22 else host, key_type, paramiko.PKey.from_type_string(key_type, base64.b64decode(key_b64)))
    except Exception as e:  # noqa: BLE001
        raise Permanent(f"The server host key stored for {_where(ref)} is not a valid host key ({_safe(e)}).") from e
    pkey = None
    if secret(ref, "PRIVATE_KEY"):
        try:
            pkey = paramiko.PKey.from_private_key(io.StringIO(secret(ref, "PRIVATE_KEY")))
        except Exception as e:  # noqa: BLE001
            raise Permanent(f"The private key stored for {_where(ref)} could not be read ({_safe(e)}).") from e
    try:
        client.connect(host, port=port, username=secret(ref, "USERNAME"), password=secret(ref, "PASSWORD"), pkey=pkey,
                       timeout=30, banner_timeout=30, auth_timeout=30, look_for_keys=False, allow_agent=False)
    except paramiko.AuthenticationException as e:
        raise Permanent("The SFTP server refused the connector's credentials.") from e
    except paramiko.BadHostKeyException as e:
        raise Permanent("The SFTP server's host key does not match the one configured.") from e
    except (OSError, paramiko.SSHException) as e:
        raise SourceError(f"Could not reach the SFTP server ({_safe(e)}).") from e
    out: list[Fetched] = []
    try:
        sftp = client.open_sftp()
        folder = config.get("path") or "."
        pattern = config.get("pattern") or "*.csv"
        entries = [a for a in sftp.listdir_attr(folder) if stat.S_ISREG(a.st_mode or 0) and fnmatch.fnmatch(a.filename, pattern)]
        for a in sorted(entries, key=lambda a: (a.st_mtime or 0, a.filename)):
            tag = f"{a.filename}|{a.st_size}|{a.st_mtime}"
            if tag in seen:
                continue
            if (a.st_size or 0) > MAX_FILE:
                raise Permanent(f"{a.filename} is larger than {MAX_FILE // (1024 * 1024)} MB.")
            with sftp.open(f"{folder.rstrip('/')}/{a.filename}", "rb") as fh:
                out.append(Fetched(tag, fh.read(), "table"))
    except (OSError, paramiko.SSHException) as e:
        raise SourceError(f"Reading the SFTP folder failed ({_safe(e)}).") from e
    finally:
        client.close()
    return out


# ── HTTPS and OData ─────────────────────────────────────────────────────────
def _headers(ref: str | None) -> dict:
    h = {"Accept": "application/json, text/csv;q=0.9, */*;q=0.5", "User-Agent": "esg-portal-connector"}
    if secret(ref, "TOKEN"):
        h["Authorization"] = f"Bearer {secret(ref, 'TOKEN')}"
    return h


def _auth(ref: str | None):
    return (secret(ref, "USERNAME"), secret(ref, "PASSWORD") or "") if secret(ref, "USERNAME") and not secret(ref, "TOKEN") else None


def _check_url(url: str | None) -> str:
    if not url:
        raise Permanent("Set the URL for this connector.")
    if not url.startswith("https://") and not (os.environ.get("ESG_CONNECTORS_ALLOW_HTTP") and url.startswith("http://")):
        raise Permanent("Connectors fetch over HTTPS only.")
    return url


def _rows_at(data: object, path: str | None) -> list[dict]:
    for part in [p for p in (path or "").split(".") if p]:
        data = data.get(part) if isinstance(data, dict) else None
    if isinstance(data, dict):
        data = data.get("value") or data.get("rows") or data.get("data") or data.get("readings")
    if not isinstance(data, list) or not all(isinstance(r, dict) for r in data):
        raise Permanent("The response does not hold a list of rows where the connector expects them.")
    return data


def https_fetch(config: dict, ref: str | None) -> list[Fetched]:
    import httpx

    url = _check_url(config.get("url"))
    try:
        r = httpx.get(url, headers=_headers(ref), auth=_auth(ref), timeout=60, follow_redirects=False)
    except httpx.HTTPError as e:
        raise SourceError(f"Could not reach {httpx.URL(url).host} ({_safe(e)}).") from e
    if r.status_code in (401, 403):
        raise Permanent(f"{httpx.URL(url).host} refused the connector's credentials ({r.status_code}).")
    if r.status_code >= 500 or r.status_code == 429:
        raise SourceError(f"{httpx.URL(url).host} answered {r.status_code}.")
    if r.status_code >= 400:
        raise Permanent(f"{httpx.URL(url).host} answered {r.status_code}.")
    if len(r.content) > MAX_FILE:
        raise Permanent("The response is too large.")
    name = httpx.URL(url).path.rsplit("/", 1)[-1] or "response"
    if (config.get("format") or "").lower() == "json" or "json" in r.headers.get("content-type", ""):
        try:
            return [Fetched(name, r.content, "json", _rows_at(r.json(), config.get("rowsPath")))]
        except json.JSONDecodeError as e:
            raise Permanent("The response is not valid JSON.") from e
    return [Fetched(name, r.content, "table")]


def odata_fetch(config: dict, ref: str | None) -> list[Fetched]:
    import httpx

    root = _check_url(config.get("url")).rstrip("/")
    entity = config.get("entity")
    if not entity:
        raise Permanent("Set the OData entity set to read.")
    params = {k: v for k, v in (("$filter", config.get("filter")), ("$select", config.get("select"))) if v}
    url, rows, raw = f"{root}/{entity}", [], b""
    for _ in range(MAX_PAGES):
        try:
            r = httpx.get(url, params=params, headers=_headers(ref), auth=_auth(ref), timeout=60, follow_redirects=False)
        except httpx.HTTPError as e:
            raise SourceError(f"Could not reach the OData service ({_safe(e)}).") from e
        if r.status_code in (401, 403):
            raise Permanent(f"The OData service refused the connector's credentials ({r.status_code}).")
        if r.status_code >= 500 or r.status_code == 429:
            raise SourceError(f"The OData service answered {r.status_code}.")
        if r.status_code >= 400:
            raise Permanent(f"The OData service answered {r.status_code}.")
        body = r.json()
        rows += [{k: v for k, v in row.items() if not k.startswith("@")} for row in _rows_at(body, None)]
        raw += r.content
        nxt = body.get("@odata.nextLink") if isinstance(body, dict) else None
        if not nxt:
            break
        url, params = _check_url(nxt), {}
    return [Fetched(entity, raw, "json", rows)]
