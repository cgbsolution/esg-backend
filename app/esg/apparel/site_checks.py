"""Checks on the company's own sites that raise corrective actions (CAPAs).

* Wastewater: each parameter of a site's test is judged against its limits in code, both sides
  (pH has a floor as well as a ceiling). Every exceedance raises one CAPA (kind ``WASTEWATER``,
  linked to the test row, which holds one parameter), owned by the site's checker and due 30 days
  after the result was recorded. Running the check again raises nothing new.
* Chemistry: a site inventory line whose restricted substance is above its group's limit raises
  one CAPA (kind ``CHEMISTRY``), the same way. ``app.esg.routers.value_chain`` runs the screen.

CAPA numbers are per company: ESG-CAPA-0001 upwards in each.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import models as M
from ..access import EsgCtx, audit
from ..common import site_map
from ..formatting import day, num
from ..models_apparel import EsgZdhcWwLimit
from . import zdhc as Z

KIND_CHEMISTRY, KIND_WASTEWATER = "CHEMISTRY", "WASTEWATER"
SITE_KINDS = (KIND_CHEMISTRY, KIND_WASTEWATER)
CAPA_DAYS = 30
CAPA_PREFIX = "ESG-CAPA-"
RECORDING_ROLES = ("ESG_PLANT_CHECKER", "ESG_PLANT_CONTRIBUTOR")


# ── numbering and owners ────────────────────────────────────────────────────
async def next_capa_no(db: AsyncSession, partition: str) -> int:
    """The next free CAPA number of this company (other companies number their own)."""
    refs = (await db.execute(select(M.EsgIssueCapa.refNo).where(M.EsgIssueCapa.partition == partition,
                                                                 M.EsgIssueCapa.refNo.like(f"{CAPA_PREFIX}%")))).scalars().all()
    nums = [int(r.rsplit("-", 1)[1]) for r in refs if r.rsplit("-", 1)[1].isdigit()]
    return (max(nums) if nums else 0) + 1


async def site_checkers(db: AsyncSession, plant_ids: list[str]) -> dict[str, str]:
    """Each site's ESG checker, by name: the owner of the site's CAPAs."""
    if not plant_ids:
        return {}
    from app.models.user import User
    rows = (await db.execute(select(M.EsgUserSite.plantId, User.name).join(User, User.id == M.EsgUserSite.userId).where(
        M.EsgUserSite.plantId.in_(plant_ids), M.EsgUserSite.esgRole == "ESG_PLANT_CHECKER").order_by(User.name))).all()
    out: dict[str, str] = {}
    for pid, name in rows:
        out.setdefault(pid, name)
    return out


async def can_record(db: AsyncSession, ctx: EsgCtx, plant_id: str) -> None:
    """Site results are recorded by the site's checker or contributor, or by the sustainability team
    (chemistry permission) for any site they cover."""
    if not ctx.can_see_site(plant_id):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This site is outside your ESG scope.")
    if ctx.has("ESG.CHEMISTRY"):
        return
    role = (await db.execute(select(M.EsgUserSite.esgRole).where(M.EsgUserSite.userId == ctx.user.id, M.EsgUserSite.plantId == plant_id,
                                                                 M.EsgUserSite.esgRole.in_(RECORDING_ROLES)))).first()
    if role is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the site's checker or contributor, or the sustainability team, can record results.")


# ── wastewater ──────────────────────────────────────────────────────────────
def ww_limits(t: M.EsgWastewaterTest) -> tuple[float | None, float | None]:
    """(lower, upper). A row from before two-sided limits has its single limit as the ceiling."""
    if t.limitMin is None and t.limitMax is None:
        return None, t.limitValue
    return t.limitMin, t.limitMax


def ww_passed(t: M.EsgWastewaterTest) -> bool:
    lo, hi = ww_limits(t)
    return not ((lo is not None and t.value < lo) or (hi is not None and t.value > hi))


def ww_limit_text(t: M.EsgWastewaterTest) -> str:
    lo, hi = ww_limits(t)
    return Z.limit_text(lo, hi, t.unit)


def ww_exceedance(t: M.EsgWastewaterTest) -> tuple[str | None, float | None]:
    """("above" | "below", % beyond the limit crossed) for a failing result."""
    lo, hi = ww_limits(t)
    if hi is not None and t.value > hi:
        return "above", round((t.value - hi) * 100 / hi, 1) if hi else None
    if lo is not None and t.value < lo:
        return "below", round((lo - t.value) * 100 / lo, 1) if lo else None
    return None, None


def _ww_capa_text(t: M.EsgWastewaterTest, site_code: str) -> tuple[str, str]:
    side, _ = ww_exceedance(t)
    lim = ww_limit_text(t)
    title = f"Wastewater {t.parameter} {num(t.value, 3)} {t.unit} {side} the limit ({lim}) at {site_code}, sample {day(t.sampleDate)}"
    action = (f"Find the cause of the {t.parameter} result ({num(t.value, 3)} {t.unit} against {lim}, {t.labName}"
              f"{', report ' + t.reportRef if t.reportRef else ''}); check the effluent treatment plant's operation and dosing; "
              f"take a fresh sample and record its result; record what was changed.")
    return title[:250], action


async def raise_ww_capas(db: AsyncSession, partition: str, actor, tests: list[M.EsgWastewaterTest], now: datetime) -> list[M.EsgIssueCapa]:
    """One CAPA for each failing test parameter that has none. Re-runnable: nothing is raised twice.
    Due 30 days after the result was recorded (when it was raised, for a result recorded before
    results carried that date)."""
    for t in tests:
        t.passed = ww_passed(t)
    failing = [t for t in tests if t.partition == partition and not t.passed]
    if not failing:
        await db.flush()
        return []
    have = {sid for (sid,) in (await db.execute(select(M.EsgIssueCapa.sourceId).where(
        M.EsgIssueCapa.partition == partition, M.EsgIssueCapa.sourceKind == KIND_WASTEWATER,
        M.EsgIssueCapa.sourceId.in_([t.id for t in failing])))).all()}
    todo = [t for t in failing if t.id not in have]
    if not todo:
        await db.flush()
        return []
    sm = await site_map(db, partition)
    owners = await site_checkers(db, list({t.plantId for t in todo}))
    no = await next_capa_no(db, partition)
    out = []
    for t in sorted(todo, key=lambda t: (t.sampleDate, sm.get(t.plantId, {}).get("code") or "", t.parameter)):
        title, action = _ww_capa_text(t, sm.get(t.plantId, {}).get("code") or "")
        base: date = (t.recordedAt or now).date()
        c = M.EsgIssueCapa(partition=partition, refNo=f"{CAPA_PREFIX}{no:04d}", sourceKind=KIND_WASTEWATER, sourceId=t.id, plantId=t.plantId,
                           title=title, action=action, ownerName=owners.get(t.plantId) or (actor.name if actor else "Site checker"),
                           dueDate=base + timedelta(days=CAPA_DAYS), status="OPEN", createdAt=now, updatedAt=now)
        db.add(c)
        await db.flush()
        no += 1
        out.append(c)
        side, pct = ww_exceedance(t)
        await audit(db, partition, actor, "CAPA_RAISE", "EsgIssueCapa", c.id,
                    {"refNo": c.refNo, "kind": KIND_WASTEWATER, "wastewaterTestId": t.id, "parameter": t.parameter, "value": t.value,
                     "limit": ww_limit_text(t), "side": side, "exceedancePct": pct}, actor_label=None if actor else "system")
    return out


async def failing_site_tests(db: AsyncSession, partition: str) -> list[M.EsgWastewaterTest]:
    rows = (await db.execute(select(M.EsgWastewaterTest).where(M.EsgWastewaterTest.partition == partition))).scalars().all()
    return [t for t in rows if not ww_passed(t)]


async def record_site_tests(db: AsyncSession, ctx: EsgCtx, *, plant_id: str, sample_date: date, lab: str, report_ref: str | None,
                            results: list[dict], now: datetime) -> tuple[list[M.EsgWastewaterTest], list[M.EsgIssueCapa]]:
    """A site's lab report: each parameter judged against its limits (the ones given, a site's consent
    limit, or else the company's wastewater limits), and a CAPA for each exceedance."""
    await Z.ensure_limits(db, ctx.partition)
    limits = {r.parameter: r for r in (await db.execute(select(EsgZdhcWwLimit).where(EsgZdhcWwLimit.partition == ctx.partition))).scalars()}
    have = {p for (p,) in (await db.execute(select(M.EsgWastewaterTest.parameter).where(
        M.EsgWastewaterTest.partition == ctx.partition, M.EsgWastewaterTest.plantId == plant_id,
        M.EsgWastewaterTest.sampleDate == sample_date))).all()}
    rows, bad, dup = [], [], []
    for r in results:
        given = str(r.get("parameter") or "").strip()
        par = Z.canonical_parameter(given, list(limits)) or given
        unit = Z.canonical_unit(str(r.get("unit") or ""))
        lo, hi = r.get("limitMin"), r.get("limitMax")
        lim = limits.get(par)
        if lo is None and hi is None:
            if lim is None:
                bad.append(f"{given}: there is no limit for it; give the site's consent limit.")
                continue
            if unit != lim.unit:
                bad.append(f"{given}: the limit is in {lim.unit}, the result in {unit or 'no unit'}.")
                continue
            lo, hi = lim.limitMin, lim.limitMax
        elif lo is not None and hi is not None and lo > hi:
            bad.append(f"{given}: the lower limit is above the upper one.")
            continue
        if par in have or par in {x.parameter for x in rows}:
            dup.append(par)
            continue
        rows.append(M.EsgWastewaterTest(partition=ctx.partition, plantId=plant_id, sampleDate=sample_date, labName=lab, parameter=par,
                                        value=float(r["value"]), unit=unit, limitMin=lo, limitMax=hi, limitValue=hi if hi is not None else lo,
                                        passed=True, recordedAt=now, recordedById=ctx.user.id, reportRef=report_ref))
    if bad:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, {"code": "BAD_RESULT", "message": " ".join(bad)})
    if dup:
        raise HTTPException(status.HTTP_409_CONFLICT, {"code": "ALREADY_RECORDED",
                                                       "message": f"Already recorded for this sample: {', '.join(sorted(set(dup)))}."})
    for t in rows:
        t.passed = ww_passed(t)
        db.add(t)
    await db.flush()
    await audit(db, ctx.partition, ctx.user, "SITE_WASTEWATER_TEST", "EsgWastewaterTest", rows[0].id if rows else None,
                {"plantId": plant_id, "sampleDate": sample_date.isoformat(), "lab": lab, "reportRef": report_ref, "parameters": len(rows),
                 "failed": [t.parameter for t in rows if not t.passed]})
    capas = await raise_ww_capas(db, ctx.partition, ctx.user, rows, now)
    return rows, capas


