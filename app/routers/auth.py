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
from app.esg.demo import demo_mode_on
from app.esg.models import EsgTenantSetting
from app.esg.tenancy import tenant_user_ids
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
_DEMO = {
    "ESG_PLANT_CONTRIBUTOR": "Enters monthly readings and uploads bills",
    "ESG_PLANT_CHECKER": "Approves or returns what the site entered",
    "ESG_SUSTAINABILITY_LEAD": "Closes periods, calculates, builds the BRSR",
    "ESG_PROCUREMENT_OWNER": "Runs supplier questionnaires and Scope 3",
    "ESG_EXECUTIVE": "Reads the board paper and benchmarks",
    "ESG_ASSESSOR": "Tests locked figures from outside the company",
    "ESG_ADMIN": "Factor sets, AI settings, connectors",
}


_ORDER = {r: i for i, r in enumerate(("ESG_ADMIN", "ESG_SUSTAINABILITY_LEAD", "ESG_EXECUTIVE", "ESG_FUNCTION_OWNER", "ESG_PROCUREMENT_OWNER",
                                          "ESG_ASSESSOR", "ESG_PLANT_CONTRIBUTOR", "ESG_PLANT_CHECKER"))}


@router.get("/demo-accounts")
async def demo_accounts(all: bool = False, db: AsyncSession = Depends(get_db)):
    """Sign-ins of demonstration companies, for the sign-in page of a local copy or a demo deployment.
    One per role by default; ``all=1`` lists every person. Never a password."""
    if not (get_settings().show_demo_accounts or demo_mode_on()):
        return []
    roles = {r.code: r.name for r in (await db.execute(select(Role))).scalars()}
    out = []
    for s in (await db.execute(select(EsgTenantSetting).order_by(EsgTenantSetting.createdAt))).scalars():
        if not (s.isDemo or (s.settingsJson or {}).get("demo")):
            continue
        ids = await tenant_user_ids(db, s.partition)
        users = (await db.execute(select(User).where(User.id.in_(ids), User.isActive).order_by(User.email))).scalars().all()
        if all:
            out += [{"email": u.email, "name": u.name, "role": roles.get(u.role, u.role), "does": u.designation or "", "company": s.companyName}
                    for u in sorted(users, key=lambda u: (_ORDER.get(u.role, 99), u.email))]
            continue
        for role, does in _DEMO.items():
            of_role = [u for u in users if u.role == role]
            if of_role:
                u = next((u for u in of_role if ".s01@" in u.email and role != "ESG_EXECUTIVE"), of_role[0])
                out.append({"email": u.email, "name": u.name, "role": roles.get(role, role), "does": does, "company": s.companyName})
    return out
