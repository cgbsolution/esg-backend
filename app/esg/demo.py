"""Demo mode: switch between the seeded people of a demonstration company without a password.

Used to record and present walkthroughs (web/demo). Safe by construction:

* Off unless the server was started with ``DEMO_MODE=true``.
* Off on a hosted server (``ESG_ENV`` other than ``local``, or ``NODE_ENV=production``) unless it is a
  dedicated demo deployment, ``DEPLOYMENT_KIND=demo``.
* Only for a company marked ``isDemo`` (never set by the product; a demo seed sets it), and only
  to people of that company in the fixed list below.

Every condition is checked on every request. When any fails the routes answer 404, as if they did
not exist. A switch issues exactly the session a sign-in would give that person (same token, same
permission checks), for two hours, and leaves a ``demo.role_switch`` row in the audit log.
"""

from __future__ import annotations

import os

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.deps import get_db
from app.core.security import InvalidTokenError, create_access_token, safe_decode
from app.models.user import Role, User

from .access import audit, resolve_partition
from .models import EsgTenantSetting
from .tenancy import tenant_user_ids

# Kept out of the published API schema: a demonstration tool, not part of the product API.
router = APIRouter(prefix="/api/demo", tags=["demo"], include_in_schema=False)

SESSION_MINUTES = 120

# persona -> the local part of that person's sign-in address in a demo company.
PERSONAS: dict[str, str] = {
    "lead": "sustainability.lead",
    "admin": "esg.admin",
    "contributor_s01": "contributor.s01",
    "contributor_s07": "contributor.s07",
    "checker_s01": "checker.s01",
    "checker_s07": "checker.s07",
    "hr_owner": "hr.owner",
    "procurement_owner": "procurement.owner",
    "cfo": "cfo",
    "plant_head_s01": "planthead.s01",
    "assessor": "assessor",
}

_bearer = HTTPBearer(auto_error=False)


def demo_mode_on() -> bool:
    """The server-side switch. Fails closed: anything unexpected means off."""
    if os.environ.get("DEMO_MODE", "").strip().lower() != "true":
        return False
    hosted = not get_settings().is_local or os.environ.get("NODE_ENV", "").strip().lower() == "production"
    if hosted and os.environ.get("DEPLOYMENT_KIND", "").strip().lower() != "demo":
        return False
    return True


def _absent() -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, "Not Found")


async def _caller(db: AsyncSession, creds: HTTPAuthorizationCredentials | None) -> User | None:
    """The person already signed in, if the token is good. A bad token counts as nobody."""
    if creds is None or creds.scheme.lower() != "bearer":
        return None
    try:
        uid = safe_decode(creds.credentials).get("sub") or ""
    except InvalidTokenError:
        return None
    user = await db.get(User, uid)
    return user if user is not None and user.isActive else None


async def _demo_company(db: AsyncSession, caller: User | None) -> EsgTenantSetting:
    """The demonstration company to act in: the caller's, which must be one, or else the only one."""
    q = select(EsgTenantSetting).where(EsgTenantSetting.isDemo.is_(True))
    if caller is not None:
        part = await resolve_partition(db, caller)
        if part is None:
            raise _absent()
        q = q.where(EsgTenantSetting.partition == part)
    rows = list((await db.execute(q)).scalars())
    if len(rows) != 1:
        raise _absent()
    return rows[0]


def _persona_of(user: User | None) -> str | None:
    if user is None:
        return None
    local = user.email.split("@", 1)[0].lower()
    return next((k for k, v in PERSONAS.items() if v == local), None)


async def _people(db: AsyncSession, partition: str) -> dict[str, User]:
    ids = await tenant_user_ids(db, partition)
    if not ids:
        return {}
    users = (await db.execute(select(User).where(User.id.in_(ids), User.isActive.is_(True)))).scalars().all()
    by_local = {u.email.split("@", 1)[0].lower(): u for u in users}
    return {k: by_local[v] for k, v in PERSONAS.items() if v in by_local}


async def _profile(db: AsyncSession, user: User) -> dict:
    role = (await db.execute(select(Role).where(Role.code == user.role))).scalar_one_or_none()
    return {"id": user.id, "name": user.name, "email": user.email, "role": user.role, "roleName": role.name if role else user.role,
            "designation": user.designation, "landing": (role.defaultLanding if role else None) or "/"}


@router.get("/personas")
async def personas(creds: HTTPAuthorizationCredentials | None = Depends(_bearer), db: AsyncSession = Depends(get_db)):
    if not demo_mode_on():
        raise _absent()
    caller = await _caller(db, creds)
    company = await _demo_company(db, caller)
    people = await _people(db, company.partition)
    out = []
    for key, u in people.items():
        p = await _profile(db, u)
        out.append({"persona": key, "name": u.name, "roleName": p["roleName"], "designation": u.designation, "landing": p["landing"]})
    return {"company": company.companyName, "current": _persona_of(caller), "sessionMinutes": SESSION_MINUTES, "personas": out}


class SwitchIn(BaseModel):
    persona: str = Field(min_length=1, max_length=40)


@router.post("/switch-role")
async def switch_role(body: SwitchIn, creds: HTTPAuthorizationCredentials | None = Depends(_bearer), db: AsyncSession = Depends(get_db)):
    if not demo_mode_on() or body.persona not in PERSONAS:
        raise _absent()
    caller = await _caller(db, creds)
    company = await _demo_company(db, caller)
    target = (await _people(db, company.partition)).get(body.persona)
    if target is None:
        raise _absent()
    before = _persona_of(caller)
    await audit(db, company.partition, caller, "demo.role_switch", "User", target.id, {"from": before, "to": body.persona},
                actor_label=None if caller else "demo-mode", before={"persona": before}, after={"persona": body.persona})
    await db.commit()
    return {"access_token": create_access_token(target.id, SESSION_MINUTES), "token_type": "bearer", "expires_in": SESSION_MINUTES * 60,
            "persona": body.persona, "user": await _profile(db, target)}


__all__ = ["router", "demo_mode_on", "PERSONAS", "SESSION_MINUTES"]
