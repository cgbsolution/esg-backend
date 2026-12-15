"""How a supplier contact signs in: a link sent by email that works once, then a
session, and when the company asks for it a six-digit code sent to the contact's
mobile. Only hashes of links, sessions and codes are stored.

Limits (per 15 minutes): three links per email address, ten link requests and
twenty link uses per network address. A request for an unknown address looks the
same as one for a known address, so the form cannot be used to find out who is a
contact.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings

from ..models_supplier import EsgSupplierAuthEvent, EsgSupplierContact, EsgSupplierLoginToken, EsgSupplierSession

UTC = timezone.utc
WINDOW = timedelta(minutes=15)
LINK_TTL = {"SIGN_IN": timedelta(minutes=30), "INVITE": timedelta(days=7), "RETURNED": timedelta(days=7), "REMINDER": timedelta(days=7)}
SESSION_TTL = timedelta(days=14)
OTP_TTL = timedelta(minutes=10)
OTP_TRIES = 5
LIMITS = {("REQUEST", "email"): 3, ("REQUEST", "ip"): 10, ("CONSUME", "ip"): 20}
HEADER = "x-supplier-session"


def public_url() -> str:
    return os.environ.get("ESG_PUBLIC_URL", "http://localhost:3021").rstrip("/")


def _h(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def _aware(d: datetime | None) -> datetime | None:
    return d if d is None or d.tzinfo else d.replace(tzinfo=UTC)


def _key(kind: str, value: str) -> str:
    return _h(f"{kind}:{value.strip().lower()}")


async def _count(db: AsyncSession, kind: str, key: str, now: datetime) -> int:
    E = EsgSupplierAuthEvent
    return (await db.execute(select(func.count()).select_from(E).where(E.kind == kind, E.keyHash == key, E.createdAt > now - WINDOW))).scalar_one()


async def limited(db: AsyncSession, kind: str, scope: str, value: str | None, now: datetime) -> bool:
    """Record one attempt and say whether it is over the limit."""
    if not value:
        return False
    k = _key(scope, value)
    over = await _count(db, kind, k, now) >= LIMITS[(kind, scope)]
    db.add(EsgSupplierAuthEvent(kind=kind, keyHash=k, ok=not over, createdAt=now))
    return over


async def new_link(db: AsyncSession, contact: EsgSupplierContact, purpose: str, now: datetime, questionnaire_id: str | None = None) -> str:
    """A sign-in link for one contact. The full link exists only in the message that carries it."""
    token = "sl_" + secrets.token_urlsafe(32)
    db.add(EsgSupplierLoginToken(partition=contact.partition, contactId=contact.id, tokenHash=_h(token), purpose=purpose,
                                 questionnaireId=questionnaire_id, expiresAt=now + LINK_TTL[purpose]))
    return f"{public_url()}/esg-supplier/signin?t={token}"


@dataclass
class Signed:
    session: str
    row: EsgSupplierSession
    contact: EsgSupplierContact
    next_questionnaire: str | None


async def consume(db: AsyncSession, token: str, now: datetime, ip: str | None, agent: str | None, otp_on: bool) -> Signed:
    """Trade a link for a session. A used, expired or unknown link gets the same answer."""
    gone = HTTPException(status.HTTP_410_GONE, {"code": "LINK_USED_OR_EXPIRED",
                                                "message": "This sign-in link has already been used or has expired. Ask for a new one."})
    if await limited(db, "CONSUME", "ip", ip, now):
        await db.commit()
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many attempts. Wait a few minutes and try again.")
    if not token or len(token) > 200:
        await db.commit()
        raise gone
    t = (await db.execute(select(EsgSupplierLoginToken).where(EsgSupplierLoginToken.tokenHash == _h(token)).with_for_update())).scalar_one_or_none()
    if t is None or t.usedAt is not None or _aware(t.expiresAt) <= now:
        await db.commit()
        raise gone
    c = (await db.execute(select(EsgSupplierContact).where(EsgSupplierContact.id == t.contactId))).scalar_one_or_none()
    if c is None or not c.isActive or c.partition != t.partition:
        await db.commit()
        raise gone
    t.usedAt, t.usedIp = now, ip
    secret = "ss_" + secrets.token_urlsafe(32)
    s = EsgSupplierSession(partition=c.partition, contactId=c.id, tokenHash=_h(secret), expiresAt=now + SESSION_TTL, lastSeenAt=now,
                           ip=ip, userAgent=(agent or "")[:300] or None, otpRequired=bool(otp_on and c.mobile), createdAt=now)
    db.add(s)
    c.lastSignInAt = now
    return Signed(secret, s, c, t.questionnaireId)


async def session_of(db: AsyncSession, secret: str | None, now: datetime, *, allow_pending_otp: bool = False) -> tuple[EsgSupplierSession, EsgSupplierContact]:
    """The signed-in contact, or 401. A session waiting for its code only reaches the code endpoints."""
    if not secret or len(secret) > 200:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Sign in with the link we emailed you.")
    s = (await db.execute(select(EsgSupplierSession).where(EsgSupplierSession.tokenHash == _h(secret)))).scalar_one_or_none()
    if s is None or s.revokedAt is not None or _aware(s.expiresAt) <= now:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Your session has ended. Ask for a new sign-in link.")
    c = (await db.execute(select(EsgSupplierContact).where(EsgSupplierContact.id == s.contactId))).scalar_one_or_none()
    if c is None or not c.isActive:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "This contact can no longer sign in.")
    if s.otpRequired and s.otpVerifiedAt is None and not allow_pending_otp:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, {"code": "OTP_REQUIRED", "message": "Enter the code we sent to your mobile."})
    s.lastSeenAt = now
    return s, c


def _otp_hash(s: EsgSupplierSession, code: str) -> str:
    return hmac.new(get_settings().jwt_secret.encode(), f"{s.id}:{code}".encode(), hashlib.sha256).hexdigest()


def new_otp(s: EsgSupplierSession, now: datetime) -> str:
    code = f"{secrets.randbelow(10 ** 6):06d}"
    s.otpHash, s.otpExpiresAt, s.otpAttempts = _otp_hash(s, code), now + OTP_TTL, 0
    return code


def check_otp(s: EsgSupplierSession, code: str, now: datetime) -> None:
    if s.otpVerifiedAt is not None:
        return
    if s.otpHash is None or _aware(s.otpExpiresAt) <= now:
        raise HTTPException(status.HTTP_410_GONE, {"code": "OTP_EXPIRED", "message": "This code has expired. Ask for a new one."})
    if s.otpAttempts >= OTP_TRIES:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, {"code": "OTP_LOCKED", "message": "Too many wrong codes. Ask for a new one."})
    s.otpAttempts += 1
    if not hmac.compare_digest(s.otpHash, _otp_hash(s, (code or "").strip())):
        left = OTP_TRIES - s.otpAttempts
        raise HTTPException(status.HTTP_400_BAD_REQUEST, {"code": "OTP_WRONG", "message": f"That code is not right. {left} tries left."})
    s.otpVerifiedAt, s.otpHash = now, None


def mask_mobile(m: str | None) -> str | None:
    return f"{'•' * max(len(m) - 4, 0)}{m[-4:]}" if m else None


# ── "stop reminders" links ──────────────────────────────────────────────────
def optout_sig(contact_id: str) -> str:
    mac = hmac.new(get_settings().jwt_secret.encode(), f"reminders-off:{contact_id}".encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac[:18]).decode().rstrip("=")


def optout_url(contact_id: str) -> str:
    return f"{public_url()}/esg-supplier/reminders?c={contact_id}&s={optout_sig(contact_id)}"


def optout_ok(contact_id: str, sig: str) -> bool:
    return bool(contact_id and sig) and hmac.compare_digest(optout_sig(contact_id), sig)
