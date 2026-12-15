"""Connector runs (WS2B).

A run reads its source, maps every row with the template version it pinned
when it started, keeps every row (accepted, rejected with reasons, skipped or
a duplicate of a row accepted before), then files the totals:

* one entry per site, metric and period, totalled from every row the connector
  has accepted for it, so a later file that adds rows updates the total;
* filed only once the period has ended: until then the rows are held, and the
  daily ``connectors.settle`` job files them;
* filed as *submitted*, with the connector as maker, so it goes through the
  review queue like any other entry. Nothing here approves.

An entry a person has submitted, or one already approved with a different
value, is never overwritten: the connector's rows for it are rejected with
the reason, and show in the rejected-row CSV.

Runs are jobs (``connector.run``) and retry with backoff; the last failure
tells the sustainability lead and the connector's owner, in the portal and by
email.
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import logging
import re
from collections import Counter
from datetime import date, datetime, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import User

from .. import jobs
from .. import models as M
from .. import notify
from ..access import audit, fy_of
from ..catalog import METRIC_BY_CODE
from ..common import read_bytes, site_map, store_bytes
from ..flags import load_flags
from ..formatting import IST, num
from ..models_connectors import (CONN_ACTIVE, ROW_ACCEPTED, ROW_DUPLICATE, ROW_REJECTED, ROW_SKIPPED, RUN_DONE, RUN_FAILED, RUN_PARTIAL,
                                 RUN_RUNNING, TPL_PUBLISHED, EsgConnector, EsgConnectorRow, EsgConnectorRun, EsgMappingTemplate,
                                 EsgMappingTemplateVersion, maker_id)
from ..models_intake import EsgSiteMeter
from ..quality import service as quality
from ..tenancy import tenant
from . import mapping as MP
from .transports import Fetched, SourceError, https_fetch, odata_fetch, sftp_fetch

log = logging.getLogger("esg.connectors")
RETRIES = 3
PULL_KINDS = ("sftp_csv", "https_pull", "odata")
ORIGIN = {"HRMS": "hrms"}  # every other family files as "connector"
SOURCE_TYPE = {"ERP": "ERP", "HRMS": "HRMS", "METER": "METER"}
CHUNK = 1000


class ConnectorError(ValueError):
    """Something the person asking can fix: no published template, the wrong kind of connector."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def today_ist(now: datetime) -> date:
    return now.astimezone(IST).date()


# ── what rows are checked against ───────────────────────────────────────────
async def lookups(db: AsyncSession, partition: str, today: date) -> MP.Lookups:
    sites = await site_map(db, partition)
    meters: dict[str, tuple[str, str]] = {}
    for m in (await db.execute(select(EsgSiteMeter).where(EsgSiteMeter.partition == partition, EsgSiteMeter.active))).scalars():
        meters[MP.norm(m.accountNo)] = (m.plantId, m.kind)
        if m.meterNo:
            meters[MP.norm(m.meterNo)] = (m.plantId, m.kind)
    closed = {p for (p,) in (await db.execute(select(M.EsgReportingPeriod.periodMonth).where(
        M.EsgReportingPeriod.partition == partition, M.EsgReportingPeriod.status.in_([M.PERIOD_LOCKED, M.PERIOD_RESTATED])))).all()}
    return MP.Lookups(sites, meters, closed, today)


async def published(db: AsyncSession, template_id: str) -> EsgMappingTemplateVersion | None:
    return (await db.execute(select(EsgMappingTemplateVersion).where(
        EsgMappingTemplateVersion.templateId == template_id, EsgMappingTemplateVersion.status == TPL_PUBLISHED)
        .order_by(EsgMappingTemplateVersion.version.desc()).limit(1))).scalar_one_or_none()


# ── reading a source ────────────────────────────────────────────────────────
def read_table(content: bytes, name: str) -> tuple[list[str], list[dict]]:
    """CSV or Excel bytes into a header and rows; the same reader as the legacy import."""
    from ..routers.assurance import _read_table

    try:
        return _read_table(content, name)
    except HTTPException as e:
        raise jobs.Permanent(f"{name}: {e.detail}") from e


def preview_record(file_name: str, content: bytes, spec: dict, res: dict, now: datetime) -> dict:
    """What a draft version keeps of its last preview: enough to allow publishing, never the rows themselves."""
    return {"fileName": file_name, "sha256": hashlib.sha256(content).hexdigest(), "at": now.isoformat(), "specHash": MP.spec_hash(spec),
            "ok": res["ok"], "problems": res["problems"], "summary": res["summary"]}


