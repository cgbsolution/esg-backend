"""Anomaly checks in the review queue.

The demo data already carries the cases a reviewer must not miss, in the month
under review: grid electricity keyed in MWh as kWh at one site (382.4 kWh, next
to lakhs of kWh at the others), a 10× spike at another, and 0 DG run-hours where
diesel was burnt. This step

1. attaches a register extract to the later month's waiting values that need
   evidence, as the entry screen would have required (synthetic PDFs, generated
   here, no real customer documents);
2. scores every value waiting for review;
3. re-runs the data-quality checks, so the entry-level issues they used to raise
   close as moved to the queue.

Safe to run again: files are content-addressed and nothing approved is touched.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.esg import models as M
from app.esg.catalog import METRIC_BY_CODE
from app.esg.common import site_map, store_bytes
from app.esg.dq import run_dq
from app.esg.formatting import month, num
from app.esg.models_quality import AN_OPEN, EsgEntryAnomaly
from app.esg.quality import service as quality
from seed import clock
from seed.esg_demo.documents import FOOTER
from seed.tenants import Tenant


def register_pdf(company: str, site_code: str, metric: str, m: date, value: float, unit: str) -> bytes:
    from fpdf import FPDF

    pdf = FPDF(format="A4")
    pdf.set_creation_date(_made(m))
    pdf.add_page()
    pdf.set_font("Helvetica", "B", 14)
    pdf.cell(0, 10, "METER REGISTER EXTRACT", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", "", 10)
    pdf.cell(0, 6, f"Monthly reading signed by the site engineer, {_made(m):%d %b %Y}", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(4)
    pdf.set_font("Helvetica", "", 12)
    for k, v in (("Company", company), ("Site", site_code), ("Measure", metric), ("Period", month(m)),
                 ("Reading", f"{num(value, 2)} {unit}")):
        pdf.cell(55, 9, k + ":", border=1)
        pdf.cell(0, 9, v.encode("latin-1", "replace").decode("latin-1"), border=1, new_x="LMARGIN", new_y="NEXT")
    pdf.ln(8)
    pdf.set_font("Helvetica", "I", 7)
    pdf.multi_cell(0, 3.5, FOOTER)
    return bytes(pdf.output())


def _made(m: date) -> datetime:
    """The register is read on the 3rd of the next month (never after the seed's as-of day)."""
    d = date(m.year + (m.month == 12), m.month % 12 + 1, 3)
    return datetime.combine(min(d, clock.as_of()), time(10, 30), tzinfo=UTC)


async def _attach_evidence(db: AsyncSession, t: Tenant, months: list[date]) -> int:
    later = [m for m in months if m > clock.review_month()]  # the month under review keeps its seeded defects exactly as they are
    if not later:
        return 0
    sites = await site_map(db, t.partition)
    recs = (await db.execute(select(M.EsgActivityRecord).where(
        M.EsgActivityRecord.partition == t.partition, M.EsgActivityRecord.isCurrent.is_(True),
        M.EsgActivityRecord.status == M.REC_SUBMITTED, M.EsgActivityRecord.periodMonth.in_(later),
        M.EsgActivityRecord.origin == "manual"))).scalars().all()
    n = 0
    for r in recs:
        meta = METRIC_BY_CODE.get(r.metricCode, {})
        if not meta.get("evidenceRequired") or r.evidenceIds:
            continue
        code = sites.get(r.plantId, {}).get("code", "")
        content = register_pdf(t.companyName, code, meta.get("name", r.metricCode), r.periodMonth, r.value, r.unit)
        sha, key = store_bytes(t.partition, content, ".pdf")
        e = (await db.execute(select(M.EsgEvidence).where(M.EsgEvidence.partition == t.partition, M.EsgEvidence.sha256 == sha))).scalars().first()
        if e is None:
            e = M.EsgEvidence(partition=t.partition, plantId=r.plantId, storageKey=key, sha256=sha, sizeBytes=len(content),
                              mimeType="application/pdf", originalName=f"register-{code}-{r.metricCode}-{r.periodMonth:%Y-%m}.pdf",
                              captureMethod="UPLOAD", capturedById=r.makerId, capturedAt=_made(r.periodMonth))
            db.add(e)
            await db.flush()
        db.add(M.EsgEvidenceLink(evidenceId=e.id, recordId=r.id))
        r.evidenceIds, r.sourceType = [e.id], "BILL" if r.metricCode.startswith("ELEC_") else "METER"
        task = await db.get(M.EsgDataTask, r.taskId) if r.taskId else None
        if task is not None:
            task.draftEvidenceIds = [e.id]
        n += 1
    await db.flush()
    return n


async def seed(db: AsyncSession, t: Tenant) -> str:
    with_tasks = select(M.EsgDataTask.periodMonth).where(M.EsgDataTask.partition == t.partition).distinct()
    months = [m for (m,) in (await db.execute(select(M.EsgReportingPeriod.periodMonth).where(
        M.EsgReportingPeriod.partition == t.partition, M.EsgReportingPeriod.status.in_([M.PERIOD_OPEN, M.PERIOD_IN_REVIEW]),
        M.EsgReportingPeriod.periodMonth.in_(with_tasks)).order_by(M.EsgReportingPeriod.periodMonth))).all()]
    attached = await _attach_evidence(db, t, months)
    scored = await quality.rescore_waiting(db, t.partition)
    sites = await site_map(db, t.partition)
    dq = await run_dq(db, t.partition, months, {k: v["name"] for k, v in sites.items()}) if months else {}
    suggested = [a for a in (await db.execute(select(EsgEntryAnomaly).where(
        EsgEntryAnomaly.partition == t.partition, EsgEntryAnomaly.status == AN_OPEN))).scalars() if a.suggestionJson]
    return (f"evidence {attached}, scored {scored['entries']} (blocking {scored['blocking']}, warnings {scored['warnings']}), "
            f"unit fixes offered {len(suggested)}, dq {dq.get('autoCleared', 0)} closed")
