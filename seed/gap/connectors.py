"""Connectors (WS2B).

1. Every pre-built mapping template, copied for the company and published after a
   preview of sample rows. The ERP plant codes 1000–1102 are placeholders:
   TODO for the business team, replace them with the company's own ERP plant codes
   (a new template version, previewed and published).
2. Three connectors: ERP fuel receipts over SFTP (the host is a placeholder, so
   nothing is fetched until it is set and ``ESG_CONN_ERP_SFTP_*`` is in the secret
   store), a meter gateway webhook (signed with ``ESG_CONN_BMS_HMAC_HMAC``) and the
   HRMS workbook, uploaded each month.
3. One run: the current month's fuel receipts, uploaded to the ERP connector. Three sites
   are filed as submitted entries for the review queue; a receipt in gallons and
   one from an unknown plant are rejected; a petrol receipt is skipped.

Safe to run again: templates and connectors are matched by name, the run by the
file's SHA-256.
"""

from __future__ import annotations

import hashlib
import secrets
from datetime import date, datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.esg import models as M
from app.esg.access import audit
from app.esg.connectors import mapping as MP
from app.esg.connectors import service as S
from app.esg.connectors.library import LIBRARY, sample_rows, to_csv
from app.esg.models_connectors import (CONN_ACTIVE, TPL_DRAFT, TPL_PUBLISHED, TPL_RETIRED, EsgConnector, EsgConnectorRun, EsgMappingTemplate,
                                       EsgMappingTemplateVersion)
from app.models.plant import Plant
from app.models.user import User
from seed import clock
from seed.tenants import Tenant

SAMPLE_MONTH = clock.shift(date(2026, 6, 1))  # the current month: the ERP posts receipts as they arrive
DEMO_FILE = f"GRN_{SAMPLE_MONTH:%Y-%m}.csv"
PLACEHOLDER_NOTE = "ERP plant codes 1000–1102 map to the company's sites. Check them against the ERP's plant list when the connector goes live."


def _day(day: int) -> int:
    """A posting day of the sample month that is not after the seed's as-of day."""
    today = clock.as_of()
    if (SAMPLE_MONTH.year, SAMPLE_MONTH.month) != (today.year, today.month):
        return day
    return max(1, round(day * (today.day - 1) / 28))
LIBRARY_UPDATE = "Pre-built template updated: BRSR social measures"


def erp_plants(t: Tenant) -> dict[str, str]:
    """Placeholder ERP plant code -> portal site code."""
    out = {}
    for s in t.sites:
        slot = s["code"]
        code = {"CO": "1000", "WH1": "1101", "WH2": "1102"}.get(slot) or (f"10{int(slot[1:]):02d}" if slot[1:].isdigit() else None)
        if code:
            out[code] = t.code(slot)
    return out


def _spec(t: Tenant, key: str) -> dict:
    spec = MP.normalise(LIBRARY[key]["spec"])
    if key == "erp_fuel_grn":
        spec["site"]["map"] = erp_plants(t)
    return spec


def _samples(t: Tenant, key: str) -> list[dict]:
    plants = erp_plants(t)
    if key == "erp_fuel_grn":
        return sample_rows(key, [p for p, c in plants.items() if not c.endswith(("-CO", "-WH1", "-WH2"))], SAMPLE_MONTH)
    if key == "meter_interval":
        return [{**r, "meter": "BM7731042"} for r in sample_rows(key, [], SAMPLE_MONTH)]  # Unit 08's HT meter (seed.gap.intake)
    return sample_rows(key, [t.code("S01")], SAMPLE_MONTH)