def json_rows(body: object) -> list[dict]:
    """A pushed body: a list of rows, or an object holding one under rows / readings / data / value."""
    if isinstance(body, dict):
        body = next((body[k] for k in ("rows", "readings", "data", "value") if isinstance(body.get(k), list)), None)
    if not isinstance(body, list) or not body or not all(isinstance(r, dict) for r in body):
        raise jobs.Permanent("The body holds no rows: send a list of objects, or an object with a 'rows' list.")
    if len(body) > 50_000:
        raise jobs.Permanent("At most 50,000 rows per push.")
    return [{str(k): v for k, v in r.items()} for r in body]


def _columns(rows: list[dict]) -> list[str]:
    return list(dict.fromkeys(k for r in rows for k in r))


def _ext(name: str | None, default: str = ".csv") -> str:
    m = re.search(r"\.[A-Za-z0-9]{1,5}$", name or "")
    return m.group(0).lower() if m else default


# ── starting a run ──────────────────────────────────────────────────────────
async def start_run(db: AsyncSession, conn: EsgConnector, trigger: str, *, now: datetime, user: User | None = None,
                    content: bytes | None = None, source_name: str | None = None, kind: str = "table",
                    idempotency_key: str | None = None) -> EsgConnectorRun:
    """Record a run and pin the template version it will use. The caller commits and then runs it."""
    version = await published(db, conn.templateId)
    if version is None:
        raise ConnectorError("The connector's mapping template has no published version yet. Preview a sample file and publish it first.")
    run = EsgConnectorRun(partition=conn.partition, connectorId=conn.id, templateVersionId=version.id, templateVersion=version.version,
                          trigger=trigger, triggeredById=user.id if user else None, idempotencyKey=idempotency_key, status=RUN_RUNNING,
                          attempt=0, sourceName=source_name, startedAt=now)
    if content is not None:
        sha, key = store_bytes(conn.partition, content, ".json" if kind == "json" else _ext(source_name))
        run.rawStorageKey, run.rawSha256 = key, sha
        run.filesJson = [{"name": source_name, "sha256": sha, "storageKey": key, "kind": kind, "bytes": len(content)}]
    db.add(run)
    await db.flush()
    return run


def payload_of(run: EsgConnectorRun) -> dict:
    return {"partition": run.partition, "connectorId": run.connectorId, "runId": run.id}


async def execute(payload: dict) -> None:
    """Run it now (or hand it to Inngest). Call after the run row is committed."""
    await jobs.emit("connector.run", payload, key=f"connector.run:{payload['runId']}")


# ── the run job ─────────────────────────────────────────────────────────────
@jobs.job("connector.run", retries=RETRIES)
async def run_job(db: AsyncSession, now: datetime, payload: dict) -> dict:
    with tenant(db, payload["partition"]):
        run = await db.get(EsgConnectorRun, payload["runId"])
        if run is None or run.status != RUN_RUNNING:
            return {"skipped": True}
        run.attempt = (run.attempt or 0) + 1
        run.error = None
        await db.commit()
        try:
            return await _process(db, now, run)
        except Exception as e:  # noqa: BLE001 - recorded on the run; retried unless permanent or the last try
            await db.rollback()
            run = await db.get(EsgConnectorRun, payload["runId"])
            final = isinstance(e, jobs.Permanent) or run.attempt >= RETRIES
            if isinstance(e, (jobs.Permanent, SourceError)):
                msg = str(e)
            else:
                log.exception("connector run %s failed", run.id)
                msg = "The run stopped because of an error on our side."
            run.error = msg
            if final:
                await _fail(db, run, msg)
            await db.commit()
            raise


async def _fail(db: AsyncSession, run: EsgConnectorRun, msg: str) -> None:
    conn = await db.get(EsgConnector, run.connectorId)
    run.status, run.finishedAt = RUN_FAILED, _now()
    conn.lastRunId, conn.lastRunAt, conn.lastRunStatus = run.id, run.finishedAt, RUN_FAILED
    conn.failures = (conn.failures or 0) + 1
    await audit(db, run.partition, None, "CONNECTOR_RUN_FAILED", "EsgConnectorRun", run.id,
                {"connector": conn.name, "attempts": run.attempt, "error": msg}, actor_label=f"Connector: {conn.name}")
    people = {u.id: u for u in await notify.people_in_role(db, run.partition, "ESG_SUSTAINABILITY_LEAD")}
    if conn.ownerId and conn.ownerId not in people:
        owner = await db.get(User, conn.ownerId)
        if owner and owner.isActive:
            people[owner.id] = owner
    title = f"{conn.name}: the run failed"
    body = f"{msg} It was tried {run.attempt} time{'s' if run.attempt != 1 else ''}. Nothing from this run was filed."
    notify.tell(db, run.partition, list(people.values()), "CONNECTOR_FAILED", title, body, f"/connectors/{conn.id}?run={run.id}")
    for u in people.values():
        if u.email:
            await notify.email(db, run.partition, u.email, "connector_failed", f"ESG portal: {title}",
                               f"{body}\n\nOpen the connector in the ESG portal to see the run and try again.",
                               ref=("EsgConnectorRun", run.id), dedupe=f"connector-failed:{run.id}:{u.id}")


