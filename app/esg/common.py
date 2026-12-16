"""Shared helpers for the ESG routers: lookups, serialisation, evidence storage."""

from __future__ import annotations

import hashlib
import os
from datetime import date

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.plant import Plant
from app.models.user import User

from .catalog import METRIC_BY_CODE, RESULTS
from .formatting import month
from .models import EsgActivityRecord, EsgCalculationRun, EsgSiteProfile
from .models_quality import REASON_CODES

# What a person may choose, plus the reasons only a rule records
APPROVAL_REASONS = {**REASON_CODES, "SAFEOPS360_APPROVED": "Unchanged from the SafeOps360 approved state"}
# Pseudo-users that file or approve entries
BOT_NAMES = {"safeops360": "SafeOps360 (feed)", "rule:safeops360": "Rule: unchanged from SafeOps360 approved state"}


def parse_month(s: str) -> date:
    try:
        y, m = s[:7].split("-")
        return date(int(y), int(m), 1)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Invalid month '{s}' — use YYYY-MM") from e


async def site_map(db: AsyncSession, partition: str) -> dict[str, dict]:
    rows = (await db.execute(
        select(Plant.id, Plant.code, Plant.name, EsgSiteProfile.siteType, EsgSiteProfile.town, EsgSiteProfile.state,
               EsgSiteProfile.hasZld, EsgSiteProfile.hasRooftopSolar, EsgSiteProfile.hasGreenPpa, EsgSiteProfile.headcount)
        .join(EsgSiteProfile, EsgSiteProfile.plantId == Plant.id).where(EsgSiteProfile.partition == partition)
        .order_by(Plant.code)
    )).all()
    return {r[0]: {"id": r[0], "code": r[1], "name": r[2], "siteType": r[3], "town": r[4], "state": r[5], "hasZld": r[6],
                   "hasRooftopSolar": r[7], "hasGreenPpa": r[8], "headcount": r[9]} for r in rows}


async def user_names(db: AsyncSession, ids: set[str | None]) -> dict[str, str]:
    """Names for user ids. A connector files entries as ``connector:<id>``; it is named "<connector> (connector)"."""
    ids = {i for i in ids if i}
    if not ids:
        return {}
    out = {u: n for u, n in (await db.execute(select(User.id, User.name).where(User.id.in_(ids)))).all()}
    out.update({i: BOT_NAMES[i] for i in ids if i in BOT_NAMES})
    bots = {i.split(":", 1)[1]: i for i in ids if i.startswith("connector:")}
    if bots:
        from .models_connectors import EsgConnector

        for cid, name in (await db.execute(select(EsgConnector.id, EsgConnector.name).where(EsgConnector.id.in_(bots)))).all():
            out[bots[cid]] = f"{name} (connector)"
    return out


def metric_meta(code: str) -> dict:
    m = METRIC_BY_CODE.get(code)
    if not m:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"Unknown metric {code}")
    return m


def result_label(code: str) -> str:
    return RESULTS.get(code, (code,))[0]


def rec_out(r: EsgActivityRecord, names: dict[str, str] | None = None, sites: dict[str, dict] | None = None) -> dict:
    names = names or {}
    meta = METRIC_BY_CODE.get(r.metricCode, {})
    return {
        "id": r.id, "plantId": r.plantId, "siteCode": (sites or {}).get(r.plantId, {}).get("code"),
        "siteName": (sites or {}).get(r.plantId, {}).get("name"), "periodMonth": r.periodMonth.isoformat(),
        "metricCode": r.metricCode, "metricName": meta.get("name", r.metricCode), "value": r.value, "unit": r.unit,
        "normalisedValue": r.normalisedValue, "normalisedUnit": r.normalisedUnit, "conversionNote": r.conversionNote,
        "sourceType": r.sourceType, "sourceRef": r.sourceRef, "makerId": r.makerId, "makerName": names.get(r.makerId),
        "checkerId": r.checkerId, "checkerName": names.get(r.checkerId), "status": r.status, "aiAssisted": r.aiAssisted,
        "aiFields": r.aiFieldsJson, "evidenceIds": r.evidenceIds or [], "comment": r.comment, "reviewComment": r.reviewComment,
        "version": r.version, "supersedesId": r.supersedesId, "isCurrent": r.isCurrent, "restatementId": r.restatementId,
        "origin": r.origin, "approvalReasonCode": r.approvalReasonCode, "sourceDetail": r.sourceDetailJson,
        "approvalReason": APPROVAL_REASONS.get(r.approvalReasonCode or ""), "approvalJustification": r.approvalJustification,
        "createdAt": r.createdAt.isoformat() if r.createdAt else None,
        "submittedAt": r.submittedAt.isoformat() if r.submittedAt else None,
        "reviewedAt": r.reviewedAt.isoformat() if r.reviewedAt else None,
    }


async def latest_run(db: AsyncSession, partition: str, kinds=("FINAL", "RESTATEMENT")) -> EsgCalculationRun | None:
    """Newest run that covered EVERY financial year of the partition (a run for
    one FY — e.g. an ad-hoc single-year calc — must not hide the other years).
    Falls back to the newest run of any coverage."""
    from .models import EsgReportingPeriod

    all_fys = {f for (f,) in (await db.execute(select(EsgReportingPeriod.fy).where(EsgReportingPeriod.partition == partition).distinct())).all()}
    runs = (await db.execute(select(EsgCalculationRun).where(
        EsgCalculationRun.partition == partition, EsgCalculationRun.kind.in_(kinds)
    ).order_by(EsgCalculationRun.createdAt.desc()).limit(50))).scalars().all()
    for r in runs:
        if all_fys <= set((r.totalsJson or {}).get("fys") or []):
            return r
    return runs[0] if runs else None


def evidence_dir() -> str:
    d = os.environ.get("ESG_EVIDENCE_DIR") or os.path.join(os.environ.get("ESG_DATA_DIR", "."), "evidence")
    os.makedirs(d, exist_ok=True)
    return d


def store_bytes(partition: str, content: bytes, ext: str) -> tuple[str, str]:
    sha = hashlib.sha256(content).hexdigest()
    key = f"{partition}/{sha[:2]}/{sha}{ext}"
    path = os.path.join(evidence_dir(), key)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if not os.path.exists(path):
        with open(path, "wb") as fh:
            fh.write(content)
    return sha, key


def read_bytes(key: str) -> bytes:
    path = os.path.join(evidence_dir(), key)
    if not os.path.exists(path):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Evidence file is missing from storage")
    with open(path, "rb") as fh:
        return fh.read()


def month_label(d: date | None) -> str | None:
    return month(d) if d else None


__all__ = ["FACTOR_PUBLISHED"]
