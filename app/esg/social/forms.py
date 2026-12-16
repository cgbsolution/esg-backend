"""The BRSR social and governance forms (WS6).

One form per table of ``catalog.TABLES``, filled once a financial year for the
company as a whole. Each entered cell is an ordinary ledger task at the
corporate office site for March of the year (the month the year's HR figures
already sit in), so the figures go through the review queue like any other:
draft, submit, approve or return, maker ≠ checker. An HRMS connector run files
into the same tasks.

The preview works the table out from what is entered so far (``catalog.evaluate``);
the calculation run works it out again from approved entries only. Nothing here
is a calculation input until a checker approves it.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import User

from .. import models as M
from ..access import audit, fy_bounds
from ..catalog import METRIC_BY_CODE
from ..flags import load_flags
from ..quality import service as quality
from ..quality.anomaly import BLOCK
from ..units import UnitError, to_canonical
from . import catalog as C

# What a cell holds, as the form shows it
EMPTY, DRAFT, SUBMITTED, RETURNED, APPROVED = "EMPTY", "DRAFT", "SUBMITTED", "RETURNED", "APPROVED"
MIN_JUSTIFICATION = 20


class FormError(HTTPException):
    def __init__(self, code: int, detail) -> None:
        super().__init__(code, detail)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def form_month(fy: str) -> date:
    """March of the year: where the year's company-wide figures are filed."""
    return fy_bounds(fy)[1]


def entered(t: C.Table) -> list[C.Cell]:
    """The cells a person enters on the form, in reading order (none for a feed table)."""
    if t.feed:
        return []
    out, seen = [], set()
    for r, _ in t.rows:
        for c in t.cols:
            cell = t.cell(r, c.key)
            if cell and cell.op == "IN" and c.form and cell.code not in seen:
                seen.add(cell.code)
                out.append(cell)
    return out


def table(key: str) -> C.Table:
    t = C.TABLE_BY_KEY.get(key)
    if t is None:
        raise FormError(status.HTTP_404_NOT_FOUND, f"No form {key}")
    return t


async def corporate_site(db: AsyncSession, partition: str) -> str:
    pid = (await db.execute(select(M.EsgSiteProfile.plantId).where(
        M.EsgSiteProfile.partition == partition, M.EsgSiteProfile.siteType == "OFFICE").limit(1))).scalar_one_or_none()
    if pid is None:
        raise FormError(status.HTTP_409_CONFLICT, "The company has no corporate office site to file company-wide figures at.")
    return pid


async def period_for(db: AsyncSession, partition: str, fy: str, *, create: bool) -> M.EsgReportingPeriod | None:
    m = form_month(fy)
    p = (await db.execute(select(M.EsgReportingPeriod).where(M.EsgReportingPeriod.partition == partition,
                                                             M.EsgReportingPeriod.periodMonth == m))).scalar_one_or_none()
    if p is None and create:
        p = M.EsgReportingPeriod(partition=partition, fy=fy, periodMonth=m, status=M.PERIOD_OPEN)
        db.add(p)
        await db.flush()
    return p


def _locked(p: M.EsgReportingPeriod | None) -> bool:
    return p is not None and p.status in (M.PERIOD_LOCKED, M.PERIOD_RESTATED)


def check_value(cell: C.Cell, v: float | None) -> str | None:
    """Why a value cannot go in this cell, or None."""
    if v is None:
        return None
    if v < 0:
        return "cannot be negative"
    if cell.unit == "flag" and v not in (0, 1):
        return "is yes (1) or no (0)"
    if cell.unit == "%" and v > 100:
        return "is a percentage, at most 100"
    if cell.unit == "count" and v != int(v):
        return "is a whole number"
    return None


@dataclass
class State:
    """One form, as it stands: the tasks of its entered cells and their current entries."""
    table: C.Table
    fy: str
    plant: str
    period: M.EsgReportingPeriod | None
    tasks: dict[str, M.EsgDataTask]
    records: dict[str, M.EsgActivityRecord]

    def cell_state(self, code: str) -> str:
        t, r = self.tasks.get(code), self.records.get(code)
        # a returned figure stays RETURNED until it is changed; then it is a draft again
        if t is not None and t.draftValue is not None and t.status in (M.TASK_OPEN, M.TASK_RETURNED) and (
                r is None or abs(r.value - t.draftValue) > 1e-12):
            return DRAFT
        if r is None:
            return EMPTY
        return {M.REC_SUBMITTED: SUBMITTED, M.REC_RETURNED: RETURNED, M.REC_APPROVED: APPROVED}.get(r.status, EMPTY)

    def status(self) -> str:
        states = [self.cell_state(c.code) for c in entered(self.table)]
        if not states:
            return APPROVED
        for s in (RETURNED, DRAFT, SUBMITTED):
            if s in states:
                return s
        return APPROVED if all(s == APPROVED for s in states) else EMPTY if all(s == EMPTY for s in states) else DRAFT

    def counts(self) -> dict[str, int]:
        out: dict[str, int] = defaultdict(int)
        for c in entered(self.table):
            out[self.cell_state(c.code)] += 1
        return {"cells": len(entered(self.table)), **out}