async def _templates(db: AsyncSession, t: Tenant, admin: User, lk: MP.Lookups, now: datetime) -> dict[str, EsgMappingTemplate]:
    out = {}
    for key, lib in LIBRARY.items():
        tpl = (await db.execute(select(EsgMappingTemplate).where(EsgMappingTemplate.partition == t.partition,
                                                                 EsgMappingTemplate.libraryKey == key))).scalars().first()
        if tpl is None:
            tpl = EsgMappingTemplate(partition=t.partition, name=lib["name"], family=lib["family"], libraryKey=key,
                                     description=lib["description"], createdById=admin.id)
            db.add(tpl)
            await db.flush()
        out[key] = tpl
        pub = await S.published(db, tpl.id)
        # the library moved on (WS6 added the HRMS social measures): a version the seed published is followed by the new one;
        # a version the company made itself is left as it is
        if pub is not None and (pub.note not in (PLACEHOLDER_NOTE, "As pre-built", LIBRARY_UPDATE) or pub.specJson == _spec(t, key)):
            continue
        v = (await db.execute(select(EsgMappingTemplateVersion).where(EsgMappingTemplateVersion.templateId == tpl.id)
                              .order_by(EsgMappingTemplateVersion.version.desc()).limit(1))).scalar_one_or_none()
        if v is None or v.status != TPL_DRAFT:
            v = EsgMappingTemplateVersion(partition=t.partition, templateId=tpl.id, version=(v.version + 1) if v else 1, status=TPL_DRAFT,
                                          specJson=_spec(t, key), createdById=admin.id, createdAt=now,
                                          note=LIBRARY_UPDATE if pub is not None else PLACEHOLDER_NOTE if key == "erp_fuel_grn" else "As pre-built")
            db.add(v)
            await db.flush()
        rows = _samples(t, key)
        cols = list(dict.fromkeys(k for r in rows for k in r))
        res = MP.preview(cols, rows, v.specJson, lk)
        v.previewJson = S.preview_record(f"{key}-sample.csv", to_csv(rows), v.specJson, res, now)
        if not res["ok"] or not res["summary"]["accepted"]:
            print(f"  {key}: sample rows not accepted, left as a draft: {res['problems'] or res['summary']['reasons']}")
            continue
        if pub is not None:
            pub.status = TPL_RETIRED
        v.status, v.publishedById, v.publishedAt = TPL_PUBLISHED, admin.id, now
        await audit(db, t.partition, admin, "TEMPLATE_PUBLISH", "EsgMappingTemplateVersion", v.id,
                    {"template": tpl.name, "version": v.version, "preview": res["summary"], "seed": True,
                     **({"replaces": pub.version, "note": v.note} if pub is not None else {})})
    return out


async def _connector(db: AsyncSession, t: Tenant, name: str, kind: str, tpl: EsgMappingTemplate, owner: User, admin: User,
                     **kw) -> EsgConnector:
    c = (await db.execute(select(EsgConnector).where(EsgConnector.partition == t.partition, EsgConnector.name == name))).scalar_one_or_none()
    if c is None:
        c = EsgConnector(partition=t.partition, name=name, kind=kind, status=CONN_ACTIVE, templateId=tpl.id, ownerId=owner.id,
                         createdById=admin.id, hookId=secrets.token_urlsafe(18) if kind == "webhook_push" else None, **kw)
        db.add(c)
        await db.flush()
        await audit(db, t.partition, admin, "CONNECTOR_CREATE", "EsgConnector", c.id,
                    {"name": name, "kind": kind, "templateId": tpl.id, "schedule": c.schedule, "credentialsRef": c.credentialsRef, "seed": True})
    return c


async def _last_diesel(db: AsyncSession, t: Tenant, site_code: str) -> float | None:
    """The site's latest approved diesel, so the demo month looks like its others."""
    row = (await db.execute(
        select(M.EsgActivityRecord.value).join(M.EsgDataTask, M.EsgDataTask.id == M.EsgActivityRecord.taskId)
        .join(Plant, Plant.id == M.EsgDataTask.plantId)
        .where(M.EsgDataTask.partition == t.partition, M.EsgDataTask.metricCode == "DG_DIESEL_L", Plant.code == site_code,
               M.EsgActivityRecord.status == "APPROVED", M.EsgActivityRecord.isCurrent.is_(True), M.EsgDataTask.periodMonth < SAMPLE_MONTH)
        .order_by(M.EsgDataTask.periodMonth.desc()).limit(1))).scalar_one_or_none()
    return float(row) if row else None


