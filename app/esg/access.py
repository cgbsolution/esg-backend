"""ESG access layer: who the caller is, which partition and sites they may
see, module enablement, period locks and the hash-chained audit trail.

Gating, in order:
1. Role permissions — ``ESG.*`` codes via ``app.services.permissions``.
2. Module switches — ``EsgModuleToggle`` (opt-out, company or site) via
   ``app.services.modules``.
3. Row-level site scope — ``EsgUserSite`` rows. Users holding ESG.SCOPE_ALL see
   every site of their partition.
4. Assessors read only — an account whose only ESG permission is ESG.ASSURE may
   change nothing but its own queries (and ask the read-only data chat).
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import get_current_user, get_db
from app.models.user import User
from app.services.modules import is_enabled_for_plant
from app.services.permissions import permission_codes

from .flags import load_flags
from .models import (
    PERIOD_LOCKED,
    PERIOD_RESTATED,
    EsgAuditLog,
    EsgReportingPeriod,
    EsgSiteProfile,
    EsgTenantSetting,
    EsgUserSite,
)
from .tenancy import bind_tenant

PERMISSIONS = {
    "ESG.READ": "View ESG data, results and reports",
    "ESG.SCOPE_ALL": "See every site of the partition (otherwise assigned sites only)",
    "ESG.ENTER": "Enter monthly ESG data and upload evidence (maker)",
    "ESG.CHECK": "Approve or return submitted ESG data (checker)",
    "ESG.CLOSE": "Resolve data-quality issues and manage close readiness",
    "ESG.LOCK": "Lock reporting periods",
    "ESG.CALC": "Run ESG calculations",
    "ESG.RESTATE_REQUEST": "Request a restatement of a locked period",
    "ESG.RESTATE_APPROVE": "Approve a restatement",
    "ESG.FACTOR_MANAGE": "Draft emission factor set versions",
    "ESG.FACTOR_APPROVE": "Approve and publish emission factor set versions",
    "ESG.REPORT": "Assemble BRSR / framework reports and edit narratives",
    "ESG.REPORT_APPROVE": "Approve narratives",
    "ESG.VALUE_CHAIN": "Manage value-chain partners and questionnaires",
    "ESG.CHEMISTRY": "Manage chemical screening, wastewater tests and certificates",
    "ESG.STRATEGY": "Manage missions, materiality, targets and climate risk",
    "ESG.BENEFIT_VALIDATE": "Validate or reject claimed savings (never your own)",
    "ESG.ASSURANCE_MANAGE": "Create assessor engagements and answer queries",
    "ESG.ASSURE": "Assessor read-only access to locked figures (external)",
    "ESG.COPILOT": "Use the ESG copilot",
    "ESG.BENCHMARK": "View peer benchmarks",
    "ESG.IMPORT": "Run legacy data imports",
    "ESG.EXEC": "View executive dashboards",
    "ESG.ADMIN": "ESG settings (AI, locale, module setup)",
}

ALL_CODES = list(PERMISSIONS)
INTERNAL = [c for c in ALL_CODES if c != "ESG.ASSURE"]

ROLES = {
    "ESG_ADMIN": ("ESG Admin", INTERNAL),
    "ESG_SUSTAINABILITY_LEAD": ("Sustainability Lead", [
        c for c in INTERNAL if c not in ("ESG.ADMIN", "ESG.FACTOR_MANAGE")
    ]),
    "ESG_PLANT_CONTRIBUTOR": ("Plant Contributor", ["ESG.READ", "ESG.ENTER"]),
    "ESG_PLANT_CHECKER": ("Plant Checker", ["ESG.READ", "ESG.CHECK"]),
    "ESG_FUNCTION_OWNER": ("Function Owner (HR / Finance)", ["ESG.READ", "ESG.ENTER", "ESG.CHECK", "ESG.IMPORT"]),
    "ESG_PROCUREMENT_OWNER": ("Function Owner — Procurement (value chain)", ["ESG.READ", "ESG.ENTER", "ESG.CHECK", "ESG.IMPORT", "ESG.VALUE_CHAIN"]),
    "ESG_EXECUTIVE": ("Executive (read-only dashboards)", ["ESG.READ", "ESG.EXEC", "ESG.BENCHMARK"]),
    "ESG_ASSESSOR": ("Assessor (external, read-only)", ["ESG.ASSURE"]),
}


@dataclass
class EsgCtx:
    user: User
    partition: str
    setting: EsgTenantSetting
    site_ids: list[str]  # sites this user may see
    all_sites: bool
    perms: set[str] = field(default_factory=set)
    flags: dict[str, bool] = field(default_factory=dict)

    def has(self, code: str) -> bool:
        return code in self.perms

    def can_see_site(self, plant_id: str | None) -> bool:
        return plant_id is None or self.all_sites or plant_id in self.site_ids


async def _perm_set(db: AsyncSession, user_id: str) -> set[str]:
    return await permission_codes(db, user_id) & set(ALL_CODES)


async def resolve_partition(db: AsyncSession, user: User) -> str | None:
    """The tenant a user belongs to, from their home site or a site they cover.
    Someone with neither belongs to no tenant and gets nothing."""
    if user.plantId:
        prof = (await db.execute(select(EsgSiteProfile).where(EsgSiteProfile.plantId == user.plantId))).scalar_one_or_none()
        if prof:
            return prof.partition
    us = (await db.execute(select(EsgUserSite).where(EsgUserSite.userId == user.id).limit(1))).scalar_one_or_none()
    if us:
        prof = (await db.execute(select(EsgSiteProfile).where(EsgSiteProfile.plantId == us.plantId))).scalar_one_or_none()
        if prof:
            return prof.partition
    return None


# The only writes open to an external assessor: raising and replying to its queries, and asking
# the data chat (which reads). Everything else answers 403, whatever the route itself checks.
ASSESSOR_WRITES = (
    re.compile(r"^/api/esg/assessor/queries$"),
    re.compile(r"^/api/esg/assessor/queries/[^/]+/reply$"),
    re.compile(r"^/api/esg/copilot/v2/ask$"),
)
READ_METHODS = {"GET", "HEAD", "OPTIONS"}


def assessor_only(perms: set[str]) -> bool:
    return "ESG.ASSURE" in perms and not (perms & set(INTERNAL))


def require_esg(permission: str | None = "ESG.READ", module: str = "ESG_CORE"):
    """Dependency: resolve the ESG context and enforce one permission + module."""

    async def _dep(
        request: Request,
        user: User = Depends(get_current_user),
        db: AsyncSession = Depends(get_db),
    ) -> EsgCtx:
        partition = await resolve_partition(db, user)
        if not partition:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "No ESG partition is configured for your account.")
        bind_tenant(db, partition)
        setting = (await db.execute(select(EsgTenantSetting).where(EsgTenantSetting.partition == partition))).scalar_one()
        if not is_enabled_for_plant(module, user.plantId) or not is_enabled_for_plant("ESG_CORE", user.plantId):
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"The {module} module is disabled for your site.")
        perms = await _perm_set(db, user.id)
        if (request.method not in READ_METHODS and assessor_only(perms)
                and not any(p.match(request.url.path) for p in ASSESSOR_WRITES)):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Assessors have read-only access.")
        if permission and permission not in perms:
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"Missing permission '{permission}'")
        all_sites = "ESG.SCOPE_ALL" in perms
        if all_sites:
            sites = [p for (p,) in (await db.execute(select(EsgSiteProfile.plantId).where(EsgSiteProfile.partition == partition))).all()]
        else:
            sites = [p for (p,) in (await db.execute(select(EsgUserSite.plantId).where(EsgUserSite.userId == user.id))).all()]
            if user.plantId and user.plantId not in sites:
                prof = (await db.execute(select(EsgSiteProfile.plantId).where(EsgSiteProfile.plantId == user.plantId, EsgSiteProfile.partition == partition))).scalar_one_or_none()
                if prof:
                    sites.append(user.plantId)
        return EsgCtx(user=user, partition=partition, setting=setting, site_ids=sites, all_sites=all_sites, perms=perms,
                      flags=await load_flags(db, partition))

    return _dep


def need(ctx: EsgCtx, code: str) -> None:
    if code not in ctx.perms:
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"Missing permission '{code}'")


def need_site(ctx: EsgCtx, plant_id: str | None) -> None:
    if not ctx.can_see_site(plant_id):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This site is outside your ESG scope.")


async def get_period(db: AsyncSession, partition: str, month: date) -> EsgReportingPeriod:
    p = (await db.execute(select(EsgReportingPeriod).where(
        EsgReportingPeriod.partition == partition, EsgReportingPeriod.periodMonth == month
    ))).scalar_one_or_none()
    if p is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No reporting period for {month:%b %Y}")
    return p


def assert_period_open(period: EsgReportingPeriod) -> None:
    """Locked (or restated) periods reject every direct write. Changes go
    through the restatement workflow only."""
    if period.status in (PERIOD_LOCKED, PERIOD_RESTATED):
        raise HTTPException(
            status.HTTP_423_LOCKED,
            f"{period.periodMonth:%b %Y} is {period.status.lower()}. Request a restatement to change it.",
        )


async def audit(db: AsyncSession, partition: str, actor: User | None, action: str, entity: str,
                entity_id: str | None, detail: dict | None = None, actor_label: str | None = None, *,
                before: dict | None = None, after: dict | None = None, reason: str | None = None) -> None:
    """Add one audit row. ``before`` and ``after`` hold the changed fields of a
    change; ``reason`` is what the person gave. None of the three may hold a secret."""
    prev = (await db.execute(
        select(EsgAuditLog.hash).where(EsgAuditLog.partition == partition)
        .order_by(EsgAuditLog.createdAt.desc(), EsgAuditLog.id.desc()).limit(1)
    )).scalar_one_or_none()
    now = datetime.now(timezone.utc)
    body = {"p": prev, "a": action, "e": entity, "i": entity_id, "u": actor.id if actor else actor_label,
            "d": detail, "t": now.isoformat()}
    role = actor.role if actor else None
    # Keys are added only when present, so rows written before they existed still verify.
    body |= {k: v for k, v in (("r", role), ("b", before), ("n", after), ("w", reason)) if v is not None}
    payload = json.dumps(body, sort_keys=True, default=str)
    db.add(EsgAuditLog(
        partition=partition, actorId=actor.id if actor else None, actorLabel=actor_label or (actor.name if actor else None),
        action=action, entity=entity, entityId=entity_id, detailJson=detail, actorRole=role,
        beforeJson=before, afterJson=after, reason=reason, prevHash=prev,
        hash=hashlib.sha256(payload.encode()).hexdigest(), createdAt=now,
    ))


def client_ip(request: Request | None) -> str | None:
    return request.client.host if request and request.client else None


def fy_of(d: date) -> str:
    y = d.year if d.month >= 4 else d.year - 1
    return f"FY {y}-{str(y + 1)[2:]}"


def fy_bounds(fy: str) -> tuple[date, date]:
    y = int(fy.split()[1][:4])
    return date(y, 4, 1), date(y + 1, 3, 1)


def months_between(a: date, b: date) -> list[date]:
    out, cur = [], date(a.year, a.month, 1)
    while cur <= b:
        out.append(cur)
        cur = date(cur.year + (cur.month // 12), cur.month % 12 + 1, 1)
    return out
