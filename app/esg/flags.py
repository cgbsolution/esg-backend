"""Per-tenant feature flags. A flag without a row is off."""

from __future__ import annotations

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .models_platform import EsgFeatureFlag

FLAGS = {
    "ff_anomaly": "Anomaly checks in the review queue",
    "ff_ocr": "Reading bills and invoices",
    "ff_connectors": "ERP, HR and meter connectors",
    "ff_scope3_v2": "Scope 3 by line item, all 15 categories",
    "ff_apparel": "Higg and ZDHC (apparel)",
    "ff_board_v2": "Board paper",
    "ff_social": "Social and governance forms, SafeOps360 feed",
    "ff_supplier_portal": "Supplier portal and campaigns",
    "ff_analytics": "Abatement cost curve, scenarios, cited benchmarks",
    "ff_copilot_v2": "Copilot that answers from lineage",
}


async def load_flags(db: AsyncSession, partition: str) -> dict[str, bool]:
    rows = {f.code: f.enabled for f in (await db.execute(select(EsgFeatureFlag).where(EsgFeatureFlag.partition == partition))).scalars()}
    return {c: rows.get(c, False) for c in FLAGS}


async def set_flag(db: AsyncSession, partition: str, code: str, enabled: bool, user_id: str | None) -> bool | None:
    """Returns the value before the change, or None when there was no row."""
    row = (await db.execute(select(EsgFeatureFlag).where(EsgFeatureFlag.partition == partition, EsgFeatureFlag.code == code))).scalar_one_or_none()
    if row is None:
        db.add(EsgFeatureFlag(partition=partition, code=code, enabled=enabled, updatedById=user_id))
        return None
    before, row.enabled, row.updatedById = row.enabled, enabled, user_id
    return before


def need_flag(ctx, code: str) -> None:
    if not ctx.flags.get(code):
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"{FLAGS[code]} is switched off for your company.")