async def _sources(db: AsyncSession, conn: EsgConnector, run: EsgConnectorRun) -> list[tuple[dict, list[str], list[dict]]]:
    """(file entry, columns, rows) for each file or response the run reads."""
    out = []
    if run.filesJson:
        for f in run.filesJson:
            try:
                content = read_bytes(f["storageKey"])
            except HTTPException as e:
                raise jobs.Permanent(f"The received file {f.get('name') or ''} is missing from storage.") from e
            if f.get("kind") == "json":
                try:
                    rows = json_rows(json.loads(content))
                except json.JSONDecodeError as e:
                    raise jobs.Permanent("The pushed body is not valid JSON.") from e
                out.append((f, _columns(rows), rows))
            else:
                cols, rows = read_table(content, f.get("name") or "file.csv")
                out.append((f, cols, rows))
        return out
    cfg, ref = conn.configJson or {}, conn.credentialsRef
    if conn.kind == "sftp_csv":
        seen = set()
        for (files,) in (await db.execute(select(EsgConnectorRun.filesJson).where(
                EsgConnectorRun.connectorId == conn.id, EsgConnectorRun.status.in_([RUN_DONE, RUN_PARTIAL]))
                .order_by(EsgConnectorRun.startedAt.desc()).limit(1000))).all():
            seen |= {f.get("tag") for f in files or [] if f.get("tag")}
        fetched = await asyncio.to_thread(sftp_fetch, cfg, ref, seen)
    elif conn.kind == "https_pull":
        fetched = await asyncio.to_thread(https_fetch, cfg, ref)
    elif conn.kind == "odata":
        fetched = await asyncio.to_thread(odata_fetch, cfg, ref)
    else:
        raise jobs.Permanent("This connector runs only with an uploaded or pushed file.")
    files = []
    for f in fetched:
        name = f.name.split("|", 1)[0]
        sha, key = store_bytes(conn.partition, f.content, ".json" if f.kind == "json" else _ext(name))
        entry = {"name": name, "tag": f.name if "|" in f.name else None, "sha256": sha, "storageKey": key, "kind": f.kind, "bytes": len(f.content)}
        files.append(entry)
        if f.kind == "json":
            out.append((entry, _columns(f.rows or []), f.rows or []))
        else:
            cols, rows = read_table(f.content, name)
            out.append((entry, cols, rows))
    run.filesJson = files
    if files:
        run.rawSha256 = files[0]["sha256"] if len(files) == 1 else hashlib.sha256("\n".join(x["sha256"] for x in files).encode()).hexdigest()
        run.rawStorageKey = files[0]["storageKey"] if len(files) == 1 else None
        run.sourceName = ", ".join(x["name"] for x in files)[:500]
    return out


async def _accepted_hashes(db: AsyncSession, connector_id: str, hashes: list[str]) -> set[str]:
    out: set[str] = set()
    for i in range(0, len(hashes), CHUNK):
        part = hashes[i:i + CHUNK]
        out |= {h for (h,) in (await db.execute(select(EsgConnectorRow.rowHash).where(
            EsgConnectorRow.connectorId == connector_id, EsgConnectorRow.status == ROW_ACCEPTED, EsgConnectorRow.rowHash.in_(part)))).all()}
    return out


