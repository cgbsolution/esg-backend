"""Copies the monthly safety return into the activity ledger, so hours and
injuries are entered once.

A site-month with no return produces NO ledger row, so the calculation engine
reports LTIFR as "cannot be computed" for it instead of 0.
"""

from __future__ import annotations

from datetime import date, datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.safety import SafetyReturn

from .models import REC_APPROVED, EsgActivityRecord, EsgReportingPeriod, EsgSiteProfile

SAFETY_METRICS = ("MANHOURS_H", "LTI_COUNT", "RECORDABLE_COUNT", "FATALITY_COUNT")


async def sync_safety(db: AsyncSession, partition: str, system_user_id: str, months: list[date] | None = None) -> int:
    sites = [p for (p,) in (await db.execute(select(EsgSiteProfile.plantId).where(EsgSiteProfile.partition == partition))).all()]
    periods = {p.periodMonth: p for p in (await db.execute(select(EsgReportingPeriod).where(EsgReportingPeriod.partition == partition))).scalars()}
    rows = (await db.execute(select(SafetyReturn).where(SafetyReturn.plantId.in_(sites)))).scalars().all()
    existing = {
        (r.plantId, r.periodMonth, r.metricCode): r
        for r in (await db.execute(select(EsgActivityRecord).where(
            EsgActivityRecord.partition == partition, EsgActivityRecord.metricCode.in_(SAFETY_METRICS),
            EsgActivityRecord.isCurrent.is_(True),
        ))).scalars()
    }
    now = datetime.now(timezone.utc)
    n = 0
    for mh in rows:
        month = date(mh.year, mh.month, 1)
        if months and month not in months:
            continue
        period = periods.get(month)
        if period is None:
            continue
        values = {
            "MANHOURS_H": float((mh.employeeHours or 0) + (mh.contractorHours or 0)),
            "LTI_COUNT": float(mh.ltiCount or 0),
            "RECORDABLE_COUNT": float((mh.ltiCount or 0) + (mh.mtcCount or 0) + (mh.rwcCount or 0) + (mh.fatalityCount or 0)),
            "FATALITY_COUNT": float(mh.fatalityCount or 0),
        }
        for metric, v in values.items():
            cur = existing.get((mh.plantId, month, metric))
            if cur is not None and cur.normalisedValue == v:
                continue
            unit = "h" if metric == "MANHOURS_H" else "count"
            rec = EsgActivityRecord(
                partition=partition, plantId=mh.plantId, periodId=period.id, periodMonth=month, metricCode=metric,
                value=v, unit=unit, normalisedValue=v, normalisedUnit=unit, sourceType="MODULE",
                sourceRef=f"SafetyReturn:{mh.id}", makerId=system_user_id, checkerId=system_user_id, status=REC_APPROVED,
                version=(cur.version + 1) if cur else 1, supersedesId=cur.id if cur else None, isCurrent=True,
                createdAt=now, submittedAt=now, reviewedAt=now,
                comment="From the approved monthly safety return.",
            )
            if cur is not None:
                cur.isCurrent = False
            db.add(rec)
            n += 1
    await db.flush()
    return n