async def load(db: AsyncSession, partition: str, fy: str, t: C.Table) -> State:
    plant = await corporate_site(db, partition)
    period = await period_for(db, partition, fy, create=False)
    codes = [c.code for c in entered(t)]
    m = form_month(fy)
    tasks = {x.metricCode: x for x in (await db.execute(select(M.EsgDataTask).where(
        M.EsgDataTask.partition == partition, M.EsgDataTask.plantId == plant, M.EsgDataTask.periodMonth == m,
        M.EsgDataTask.metricCode.in_(codes or ["-"])))).scalars()}
    records = {r.metricCode: r for r in (await db.execute(select(M.EsgActivityRecord).where(
        M.EsgActivityRecord.partition == partition, M.EsgActivityRecord.plantId == plant, M.EsgActivityRecord.periodMonth == m,
        M.EsgActivityRecord.isCurrent.is_(True), M.EsgActivityRecord.metricCode.in_(codes or ["-"])))).scalars()}
    return State(t, fy, plant, period, tasks, records)


async def load_all(db: AsyncSession, partition: str, fy: str) -> list[State]:
    """Every form of the year, read in two queries."""
    plant = await corporate_site(db, partition)
    period = await period_for(db, partition, fy, create=False)
    m = form_month(fy)
    codes = sorted({c.code for t in C.TABLES for c in entered(t)})
    tasks = {x.metricCode: x for x in (await db.execute(select(M.EsgDataTask).where(
        M.EsgDataTask.partition == partition, M.EsgDataTask.plantId == plant, M.EsgDataTask.periodMonth == m,
        M.EsgDataTask.metricCode.in_(codes)))).scalars()}
    records = {r.metricCode: r for r in (await db.execute(select(M.EsgActivityRecord).where(
        M.EsgActivityRecord.partition == partition, M.EsgActivityRecord.plantId == plant, M.EsgActivityRecord.periodMonth == m,
        M.EsgActivityRecord.isCurrent.is_(True), M.EsgActivityRecord.metricCode.in_(codes)))).scalars()}
    return [State(t, fy, plant, period, tasks, records) for t in C.TABLES]


async def year_values(db: AsyncSession, partition: str, fy: str, *, drafts: State | None = None,
                      approved_only: bool = False) -> tuple[dict[str, float | None], dict[str, list[str]]]:
    """Every entered figure of the year, as the engine adds them up: submitted and approved entries
    (approved only for the report), and the form's own drafts on top for its preview."""
    lo, hi = fy_bounds(fy)
    st = [M.REC_APPROVED] if approved_only else [M.REC_APPROVED, M.REC_SUBMITTED]
    rows = (await db.execute(select(M.EsgActivityRecord).where(
        M.EsgActivityRecord.partition == partition, M.EsgActivityRecord.isCurrent.is_(True), M.EsgActivityRecord.status.in_(st),
        M.EsgActivityRecord.periodMonth >= lo, M.EsgActivityRecord.periodMonth <= hi,
        M.EsgActivityRecord.metricCode.in_(list(C.INPUTS) + ["WAGES_FEMALE_INR", "WAGES_TOTAL_INR"])))).scalars().all()
    by: dict[str, list[M.EsgActivityRecord]] = defaultdict(list)
    for r in rows:
        by[r.metricCode].append(r)
    values: dict[str, float | None] = {}
    ids: dict[str, list[str]] = {}
    for code, spec in C.INPUTS.items():
        rs = by.get(code, [])
        if not rs:
            values[code] = None
        elif spec.agg == "LAST":
            values[code] = sorted(rs, key=lambda x: (x.periodMonth, x.plantId, x.id))[-1].normalisedValue
        else:
            values[code] = round(sum(x.normalisedValue for x in rs), 6)
        ids[code] = sorted(x.id for x in rs)
    if drafts is not None:
        for c in entered(drafts.table):
            t = drafts.tasks.get(c.code)
            if drafts.cell_state(c.code) == DRAFT and t is not None:
                values[c.code] = t.draftValue
    # the one figure a table shows that the base engine works out
    f, tot = (sum(x.normalisedValue for x in by.get(k, [])) if by.get(k) else None for k in ("WAGES_FEMALE_INR", "WAGES_TOTAL_INR"))
    values["WAGES_FEMALE_PCT"] = round(f * 100 / tot, 6) if f is not None and tot else None
    return values, ids