async def demo_file(db: AsyncSession, t: Tenant) -> bytes | None:
    plants = {c: p for p, c in erp_plants(t).items()}
    rows, n = [], 0

    def add(slot: str | None, day: int, material: str, qty: str, uom: str, plant: str | None = None):
        nonlocal n
        n += 1
        rows.append({"GRN No": f"5000{6100 + n}", "Plant": plant or plants[t.code(slot)], "Posting Date": f"{_day(day):02d}.{SAMPLE_MONTH:%m.%Y}",
                     "Material": material, "Quantity": qty, "UoM": uom, "Vendor": "SAMPLE FUELS PVT LTD"})

    for slot, split in (("S03", (0.52, 0.49)), ("S09", (0.47, 0.545)), ("S04", (1.008,))):
        last = await _last_diesel(db, t, t.code(slot))
        if last is None:
            return None
        for i, share in enumerate(split):
            q = round(last * share)
            if len(split) == 1:  # one tanker, invoiced in kilolitres: the template converts it
                add(slot, 9, "HSD", f"{q / 1000:.3f}", "KL")
            else:
                add(slot, 4 + 14 * i, "High Speed Diesel" if i else "HSD", f"{q:,}", "LTR")
    add("S03", 11, "Petrol", "60", "LTR")  # pool vehicles: not tracked, skipped
    add("S09", 23, "HSD", "420", "GAL")  # a unit the template does not know: rejected
    add(None, 25, "HSD", "1,250", "LTR", plant="1099")  # not one of the company's plants: rejected
    return to_csv(rows)


async def seed(db: AsyncSession, t: Tenant) -> str:
    now = datetime.now(timezone.utc)
    admin = (await db.execute(select(User).where(User.email == t.email("esg.admin")))).scalar_one_or_none()
    lead = (await db.execute(select(User).where(User.email == t.email("sustainability.lead")))).scalar_one_or_none()
    hr = (await db.execute(select(User).where(User.email == t.email("hr.owner")))).scalar_one_or_none()
    if not (admin and lead and hr):
        return "demo users missing"
    lk = await S.lookups(db, t.partition, S.today_ist(now))
    tpls = await _templates(db, t, admin, lk, now)
    erp = await _connector(db, t, "ERP fuel receipts (SFTP)", "sftp_csv", tpls["erp_fuel_grn"], lead, admin,
                           configJson={"host": "sftp.erp.example.invalid", "port": 22, "path": "/outbound/esg/fuel", "pattern": "GRN_*.csv"},
                           credentialsRef="ERP_SFTP", schedule="30 6 * * *")
    await _connector(db, t, "Meter gateway (Unit 08 BMS)", "webhook_push", tpls["meter_interval"], lead, admin, credentialsRef="BMS_HMAC")
    await _connector(db, t, "HRMS workforce workbook", "excel_template", tpls["hrms_workforce"], hr, admin)
    await db.commit()

    content = await demo_file(db, t)
    if content is None:
        return f"templates and connectors; no approved diesel to base the {SAMPLE_MONTH:%B} file on"
    sha = hashlib.sha256(content).hexdigest()
    seen = (await db.execute(select(EsgConnectorRun).where(EsgConnectorRun.connectorId == erp.id, EsgConnectorRun.rawSha256 == sha))).scalars().first()
    if seen is not None:
        return f"{len(tpls)} templates, 3 connectors; {SAMPLE_MONTH:%B} file already run ({seen.status})"
    run = await S.start_run(db, erp, "UPLOAD", now=now, user=lead, content=content, source_name=DEMO_FILE, kind="table")
    payload = S.payload_of(run)
    await db.commit()
    await S.execute(payload)
    run = await db.get(EsgConnectorRun, payload["runId"])
    await db.refresh(run)
    return (f"{len(tpls)} templates, 3 connectors; {SAMPLE_MONTH:%B} file: {run.rowsAccepted} accepted, {run.rowsRejected} rejected, "
            f"{run.rowsSkipped} skipped -> {run.status}")
