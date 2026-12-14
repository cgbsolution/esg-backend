"""ESG roles and permission codes — idempotent installer."""

from __future__ import annotations

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import Permission, Role, RolePermission

from .access import PERMISSIONS, ROLES

LANDING = {
    "ESG_ADMIN": "/",
    "ESG_SUSTAINABILITY_LEAD": "/",
    "ESG_PLANT_CONTRIBUTOR": "/tasks",
    "ESG_PLANT_CHECKER": "/review",
    "ESG_FUNCTION_OWNER": "/",
    "ESG_PROCUREMENT_OWNER": "/value-chain",
    "ESG_EXECUTIVE": "/dashboard",
    "ESG_ASSESSOR": "/assessor",
}


async def ensure_rbac(db: AsyncSession) -> dict[str, Role]:
    perms: dict[str, Permission] = {}
    for code, desc in PERMISSIONS.items():
        p = (await db.execute(select(Permission).where(Permission.code == code))).scalar_one_or_none()
        if p is None:
            p = Permission(code=code, module="ESG", action=code.split(".", 1)[1], description=desc)
            db.add(p)
            await db.flush()
        perms[code] = p
    roles: dict[str, Role] = {}
    for i, (code, (name, codes)) in enumerate(ROLES.items()):
        r = (await db.execute(select(Role).where(Role.code == code))).scalar_one_or_none()
        if r is None:
            r = Role(code=code, name=name, description=name, isActive=True, sortOrder=900 + i)
            db.add(r)
            await db.flush()
        r.defaultLanding = LANDING.get(code, "/")
        await db.execute(delete(RolePermission).where(RolePermission.roleId == r.id))
        for c in codes:
            db.add(RolePermission(roleId=r.id, permissionId=perms[c].id))
        roles[code] = r
    await db.flush()
    return roles