def preview(t: C.Table, values: dict[str, float | None]) -> tuple[dict[str, dict], list[dict]]:
    """Every cell of the table worked out from ``values``, and what looks wrong."""
    derived = C.evaluate(values)
    cells: dict[str, dict] = {}
    checks: list[dict] = []
    for (r, col), cell in t.cells.items():
        # a reference to another table's worked-out figure (a headcount total) is worked out too
        if cell.op in ("SUM", "PCT", "LTIFR") or (cell.op == "REF" and cell.code in derived):
            v, _src, note, formula = derived[cell.code]
            cells[cell.code] = {"value": v, "note": note, "formula": formula}
            if cell.op == "PCT" and v is not None and v > 100 + 1e-9 and t.key != "A20":
                checks.append({"code": cell.code, "row": r, "col": col,
                               "message": f"{C.pick(dict(t.rows)[r], 'en')}: {round(v, 1)}% — more than the total it is a share of."})
        else:
            cells[cell.code] = {"value": values.get(cell.code), "note": None, "formula": None}
    for cell in t.hidden:
        v, _src, note, formula = derived[cell.code]
        cells[cell.code] = {"value": v, "note": note, "formula": formula}
    return cells, checks


def form_out(s: State, lang: str, values: dict[str, float | None], names: dict[str, str]) -> dict:
    t = s.table
    cells, checks = preview(t, values)
    entries = {}
    for c in entered(t):
        task, rec = s.tasks.get(c.code), s.records.get(c.code)
        entries[c.code] = {
            "state": s.cell_state(c.code), "draft": task.draftValue if task else None, "value": rec.value if rec else None,
            "recordId": rec.id if rec else None, "taskId": task.id if task else None, "maker": names.get(rec.makerId) if rec else None,
            "makerId": rec.makerId if rec else None, "checker": names.get(rec.checkerId) if rec else None,
            "reviewComment": rec.reviewComment if rec else None, "origin": rec.origin if rec else None,
            "lastComment": task.lastComment if task else None}
    return {**C.layout(t, lang, form=True), "fy": s.fy, "status": s.status(), "counts": s.counts(),
            "periodStatus": s.period.status if s.period else None, "locked": _locked(s.period), "month": form_month(s.fy).isoformat(),
            "entries": entries, "cells": cells, "checks": checks, "catalogue": C.VERSION}


