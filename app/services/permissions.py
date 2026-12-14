"""Role → permission lookup. Site scope is not decided here: it comes from
EsgUserSite rows and is enforced in app.esg.access."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import Permission, Role, RolePermission, UserRole


async def permission_codes(db: AsyncSession, user_id: str) -> set[str]:
    now = datetime.now(timezone.utc)
    rows = await db.execute(
        select(Permission.code)
        .join(RolePermission, RolePermission.permissionId == Permission.id)
        .join(Role, Role.id == RolePermission.roleId)
        .join(UserRole, UserRole.roleId == Role.id)
        .where(UserRole.userId == user_id, Role.isActive.is_(True), or_(UserRole.validTo.is_(None), UserRole.validTo > now))
        .distinct()
    )
    return {c for (c,) in rows.all()}


async def has_permission(db: AsyncSession, user_id: str, code: str) -> bool:
    return code in await permission_codes(db, user_id)