async def _process(db: AsyncSession, now: datetime, run: EsgConnectorRun) -> dict:
    conn = await db.get(EsgConnector, run.connectorId)
    version = await db.get(EsgMappingTemplateVersion, run.templateVersionId)
    flags = await load_flags(db, run.partition)
    if not flags.get("ff_connectors"):
        raise jobs.Permanent("Connectors are switched off for this company.")
    lk = await lookups(db, run.partition, today_ist(now))
    sources = await _sources(db, conn, run)
    spec = version.specJson
    for f, cols, _rows in sources:
        problems = MP.check(spec, cols)
        if problems:
            raise jobs.Permanent(f"{f.get('name') or 'The file'} does not fit {version_label(conn, version)}: {' '.join(problems)}")
    counts: Counter = Counter()
    reasons: Counter = Counter()
    row_no = 0
    for f, _cols, rows in sources:
        hashes = [MP.row_hash(r) for r in rows]
        before = await _accepted_hashes(db, conn.id, hashes)
        here: set[str] = set()
        f["rows"] = len(rows)
        for raw, h in zip(rows, hashes):
            row_no += 1
            m = MP.map_row(raw, spec, lk)
            status_ = m.status
            if status_ == ROW_ACCEPTED and (h in before or h in here):
                status_ = ROW_DUPLICATE
            if status_ == ROW_ACCEPTED:
                here.add(h)
            counts[status_] += 1
            for e in m.errors:
                reasons[e["code"]] += 1
            db.add(EsgConnectorRow(partition=run.partition, connectorId=conn.id, runId=run.id, rowNo=row_no, rowHash=h, status=status_,
                                   rawJson=raw, errorsJson=m.errors or ([{"field": None, "code": "NOTE", "message": m.note}] if m.note else None),
                                   plantId=m.plantId, metricCode=m.metricCode, periodMonth=m.month, observedOn=m.observedOn,
                                   value=m.value, unit=m.unit, sourceValue=m.sourceValue,
                                   sourceUnit=m.sourceUnit))
    run.filesJson = [dict(f) for f, _c, _r in sources] or run.filesJson  # a new list, so the JSON column is saved
    run.rowsRead = row_no
    run.rowsAccepted, run.rowsRejected = counts[ROW_ACCEPTED], counts[ROW_REJECTED]
    run.rowsDuplicate, run.rowsSkipped = counts[ROW_DUPLICATE], counts[ROW_SKIPPED]
    run.reasonsJson = dict(reasons)
    await db.flush()
    run.filedJson = await file_groups(db, conn, version, now, lk, run, flags)
    run.status = RUN_PARTIAL if run.rowsRejected else RUN_DONE
    run.finishedAt = _now()
    if not sources:
        run.sourceName = run.sourceName or "No new files"
    conn.lastRunId, conn.lastRunAt, conn.lastRunStatus, conn.failures = run.id, run.finishedAt, run.status, 0
    actor = await db.get(User, run.triggeredById) if run.triggeredById else None
    summary = summary_of(run)
    await audit(db, run.partition, actor, "CONNECTOR_RUN", "EsgConnectorRun", run.id,
                {"connector": conn.name, "trigger": run.trigger, "template": version_label(conn, version), "rawSha256": run.rawSha256, **summary},
                actor_label=None if actor else f"Connector: {conn.name}")
    if run.rowsRejected and conn.ownerId:
        owner = await db.get(User, conn.ownerId)
        if owner:
            notify.tell(db, run.partition, [owner], "CONNECTOR_REJECTED", f"{conn.name}: {run.rowsRejected} row{'s' if run.rowsRejected != 1 else ''} rejected",
                        "Download the rejected rows, fix them in the source and send them again.", f"/connectors/{conn.id}?run={run.id}")
    return summary


def version_label(conn: EsgConnector, version: EsgMappingTemplateVersion) -> str:
    return f"template version {version.version}"


def summary_of(run: EsgConnectorRun) -> dict:
    filed = run.filedJson or []
    c = Counter(x["outcome"] for x in filed)
    return {"rowsRead": run.rowsRead, "rowsAccepted": run.rowsAccepted, "rowsRejected": run.rowsRejected, "rowsDuplicate": run.rowsDuplicate,
            "rowsSkipped": run.rowsSkipped, "reasons": run.reasonsJson or {}, "entries": dict(c)}


# ── filing totals ───────────────────────────────────────────────────────────
OUTCOMES = ("submitted", "updated", "unchanged", "held", "rejected", "returned")


async def _sibling_checker(db: AsyncSession, partition: str, plant_id: str) -> str | None:
    return (await db.execute(select(M.EsgDataTask.checkerId).where(
        M.EsgDataTask.partition == partition, M.EsgDataTask.plantId == plant_id, M.EsgDataTask.checkerId.is_not(None))
        .order_by(M.EsgDataTask.periodMonth.desc()).limit(1))).scalar_one_or_none()


async def _period(db: AsyncSession, partition: str, month: date) -> M.EsgReportingPeriod:
    p = (await db.execute(select(M.EsgReportingPeriod).where(M.EsgReportingPeriod.partition == partition,
                                                             M.EsgReportingPeriod.periodMonth == month))).scalar_one_or_none()
    if p is None:
        p = M.EsgReportingPeriod(partition=partition, fy=fy_of(month), periodMonth=month, status=M.PERIOD_OPEN)
        db.add(p)
        await db.flush()
    return p


def _same(a: float | None, b: float) -> bool:
    return a is not None and abs(a - b) <= 1e-9 * max(1.0, abs(b))