# ── chemistry ───────────────────────────────────────────────────────────────
def chem_capa(c: M.EsgSiteChemical, m: Z.Match, site_code: str, ref: str, owner: str, today: date) -> M.EsgIssueCapa:
    e = m.entry
    tested = f"lab result {num(m.tested, 4)} {m.tested_unit or e.unit or ''}".strip() if m.tested is not None else "declared in the formulation"
    limit = "not intentionally added" if not e.limit else f"{num(e.limit, 4)} {e.unit or ''}".strip()
    return M.EsgIssueCapa(
        partition=c.partition, refNo=ref, sourceKind=KIND_CHEMISTRY, sourceId=c.id, plantId=c.plantId,
        title=f"{e.row.listCode} group {e.group_name}: {e.substance} (CAS {e.cas}) in {c.productName} at {site_code}"[:250],
        action=(f"{e.substance} {tested} against the group limit of {limit} ({e.row.listVersion}"
                f"{', report ' + c.testReportRef if c.testReportRef else ''}). Quarantine remaining stock of {c.productName} "
                f"({num(c.quantityKg, 0)} kg, supplier {c.supplierName}); obtain a substitute free of the {e.group_name} group and a fresh "
                f"conformance declaration; have affected lots analysed again; update the chemical inventory."),
        ownerName=owner, dueDate=today + timedelta(days=CAPA_DAYS), status="OPEN")