# ── changing a form ─────────────────────────────────────────────────────────
def _validate(t: C.Table, values: dict[str, float | None]) -> dict[str, float | None]:
    allowed = {c.code: c for c in entered(t)}
    bad = [k for k in values if k not in allowed]
    if bad:
        raise FormError(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Not a cell you enter on this form: {', '.join(sorted(bad)[:5])}")
    problems = [f"{allowed[k].code} {why}" for k, v in values.items() if (why := check_value(allowed[k], v))]
    if problems:
        raise FormError(status.HTTP_422_UNPROCESSABLE_CONTENT, {"message": "Some values cannot be saved.", "problems": problems})
    return values


async def _checker_for(db: AsyncSession, partition: str, plant: str) -> str | None:
    return (await db.execute(select(M.EsgDataTask.checkerId).where(
        M.EsgDataTask.partition == partition, M.EsgDataTask.plantId == plant, M.EsgDataTask.checkerId.is_not(None))
        .order_by(M.EsgDataTask.periodMonth.desc()).limit(1))).scalar_one_or_none()


async def save_draft(db: AsyncSession, partition: str, user: User, fy: str, t: C.Table, values: dict[str, float | None]) -> State:
    """Keep what is typed so far. Nothing is filed: a draft is never a calculation input. The caller commits."""
    if t.feed:
        raise FormError(status.HTTP_409_CONFLICT, f"{C.pick(t.title, 'en')} is filled from {t.feed}, not on a form.")
    _validate(t, values)
    period = await period_for(db, partition, fy, create=True)
    if _locked(period):
        raise FormError(status.HTTP_423_LOCKED, f"{form_month(fy):%b %Y} is {period.status.lower()}. Request a restatement to change a figure.")
    s = await load(db, partition, fy, t)
    s.period = period
    checker = await _checker_for(db, partition, s.plant)
    changed = {}
    for code, v in values.items():
        task = s.tasks.get(code)
        if task is None:
            if v is None:
                continue
            task = M.EsgDataTask(partition=partition, plantId=s.plant, periodId=period.id, periodMonth=period.periodMonth, metricCode=code,
                                 assigneeId=user.id, checkerId=checker, dueDate=period.periodMonth + timedelta(days=60), status=M.TASK_OPEN)
            db.add(task)
            s.tasks[code] = task
        if task.status in (M.TASK_SUBMITTED, M.TASK_APPROVED) and (rec := s.records.get(code)) is not None and v is not None and abs(rec.value - v) < 1e-12:
            continue  # unchanged from what is filed
        if task.status == M.TASK_SUBMITTED:
            raise FormError(status.HTTP_409_CONFLICT, f"{code} waits for review; it changes once it is approved or returned.")
        if task.draftValue != v:
            changed[code] = {"before": task.draftValue, "after": v}
        task.draftValue, task.draftUnit = v, METRIC_BY_CODE[code]["unit"] if v is not None else None
        if task.status == M.TASK_APPROVED:
            task.status = M.TASK_OPEN  # a correction of an approved figure: filed again when submitted
    await db.flush()
    if changed:
        await audit(db, partition, user, "SOCIAL_FORM_DRAFT", "EsgSocialForm", f"{t.key}:{fy}", {"table": t.key, "brsr": t.brsr, "fy": fy},
                    before={k: v["before"] for k, v in changed.items()}, after={k: v["after"] for k, v in changed.items()})
    return s


async def submit(db: AsyncSession, partition: str, user: User, fy: str, t: C.Table, values: dict[str, float | None] | None,
                 comment: str | None) -> tuple[State, list[str]]:
    """File every drafted or returned cell as a submitted entry for review (a returned figure may go back
    unchanged, with a comment for the reviewer). The caller commits."""
    s = await save_draft(db, partition, user, fy, t, values or {})
    filed: list[str] = []
    now = _now()
    anomaly = (await load_flags(db, partition)).get("ff_anomaly")
    new_recs = []
    for c in entered(t):
        task = s.tasks.get(c.code)
        if task is None or s.cell_state(c.code) not in (DRAFT, RETURNED) or task.draftValue is None:
            continue
        prev = s.records.get(c.code)
        meta = METRIC_BY_CODE[c.code]
        try:
            conv = to_canonical(task.draftValue, meta["unit"], meta["unit"])
        except UnitError as e:  # pragma: no cover - same unit
            raise FormError(status.HTTP_422_UNPROCESSABLE_CONTENT, str(e)) from e
        rec = M.EsgActivityRecord(
            partition=partition, plantId=s.plant, periodId=s.period.id, periodMonth=s.period.periodMonth, metricCode=c.code,
            value=task.draftValue, unit=meta["unit"], normalisedValue=conv.value, normalisedUnit=conv.unit, conversionNote=conv.note,
            sourceType="MANUAL", sourceRef=f"form:{t.brsr}", makerId=user.id, status=M.REC_SUBMITTED, aiAssisted=False, evidenceIds=[],
            comment=comment, taskId=task.id, version=(prev.version + 1) if prev else 1, supersedesId=prev.id if prev else None,
            isCurrent=True, createdAt=now, submittedAt=now, origin="manual")
        if prev is not None:
            prev.isCurrent = False
            if prev.status in (M.REC_RETURNED, M.REC_SUBMITTED):
                prev.status = M.REC_SUPERSEDED
        db.add(rec)
        await db.flush()
        task.status, task.currentRecordId = M.TASK_SUBMITTED, rec.id
        s.records[c.code] = rec
        new_recs.append(rec)
        filed.append(rec.id)
        await audit(db, partition, user, "RECORD_SUBMIT", "EsgActivityRecord", rec.id,
                    {"taskId": task.id, "value": rec.value, "unit": rec.unit, "origin": "manual", "form": t.brsr},
                    before={"value": prev.value, "status": prev.status} if prev else None, after={"value": rec.value, "status": rec.status})
    if not filed:
        raise FormError(status.HTTP_409_CONFLICT, "Nothing new to submit: every figure on the form is already filed.")
    if anomaly:
        await quality.score_records(db, partition, new_recs, now)
    return s, filed


async def review(db: AsyncSession, partition: str, user: User, fy: str, t: C.Table, action: str, comment: str | None,
                 reason_code: str | None = None, justification: str | None = None) -> tuple[State, int]:
    """Approve or return every figure of the form that waits for review, all or none. The caller commits."""
    from ..common import APPROVAL_REASONS
    from ..models_quality import AN_OPEN, AN_OVERRIDDEN, REASON_CODES, EsgEntryAnomaly

    s = await load(db, partition, fy, t)
    if _locked(s.period):
        raise FormError(status.HTTP_423_LOCKED, f"{form_month(fy):%b %Y} is {s.period.status.lower()}.")
    waiting = [(s.tasks[c.code], s.records[c.code]) for c in entered(t)
               if c.code in s.tasks and c.code in s.records and s.tasks[c.code].status == M.TASK_SUBMITTED
               and s.records[c.code].status == M.REC_SUBMITTED]
    if not waiting:
        raise FormError(status.HTTP_409_CONFLICT, "Nothing on this form waits for review.")
    own = [r.metricCode for _, r in waiting if r.makerId == user.id]
    if own:
        raise FormError(status.HTTP_403_FORBIDDEN, f"You entered {len(own)} of these figures, so you cannot also review them (maker ≠ checker).")
    now = _now()
    if action == "return":
        if not (comment or "").strip():
            raise FormError(status.HTTP_422_UNPROCESSABLE_CONTENT, "Say what needs to change when returning a form.")
        for task, r in waiting:
            r.status, r.checkerId, r.reviewedAt, r.reviewComment = M.REC_RETURNED, user.id, now, comment
            task.status, task.lastComment, task.draftValue = M.TASK_RETURNED, comment, r.value
            await audit(db, partition, user, "RECORD_RETURN", "EsgActivityRecord", r.id, {"taskId": task.id, "comment": comment, "form": t.brsr},
                        before={"status": M.REC_SUBMITTED}, after={"status": M.REC_RETURNED}, reason=comment)
        return s, len(waiting)
    found: dict[str, list] = defaultdict(list)
    if (await load_flags(db, partition)).get("ff_anomaly"):
        await quality.score_records(db, partition, [r for _, r in waiting], now)
        for a in (await db.execute(select(EsgEntryAnomaly).where(EsgEntryAnomaly.partition == partition, EsgEntryAnomaly.status == AN_OPEN,
                                                                 EsgEntryAnomaly.recordId.in_([r.id for _, r in waiting])))).scalars():
            found[a.recordId].append(a)
    blocks = sum(1 for v in found.values() for a in v if a.severity == BLOCK)
    just = (justification or "").strip()
    if blocks and (reason_code not in REASON_CODES or len(just) < MIN_JUSTIFICATION):
        raise FormError(status.HTTP_422_UNPROCESSABLE_CONTENT, {
            "message": f"{blocks} figure{'s' if blocks > 1 else ''} on this form {'have' if blocks > 1 else 'has'} a blocking flag. "
                       f"Choose a reason ({', '.join(REASON_CODES.values())}) and explain in at least {MIN_JUSTIFICATION} characters.",
            "code": "JUSTIFICATION_REQUIRED"})
    for task, r in waiting:
        flags = found.get(r.id, [])
        r.status, r.checkerId, r.reviewedAt, r.reviewComment = M.REC_APPROVED, user.id, now, comment
        task.status, task.lastComment = M.TASK_APPROVED, comment
        if any(a.severity == BLOCK for a in flags):
            r.approvalReasonCode, r.approvalJustification = reason_code, just
        for a in flags:
            a.status, a.resolvedById, a.resolvedAt = AN_OVERRIDDEN, user.id, now
            if r.approvalReasonCode:
                a.reasonCode, a.justification = reason_code, just
        await audit(db, partition, user, "RECORD_APPROVE", "EsgActivityRecord", r.id,
                    {"taskId": task.id, "comment": comment, "form": t.brsr, "overridden": [a.ruleCode for a in flags],
                     "reason": APPROVAL_REASONS.get(r.approvalReasonCode or "")},
                    before={"status": M.REC_SUBMITTED}, after={"status": M.REC_APPROVED})
    return s, len(waiting)