async def _reject(db: AsyncSession, rows: list[EsgConnectorRow], code: str, message: str, runs: dict[str, EsgConnectorRun]) -> None:
    """Rows accepted when read, refused when filed: move them, and their runs' counts, to rejected."""
    for r in rows:
        r.status, r.errorsJson = ROW_REJECTED, [{"field": "entry", "code": code, "message": message}]
        run = runs.get(r.runId) or await db.get(EsgConnectorRun, r.runId)
        runs[r.runId] = run
        run.rowsAccepted = max(0, (run.rowsAccepted or 0) - 1)
        run.rowsRejected = (run.rowsRejected or 0) + 1
        run.reasonsJson = {**(run.reasonsJson or {}), code: (run.reasonsJson or {}).get(code, 0) + 1}
        if run.status == RUN_DONE:
            run.status = RUN_PARTIAL


async def _evidence(db: AsyncSession, conn: EsgConnector, site_code: str, metric: str, month: date, rows: list[EsgConnectorRow],
                    starts: dict[str, datetime], now: datetime) -> M.EsgEvidence:
    """The source rows behind one entry, as a CSV the reviewer can open. Only this site's rows: a
    reviewer of one site never sees another site's lines from the same file."""
    cols = list(dict.fromkeys(k for r in rows for k in (r.rawJson or {})))
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["Run started", "Row", *cols, f"Value ({METRIC_BY_CODE[metric]['unit']})"])
    for r in sorted(rows, key=lambda r: (starts.get(r.runId) or now, r.rowNo)):
        when = (starts.get(r.runId) or now).astimezone(IST).strftime("%d-%b-%Y %H:%M")
        w.writerow([when, r.rowNo, *[(r.rawJson or {}).get(c, "") for c in cols], r.value])
    content = buf.getvalue().encode("utf-8")
    sha = hashlib.sha256(content).hexdigest()
    ev = (await db.execute(select(M.EsgEvidence).where(M.EsgEvidence.partition == conn.partition, M.EsgEvidence.sha256 == sha,
                                                       M.EsgEvidence.deletedAt.is_(None)).limit(1))).scalar_one_or_none()
    if ev:
        return ev
    _, key = store_bytes(conn.partition, content, ".csv")
    slug = re.sub(r"[^a-z0-9]+", "-", conn.name.lower()).strip("-")[:40] or "connector"
    plant = next((r.plantId for r in rows if r.plantId), None)
    ev = M.EsgEvidence(partition=conn.partition, plantId=plant, storageKey=key, sha256=sha, sizeBytes=len(content), mimeType="text/csv",
                       originalName=f"{slug}-{site_code}-{metric.lower()}-{month:%Y-%m}.csv", captureMethod="CONNECTOR",
                       capturedById=maker_id(conn.id), capturedAt=now)
    db.add(ev)
    await db.flush()
    return ev


