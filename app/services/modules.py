"""Module switches, held in memory so the check costs nothing per request.
Every module is on unless a toggle row turns it off; a site-level row wins
over the company-level one."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.module_toggle import EsgModuleToggle

_OVERRIDES: dict[tuple[str, str | None], bool] = {}


async def refresh(db: AsyncSession) -> None:
    rows = (await db.execute(select(EsgModuleToggle))).scalars().all()
    _OVERRIDES.clear()
    _OVERRIDES.update({(r.code, r.plantId): r.enabled for r in rows})


def is_enabled_for_plant(code: str, plant_id: str | None) -> bool:
    if plant_id is not None and (code, plant_id) in _OVERRIDES:
        return _OVERRIDES[(code, plant_id)]
    return _OVERRIDES.get((code, None), True)
