"""Anomaly checks: thresholds per measure and site type, the findings on entries, and re-scoring.

Thresholds are edited by people who manage close (the Sustainability lead). Every
change is audited with the values before and after, and values waiting for review
are re-scored straight away so the queue reflects the new thresholds.
"""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import get_db

from .. import models as M
from ..access import EsgCtx, audit, fy_bounds, require_esg
from ..catalog import METRIC_BY_CODE
from ..common import month_label, parse_month, site_map, user_names
from ..flags import need_flag
from ..models_quality import ANY, AN_OPEN, REASON_CODES, EsgEntryAnomaly, EsgQualityRule
from ..quality import service as quality
from ..quality.anomaly import BLOCK, DEFAULTS, ENGINE_VERSION, RULES, WARN

router = APIRouter(prefix="/api/esg/quality", tags=["esg-quality"])
SITE_TYPES = ("MANUFACTURING", "WAREHOUSE", "OFFICE")


def _rule_out(r: EsgQualityRule, names: dict) -> dict:
    return {"id": r.id, "ruleCode": r.ruleCode, "metricCode": r.metricCode, "siteType": r.siteType, "enabled": r.enabled,
            "severity": r.severity, "threshold": r.threshold, "version": r.version,
            "metricName": METRIC_BY_CODE.get(r.metricCode, {}).get("name") if r.metricCode != ANY else None,
            "updatedBy": names.get(r.updatedById), "updatedAt": r.updatedAt.isoformat() if r.updatedAt else None}


@router.get("/rules")
async def rules(ctx: EsgCtx = Depends(require_esg("ESG.READ")), db: AsyncSession = Depends(get_db)):
    need_flag(ctx, "ff_anomaly")
    rows = await quality.load_rules(db, ctx.partition)
    names = await user_names(db, {r.updatedById for r in rows})
    th = quality.effective(rows, ANY, None)
    return {
        "engineVersion": ENGINE_VERSION, "rulesVersion": th.version(), "canEdit": "ESG.CLOSE" in ctx.perms,
        "rules": [{"code": c, "title": s.title, "help": s.help, "unit": s.unit, "defaultSeverity": s.severity,
                   "defaultThreshold": s.threshold, "enabled": th.get(c)[0], "severity": th.get(c)[1], "threshold": th.get(c)[2],
                   "hasThreshold": s.threshold is not None} for c, s in RULES.items()],
        "overrides": [_rule_out(r, names) for r in sorted(rows, key=lambda r: (r.ruleCode, r.metricCode, r.siteType))],
        "siteTypes": list(SITE_TYPES),
        "metrics": [{"code": m["code"], "name": m["name"]} for m in sorted(METRIC_BY_CODE.values(), key=lambda m: m["sortOrder"])],
    }


class RuleIn(BaseModel):
    ruleCode: str
    metricCode: str = ANY
    siteType: str = ANY
    enabled: bool = True
    severity: str = Field(pattern=f"^({BLOCK}|{WARN})$")
    threshold: float | None = Field(None, gt=0)


def _snapshot(r: EsgQualityRule | None) -> dict | None:
    return None if r is None else {"enabled": r.enabled, "severity": r.severity, "threshold": r.threshold, "version": r.version}


@router.put("/rules")
async def put_rule(body: RuleIn, ctx: EsgCtx = Depends(require_esg("ESG.CLOSE")), db: AsyncSession = Depends(get_db)):
    need_flag(ctx, "ff_anomaly")
    if body.ruleCode not in RULES:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"There is no check called {body.ruleCode}")
    if body.metricCode != ANY and body.metricCode not in METRIC_BY_CODE:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"There is no measure called {body.metricCode}")
    if body.siteType != ANY and body.siteType not in SITE_TYPES:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"Site type must be one of {', '.join(SITE_TYPES)}")
    if RULES[body.ruleCode].threshold is None and body.threshold is not None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"{RULES[body.ruleCode].title} has no threshold to set")
    row = (await db.execute(select(EsgQualityRule).where(
        EsgQualityRule.partition == ctx.partition, EsgQualityRule.ruleCode == body.ruleCode,
        EsgQualityRule.metricCode == body.metricCode, EsgQualityRule.siteType == body.siteType))).scalar_one_or_none()
    before = _snapshot(row)
    if row is None:
        row = EsgQualityRule(partition=ctx.partition, ruleCode=body.ruleCode, metricCode=body.metricCode, siteType=body.siteType, version=0)
        db.add(row)
    row.enabled, row.severity, row.threshold = body.enabled, body.severity, body.threshold
    row.version = (row.version or 0) + 1
    row.updatedById, row.updatedAt = ctx.user.id, datetime.now(timezone.utc)
    await db.flush()
    await audit(db, ctx.partition, ctx.user, "QUALITY_RULE_SET", "EsgQualityRule", row.id,
                {"ruleCode": body.ruleCode, "metricCode": body.metricCode, "siteType": body.siteType},
                before=before, after=_snapshot(row))
    rescored = await quality.rescore_waiting(db, ctx.partition)
    await db.commit()
    return {"ok": True, "id": row.id, "version": row.version, "rescored": rescored}