async def file_groups(db: AsyncSession, conn: EsgConnector, version: EsgMappingTemplateVersion, now: datetime, lk: MP.Lookups,
                      run: EsgConnectorRun | None, flags: dict) -> list[dict]:
    """File every site/metric/period the connector holds unfiled rows for, whose period has ended."""
    pending = (await db.execute(select(EsgConnectorRow.plantId, EsgConnectorRow.metricCode, EsgConnectorRow.periodMonth).where(
        EsgConnectorRow.connectorId == conn.id, EsgConnectorRow.status == ROW_ACCEPTED, EsgConnectorRow.filed.is_(False)).distinct())).all()
    if not pending:
        return []
    tpl = await db.get(EsgMappingTemplate, conn.templateId)
    origin = ORIGIN.get(tpl.family if tpl else "", "connector")
    source_type = SOURCE_TYPE.get(tpl.family if tpl else "", "CONNECTOR")
    maker = maker_id(conn.id)
    runs: dict[str, EsgConnectorRun] = {run.id: run} if run else {}
    out = []
    for plant_id, metric, month in sorted(pending, key=lambda k: (k[2], k[0] or "", k[1] or "")):
        meta = METRIC_BY_CODE[metric]
        site = lk.sites.get(plant_id) or {"code": "?", "name": "?"}
        label = MP.period_label(metric, month)
        base = {"siteCode": site["code"], "metricCode": metric, "metricName": meta["name"], "month": month.isoformat(), "period": label,
                "unit": meta["unit"]}
        rows = list((await db.execute(select(EsgConnectorRow).where(
            EsgConnectorRow.connectorId == conn.id, EsgConnectorRow.status == ROW_ACCEPTED, EsgConnectorRow.plantId == plant_id,
            EsgConnectorRow.metricCode == metric, EsgConnectorRow.periodMonth == month))).scalars())
        new = [r for r in rows if not r.filed]
        if MP.period_end(month) >= lk.today:
            out.append({**base, "outcome": "held", "rows": len(new),
                        "message": f"{label} has not ended yet; its rows are held and filed after it ends."})
            continue
        for rid in {r.runId for r in rows} - set(runs):
            runs[rid] = await db.get(EsgConnectorRun, rid)
        starts = {rid: r.startedAt for rid, r in runs.items() if r}
        # "last" means the latest date; between rows of one date, the one read last
        value = MP.aggregate(MP.how_for(version.specJson, metric), [(r.observedOn, (starts[r.runId], r.rowNo), r.value) for r in rows])
        base |= {"value": value, "rows": len(rows), "newRows": len(new)}
        period = await _period(db, conn.partition, month)
        if period.status in (M.PERIOD_LOCKED, M.PERIOD_RESTATED):
            msg = f"{label} is locked; locked periods change only through a restatement."
            await _reject(db, new, "PERIOD_CLOSED", msg, runs)
            out.append({**base, "outcome": "rejected", "code": "PERIOD_CLOSED", "message": msg})
            continue
        task = (await db.execute(select(M.EsgDataTask).where(M.EsgDataTask.partition == conn.partition, M.EsgDataTask.plantId == plant_id,
                                                            M.EsgDataTask.periodMonth == month, M.EsgDataTask.metricCode == metric))).scalar_one_or_none()
        rec = await db.get(M.EsgActivityRecord, task.currentRecordId) if task and task.currentRecordId else None
        same = rec is not None and _same(rec.normalisedValue, value)
        if task and task.status == M.TASK_APPROVED:
            if same:
                for r in new:
                    r.filed, r.recordId = True, rec.id
                out.append({**base, "outcome": "unchanged", "taskId": task.id, "recordId": rec.id,
                            "message": "Already approved with the same value."})
            else:
                msg = (f"{site['code']} {meta['name']} for {label} is already approved at {num(rec.normalisedValue if rec else 0, 3)} {meta['unit']}; "
                       f"the source now totals {num(value, 3)}. Ask a reviewer to correct it.")
                await _reject(db, new, "ALREADY_APPROVED", msg, runs)
                out.append({**base, "outcome": "rejected", "code": "ALREADY_APPROVED", "taskId": task.id, "message": msg})
            continue
        if task and task.status in (M.TASK_SUBMITTED, M.TASK_RETURNED) and rec is not None and rec.makerId != maker:
            person = await db.get(User, rec.makerId)
            who = person.name if person else "someone else"
            msg = f"{site['code']} {meta['name']} for {label} was entered by {who}; a connector does not overwrite a person's entry."
            await _reject(db, new, "ENTERED_BY_PERSON", msg, runs)
            out.append({**base, "outcome": "rejected", "code": "ENTERED_BY_PERSON", "taskId": task.id, "message": msg})
            continue
        if task and rec is not None and rec.makerId == maker and same and task.status in (M.TASK_SUBMITTED, M.TASK_RETURNED):
            for r in new:
                r.filed, r.recordId = True, rec.id
            returned = task.status == M.TASK_RETURNED
            out.append({**base, "outcome": "returned" if returned else "unchanged", "taskId": task.id, "recordId": rec.id,
                        "message": "Returned by the reviewer; the source still gives the same total, so it was not sent again."
                        if returned else "Already submitted with the same value."})
            continue
        # file it
        if task is None:
            task = M.EsgDataTask(partition=conn.partition, plantId=plant_id, periodId=period.id, periodMonth=month, metricCode=metric,
                                 assigneeId=None, checkerId=await _sibling_checker(db, conn.partition, plant_id),
                                 dueDate=MP.period_end(month) + timedelta(days=7), status=M.TASK_OPEN)
            db.add(task)
            await db.flush()
        ev = await _evidence(db, conn, site["code"], metric, month, rows, starts, now)
        how = MP.how_for(version.specJson, metric)
        n_runs = len({r.runId for r in rows})
        comment = (f"From {conn.name}: {'total' if how == 'sum' else 'average' if how == 'avg' else 'latest value'} of {len(rows)} source "
                   f"row{'s' if len(rows) != 1 else ''}" + (f" across {n_runs} runs" if n_runs > 1 else "") + ".")
        ts = _now()
        new_rec = M.EsgActivityRecord(
            partition=conn.partition, plantId=plant_id, periodId=period.id, periodMonth=month, metricCode=metric,
            value=value, unit=meta["unit"], normalisedValue=value, normalisedUnit=meta["unit"],
            conversionNote=_conversion_note(rows, meta["unit"]), sourceType=source_type,
            sourceRef=f"connector-run:{run.id if run else rows[-1].runId}", makerId=maker, status=M.REC_SUBMITTED, aiAssisted=False,
            evidenceIds=[ev.id], comment=comment, taskId=task.id, version=(rec.version + 1) if rec else 1, supersedesId=rec.id if rec else None,
            isCurrent=True, createdAt=ts, submittedAt=ts, origin=origin, extractionConfidence=None,
            rawPayloadHash=(run.rawSha256 if run else None) or (runs.get(rows[-1].runId).rawSha256 if runs.get(rows[-1].runId) else None),
            ingestedById=(run.triggeredById if run and run.triggeredById else maker), ingestedAt=ts)
        if rec is not None:
            rec.isCurrent = False
            if rec.status in (M.REC_RETURNED, M.REC_SUBMITTED):
                rec.status = M.REC_SUPERSEDED
        db.add(new_rec)
        await db.flush()
        db.add(M.EsgEvidenceLink(evidenceId=ev.id, recordId=new_rec.id))
        updated = rec is not None
        task.status, task.currentRecordId, task.draftValue, task.draftUnit = M.TASK_SUBMITTED, new_rec.id, value, meta["unit"]
        await db.flush()
        for r in rows:
            r.filed, r.recordId = True, new_rec.id
        found = await quality.score_record(db, conn.partition, new_rec) if flags.get("ff_anomaly") else []
        await audit(db, conn.partition, None, "RECORD_SUBMIT", "EsgActivityRecord", new_rec.id,
                    {"taskId": task.id, "value": value, "unit": meta["unit"], "origin": origin, "connectorId": conn.id,
                     "runId": run.id if run else None, "rows": len(rows), "flags": [x.rule for x in found]},
                    actor_label=f"Connector: {conn.name}")
        out.append({**base, "outcome": "updated" if updated else "submitted", "taskId": task.id, "recordId": new_rec.id,
                    "flags": [x.rule for x in found],
                    "message": "Total changed: sent for review again." if updated else "Submitted for review."})
    await db.flush()
    return out


