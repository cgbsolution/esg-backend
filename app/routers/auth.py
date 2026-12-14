"""Sign-in for the ESG portal."""

from __future__ import annotations

import secrets
import time

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.deps import get_current_user, get_db
from app.core.security import create_access_token, hash_password, verify_password
from app.models.user import Role, User

router = APIRouter(prefix="/api/auth", tags=["auth"])

# Brute-force brake: after 8 wrong passwords for one address+account, wait.
_MAX_FAILS, _WINDOW_S = 8, 600
_fails: dict[str, list[float]] = {}
# Checked when the account does not exist, so both cases take the same time.
_DUMMY_HASH = hash_password(secrets.token_hex(16))


class LoginIn(BaseModel):
    email: str = Field(max_length=200)
    password: str = Field(max_length=200)


def _recent(key: str) -> list[float]:
    now = time.time()
    hits = [t for t in _fails.get(key, []) if now - t < _WINDOW_S]
    if hits:
        _fails[key] = hits
    else:
        _fails.pop(key, None)
    return hits


async def _profile(db: AsyncSession, user: User) -> dict:
    role = (await db.execute(select(Role).where(Role.code == user.role))).scalar_one_or_none()
    return {
        "id": user.id, "name": user.name, "email": user.email, "role": user.role, "roleName": role.name if role else user.role,
        "designation": user.designation, "landing": (role.defaultLanding if role else None) or "/",
    }


@router.post("/login")
async def login(body: LoginIn, request: Request, db: AsyncSession = Depends(get_db)):
    email = body.email.strip().lower()
    key = f"{request.client.host if request.client else '-'}|{email}"
    if len(_recent(key)) >= _MAX_FAILS:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many attempts. Wait ten minutes and try again.")
    user = (await db.execute(select(User).where(func.lower(User.email) == email))).scalar_one_or_none()
    ok = verify_password(body.password, user.passwordHash if user else _DUMMY_HASH)
    if user is None or not ok or not user.isActive:
        _fails.setdefault(key, []).append(time.time())
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "The email or password is not right.")
    _fails.pop(key, None)
    return {
        "access_token": create_access_token(user.id), "token_type": "bearer",
        "expires_in": get_settings().access_token_ttl_minutes * 60, "user": await _profile(db, user),
    }


@router.get("/me")
async def me(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    return await _profile(db, user)


# One representative account per role, for the sign-in page of a local demo.
_DEMO = (
    ("contributor.s01@kaveri.demo", "Enters monthly readings and uploads bills"),
    ("checker.s01@kaveri.demo", "Approves or returns what the site entered"),
    ("sustainability.lead@kaveri.demo", "Closes periods, calculates, builds the BRSR"),
    ("procurement.owner@kaveri.demo", "Runs supplier questionnaires and Scope 3"),
    ("cfo@kaveri.demo", "Reads the board dashboard and benchmarks"),
    ("assessor@northgate-assurance.demo", "Tests locked figures from outside the company"),
    ("esg.admin@kaveri.demo", "Factor sets, AI settings, imports"),
)


@router.get("/demo-accounts")
async def demo_accounts(db: AsyncSession = Depends(get_db)):
    if not get_settings().show_demo_accounts:
        return []
    users = {u.email: u for u in (await db.execute(select(User).where(User.email.in_([e for e, _ in _DEMO])))).scalars()}
    roles = {r.code: r.name for r in (await db.execute(select(Role))).scalars()}
    return [
        {"email": e, "name": users[e].name, "role": roles.get(users[e].role, users[e].role), "does": does}
        for e, does in _DEMO if e in users
    ]