@router.delete("/rules/{rule_id}")
async def reset_rule(rule_id: str, ctx: EsgCtx = Depends(require_esg("ESG.CLOSE")), db: AsyncSession = Depends(get_db)):
    """Remove an override, so the wider setting (or the default) applies again."""
    need_flag(ctx, "ff_anomaly")
    row = await db.get(EsgQualityRule, rule_id)
    if row is None or row.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Setting not found")
    await audit(db, ctx.partition, ctx.user, "QUALITY_RULE_RESET", "EsgQualityRule", row.id,
                {"ruleCode": row.ruleCode, "metricCode": row.metricCode, "siteType": row.siteType}, before=_snapshot(row), after=None)
    await db.delete(row)
    await db.flush()
    rescored = await quality.rescore_waiting(db, ctx.partition)
    await db.commit()
    return {"ok": True, "rescored": rescored}


@router.get("/anomalies")
async def anomalies(month: str | None = None, fy: str | None = None, severity: str | None = Query(None, pattern=f"^({BLOCK}|{WARN})$"),
                    state: str = Query(AN_OPEN, pattern="^(OPEN|OVERRIDDEN|ALL)$"), plantId: str | None = None,
                    ctx: EsgCtx = Depends(require_esg("ESG.READ")), db: AsyncSession = Depends(get_db)):
    need_flag(ctx, "ff_anomaly")
    q = select(EsgEntryAnomaly, M.EsgActivityRecord).join(M.EsgActivityRecord, M.EsgActivityRecord.id == EsgEntryAnomaly.recordId).where(
        EsgEntryAnomaly.partition == ctx.partition, M.EsgActivityRecord.partition == ctx.partition)
    if state == AN_OPEN:
        q = q.where(EsgEntryAnomaly.status == AN_OPEN, M.EsgActivityRecord.isCurrent.is_(True),
                    M.EsgActivityRecord.status == M.REC_SUBMITTED)
    elif state != "ALL":
        q = q.where(EsgEntryAnomaly.status == state)
    if month:
        q = q.where(EsgEntryAnomaly.periodMonth == parse_month(month))
    elif fy:
        lo, hi = fy_bounds(fy)
        q = q.where(EsgEntryAnomaly.periodMonth >= lo, EsgEntryAnomaly.periodMonth <= hi)
    if severity:
        q = q.where(EsgEntryAnomaly.severity == severity)
    if plantId:
        q = q.where(EsgEntryAnomaly.plantId == plantId)
    rows = [(a, r) for a, r in (await db.execute(q)).all() if ctx.can_see_site(a.plantId)]
    sites = await site_map(db, ctx.partition)
    names = await user_names(db, {a.resolvedById for a, _ in rows})
    rows.sort(key=lambda x: (x[0].severity != BLOCK, x[0].periodMonth, sites.get(x[0].plantId, {}).get("code") or "", x[0].metricCode))
    items = [{"id": a.id, "rule": a.ruleCode, "title": RULES[a.ruleCode].title if a.ruleCode in RULES else a.ruleCode,
              "severity": a.severity, "status": a.status, "explanation": a.explanation, "suggestion": a.suggestionJson,
              "observed": a.observed, "expectedLow": a.expectedLow, "expectedHigh": a.expectedHigh,
              "plantId": a.plantId, "siteName": sites.get(a.plantId, {}).get("name"), "siteCode": sites.get(a.plantId, {}).get("code"),
              "periodMonth": a.periodMonth.isoformat(), "periodLabel": month_label(a.periodMonth), "metricCode": a.metricCode,
              "metricName": METRIC_BY_CODE.get(a.metricCode, {}).get("name"), "recordId": a.recordId, "taskId": a.taskId,
              "value": r.value, "unit": r.unit, "recordStatus": r.status, "computedAt": a.computedAt.isoformat(),
              "rulesVersion": a.rulesVersion, "reasonCode": a.reasonCode, "reasonLabel": REASON_CODES.get(a.reasonCode or ""),
              "justification": a.justification, "resolvedBy": names.get(a.resolvedById),
              "resolvedAt": a.resolvedAt.isoformat() if a.resolvedAt else None} for a, r in rows]
    return {"items": items, "count": len(items),
            "blocking": sum(1 for i in items if i["severity"] == BLOCK), "warnings": sum(1 for i in items if i["severity"] == WARN)}


class RescoreIn(BaseModel):
    months: list[str] | None = None


@router.post("/rescore")
async def rescore(body: RescoreIn, ctx: EsgCtx = Depends(require_esg("ESG.CLOSE")), db: AsyncSession = Depends(get_db)):
    need_flag(ctx, "ff_anomaly")
    months = [parse_month(m) for m in body.months] if body.months else None
    out = await quality.rescore_waiting(db, ctx.partition, months)
    await audit(db, ctx.partition, ctx.user, "QUALITY_RESCORE", "EsgEntryAnomaly", None, dict(out, months=body.months))
    await db.commit()
    return out


@router.get("/defaults")
async def defaults(ctx: EsgCtx = Depends(require_esg("ESG.READ"))):
    return {c: {"enabled": v[0], "severity": v[1], "threshold": v[2]} for c, v in DEFAULTS.values.items()}