def _conversion_note(rows: list[EsgConnectorRow], unit: str) -> str | None:
    """How the source units became the metric's unit, when any row needed converting."""
    conv = Counter(r.sourceUnit for r in rows if r.sourceUnit and r.sourceUnit != unit)
    if not conv:
        return None
    return "Converted to " + unit + " from " + ", ".join(f"{u} ({n} row{'s' if n != 1 else ''})" for u, n in conv.most_common()) + "."


# ── schedules ───────────────────────────────────────────────────────────────
@jobs.job("connectors.tick", cron="*/5 * * * *", retries=1)
async def tick(db: AsyncSession, now: datetime, payload: dict) -> dict:
    """Start every active pull connector whose schedule has come round since its last start."""
    conns = (await db.execute(select(EsgConnector).where(EsgConnector.status == CONN_ACTIVE, EsgConnector.kind.in_(PULL_KINDS),
                                                         EsgConnector.schedule.is_not(None)))).scalars().all()
    started, skipped = [], []
    for c in conns:
        due = jobs.last_due(c.schedule, now, look_back=timedelta(days=1))
        if due is None or (c.lastScheduledAt and due <= c.lastScheduledAt):
            continue
        with tenant(db, c.partition):
            if not (await load_flags(db, c.partition)).get("ff_connectors"):
                continue
            c.lastScheduledAt = due
            try:
                run = await start_run(db, c, "SCHEDULE", now=now)
            except ConnectorError as e:
                skipped.append({"connectorId": c.id, "reason": str(e)})
                continue
            started.append(payload_of(run))
    await db.commit()
    for p in started:
        await execute(p)
    return {"started": len(started), "skipped": skipped}


@jobs.job("connectors.settle", cron="20 2 * * *", retries=2)
async def settle(db: AsyncSession, now: datetime, payload: dict) -> dict:
    """File the held rows of every connector whose period has now ended."""
    ids = [c for (c,) in (await db.execute(select(EsgConnectorRow.connectorId).where(
        EsgConnectorRow.status == ROW_ACCEPTED, EsgConnectorRow.filed.is_(False)).distinct())).all()]
    if payload.get("connectorId"):
        ids = [i for i in ids if i == payload["connectorId"]]
    done = []
    for cid in ids:
        conn = await db.get(EsgConnector, cid)
        if conn is None:
            continue
        with tenant(db, conn.partition):
            res = await settle_one(db, conn, now)
            if res:
                done.append(res)
    return {"settled": done}


async def settle_one(db: AsyncSession, conn: EsgConnector, now: datetime) -> dict | None:
    flags = await load_flags(db, conn.partition)
    if not flags.get("ff_connectors"):
        return None
    lk = await lookups(db, conn.partition, today_ist(now))
    due = [m for (m,) in (await db.execute(select(EsgConnectorRow.periodMonth).where(
        EsgConnectorRow.connectorId == conn.id, EsgConnectorRow.status == ROW_ACCEPTED, EsgConnectorRow.filed.is_(False)).distinct())).all()
        if m and MP.period_end(m) < lk.today]
    version = await published(db, conn.templateId)
    if not due or version is None:
        return None
    run = EsgConnectorRun(partition=conn.partition, connectorId=conn.id, templateVersionId=version.id, templateVersion=version.version,
                          trigger="SETTLE", status=RUN_RUNNING, attempt=1, sourceName="Held rows whose period has ended", startedAt=now)
    db.add(run)
    await db.flush()
    run.filedJson = [x for x in await file_groups(db, conn, version, now, lk, run, flags) if x["outcome"] != "held"]
    run.status, run.finishedAt = RUN_DONE, _now()
    conn.lastRunId, conn.lastRunAt, conn.lastRunStatus = run.id, run.finishedAt, run.status
    await audit(db, conn.partition, None, "CONNECTOR_RUN", "EsgConnectorRun", run.id,
                {"connector": conn.name, "trigger": "SETTLE", **summary_of(run)}, actor_label=f"Connector: {conn.name}")
    return {"connectorId": conn.id, "runId": run.id, "entries": summary_of(run)["entries"]}


# ── the rejected rows ───────────────────────────────────────────────────────
async def rejected_csv(db: AsyncSession, run: EsgConnectorRun) -> bytes:
    rows = (await db.execute(select(EsgConnectorRow).where(EsgConnectorRow.runId == run.id, EsgConnectorRow.status == ROW_REJECTED)
                             .order_by(EsgConnectorRow.rowNo))).scalars().all()
    return rows_csv(rows)


def rows_csv(rows: list[EsgConnectorRow]) -> bytes:
    """The rows as they came in, with a last column saying why each was turned away."""
    cols = list(dict.fromkeys(k for r in rows for k in (r.rawJson or {})))
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["Row", *cols, "Rejected because"])
    for r in rows:
        why = " ".join(e["message"] for e in r.errorsJson or [] if e.get("message"))
        w.writerow([r.rowNo, *[(r.rawJson or {}).get(c, "") for c in cols], why])
    return ("﻿" + buf.getvalue()).encode("utf-8")  # BOM, so Excel reads ₹ and Indian scripts right


def run_out(run: EsgConnectorRun, names: dict | None = None) -> dict:
    return {"id": run.id, "trigger": run.trigger, "status": run.status, "attempt": run.attempt, "templateVersion": run.templateVersion,
            "sourceName": run.sourceName, "rawSha256": run.rawSha256, "files": [{k: f.get(k) for k in ("name", "sha256", "rows", "bytes")}
                                                                                  for f in run.filesJson or []],
            "rowsRead": run.rowsRead, "rowsAccepted": run.rowsAccepted, "rowsRejected": run.rowsRejected, "rowsDuplicate": run.rowsDuplicate,
            "rowsSkipped": run.rowsSkipped, "reasons": run.reasonsJson or {}, "filed": run.filedJson or [], "error": run.error,
            "entries": summary_of(run)["entries"], "triggeredBy": (names or {}).get(run.triggeredById),
            "startedAt": run.startedAt.isoformat() if run.startedAt else None, "finishedAt": run.finishedAt.isoformat() if run.finishedAt else None}


async def provenance(db: AsyncSession, record: M.EsgActivityRecord) -> dict | None:
    """Where a connector's entry came from, for the reviewer: the connector, the run and how many source rows it totals."""
    ref = record.sourceRef or ""
    if not ref.startswith("connector-run:"):
        return None
    run = await db.get(EsgConnectorRun, ref.split(":", 1)[1])
    conn = await db.get(EsgConnector, run.connectorId) if run else None
    if run is None or conn is None or run.partition != record.partition:
        return None
    rows = (await db.execute(select(func.count()).select_from(EsgConnectorRow).where(EsgConnectorRow.recordId == record.id))).scalar_one()
    return {"connectorId": conn.id, "connectorName": conn.name, "kind": conn.kind, "runId": run.id, "trigger": run.trigger,
            "sourceName": run.sourceName, "templateVersion": run.templateVersion, "rows": rows, "rawPayloadHash": record.rawPayloadHash,
            "startedAt": run.startedAt.isoformat() if run.startedAt else None}


async def held_rows(db: AsyncSession, connector_id: str) -> int:
    return (await db.execute(select(func.count()).select_from(EsgConnectorRow).where(
        EsgConnectorRow.connectorId == connector_id, EsgConnectorRow.status == ROW_ACCEPTED, EsgConnectorRow.filed.is_(False)))).scalar_one()

