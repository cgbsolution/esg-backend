"""WS9: the sections every screen should open with, filled the way people would have filled them,
through the same endpoints and services the screens call. Nothing here changes a figure.

1. Assurance: the assessor's two queries on the engagement's locked year; the company answered one.
   The locked year predates the anomaly checks, so its year-end review is recorded: the checks run
   over the year's approved entries and each site's largest outlier is signed off by the
   sustainability lead with a reason, which the assessor sees under "Approved over a flag". No
   entry, factor or run changes.
2. Copilot: one narrative draft and one question for the latest locked year, answered by the
   configured provider (the mock one on this machine) and logged in ai_calls like any other call.
3. Legacy import: one site's FY 2022-23 rows of the legacy export, mapped from the suggestions and
   validated, not imported.
4. Chemistry: the site inventories screened against the restricted-substance list; each failure
   raises a CAPA, as the Screen button does.
5. Supplier answers: each answered questionnaire of a 2% partner carries one synthetic document
   (marked as a generated sample), and one submitted answer without a blocking check is sent back
   with a comment.

Each part is skipped when its data is already there, so the step can run again.
"""

from __future__ import annotations

import csv
import io
import os
from datetime import datetime, timedelta, timezone

from fastapi import UploadFile
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.esg import models as M
from app.esg.access import audit, fy_bounds
from app.esg.catalog import METRIC_BY_CODE
from app.esg.common import store_bytes
from app.esg.formatting import month
from app.esg.frameworks import NARRATIVE_SLOTS
from app.esg.models_quality import AN_OVERRIDDEN, EsgEntryAnomaly
from app.esg.quality import service as Q
from app.esg.quality.anomaly import evaluate
from app.esg.models_supplier import Q_SUBMITTED
from app.esg.routers import assurance as A
from app.esg.routers import value_chain as VC
from app.esg.suppliers import checks as C
from app.esg.suppliers import service as S
from app.esg.suppliers import templates as T
from app.models.plant import Plant
from app.models.user import User
from seed import clock
from seed.tenants import Tenant

from .apparel import _ctx, _user

UTC = timezone.utc
FY = clock.last_complete_fy()  # the reporting year
# Partners other specs and tests work on; the returned answer is never one of them.
KEEP_WAITING = {"VCP-036"}
# Findings that say a value is unusual for its site; one per site is signed off at the year-end review.
OUTLIER_RULES = ("MOM_SPIKE", "ZSCORE_HISTORY", "PEER_SITE_OUTLIER", "YOY_SAME_MONTH")


def _now() -> datetime:
    return datetime.now(UTC)


async def _setting(db: AsyncSession, t: Tenant) -> M.EsgTenantSetting:
    return (await db.execute(select(M.EsgTenantSetting).where(M.EsgTenantSetting.partition == t.partition))).scalar_one()


async def _queries(db: AsyncSession, t: Tenant, setting: M.EsgTenantSetting) -> str:
    assessor = (await db.execute(select(User).where(User.email == t.assessorEmail))).scalar_one_or_none()
    lead = await _user(db, t, "sustainability.lead")
    if assessor is None or lead is None:
        return "skipped (users)"
    engs = [e for e in (await db.execute(select(M.AssessorEngagement).where(
        M.AssessorEngagement.partition == t.partition, M.AssessorEngagement.status == "ACTIVE"))).scalars()
        if assessor.id in (e.assessorUserIds or [])]
    locked = set(await A._locked_fys(db, t.partition))
    e = next((x for x in engs if x.fy in locked), None)
    if e is None:
        return "skipped (no engagement on a locked year)"
    if (await db.execute(select(func.count()).select_from(M.AssessorQuery).where(M.AssessorQuery.engagementId == e.id))).scalar_one():
        return "already there"
    actx, lctx = await _ctx(db, t, assessor, setting), await _ctx(db, t, lead, setting)
    q1 = await A.raise_query(A.AssessorQueryIn(
        engagementId=e.id, resultCode="GHG_S2_LB_TCO2E",
        question="Please confirm which grid emission factor applies to each month, given the factor change during the year, "
                 "and point us to the electricity bills behind the five largest sites."), ctx=actx, db=db)
    await A.answer_query(q1["id"], A.TextIn(
        text="The generic grid factor v1 applies to April-September and v2 from 1 October; each monthly result names its factor "
             "version in the lineage. The bills are attached to the monthly records: open the figure's lineage, then a record."),
        ctx=lctx, db=db)
    await A.raise_query(A.AssessorQueryIn(
        engagementId=e.id, resultCode="WATER_WITHDRAWAL_KL",
        question="How is borewell withdrawal measured at sites without a flow meter? Please share the calibration records "
                 "for the meters that are installed."), ctx=actx, db=db)
    return f"2 queries on {e.fy} (1 answered)"


def _distance(observed: float | None, low: float | None, high: float | None) -> float:
    """How far outside its expected band a value is, as a ratio: 1 is on the edge."""
    if observed is None:
        return 0.0
    if high is not None and observed > high:
        return observed / high if high > 0 else 1e9
    if low is not None and observed < low:
        return low / observed if observed > 0 else 1e9
    return 1.0


async def _year_end_review(db: AsyncSession, t: Tenant, setting: M.EsgTenantSetting) -> str:
    lead = await _user(db, t, "sustainability.lead")
    locked = await A._locked_fys(db, t.partition)
    if lead is None or not locked:
        return "skipped (no lead or locked year)"
    fy = locked[-1]
    a, b = fy_bounds(fy)
    if (await db.execute(select(func.count()).select_from(EsgEntryAnomaly).where(
            EsgEntryAnomaly.partition == t.partition, EsgEntryAnomaly.periodMonth >= a, EsgEntryAnomaly.periodMonth <= b))).scalar_one():
        return "already there"
    recs = (await db.execute(select(M.EsgActivityRecord).where(
        M.EsgActivityRecord.partition == t.partition, M.EsgActivityRecord.status == M.REC_APPROVED,
        M.EsgActivityRecord.isCurrent.is_(True), M.EsgActivityRecord.periodMonth >= a,
        M.EsgActivityRecord.periodMonth <= b))).scalars().all()
    rules = await Q.load_rules(db, t.partition)
    types = {p.plantId: p.siteType for p in (await db.execute(select(M.EsgSiteProfile).where(
        M.EsgSiteProfile.partition == t.partition))).scalars()}
    best: dict[str, tuple] = {}
    for r, entry in await Q.build_entries(db, t.partition, list(recs)):
        th = Q.effective(rules, r.metricCode, types.get(r.plantId))
        found = evaluate(entry, th)
        outliers = [f for f in found if f.rule in OUTLIER_RULES]
        if not outliers:
            continue
        key = (-max(_distance(f.observed, f.expected_low, f.expected_high) for f in outliers), r.periodMonth, r.metricCode, r.id)
        if r.plantId not in best or key < best[r.plantId][0]:
            best[r.plantId] = (key, r, found, th.version())
    if not best:
        return f"no outliers in {fy}"
    # the review sits the day before the year's last month was locked
    last_lock = (await db.execute(select(func.max(M.EsgReportingPeriod.lockedAt)).where(
        M.EsgReportingPeriod.partition == t.partition, M.EsgReportingPeriod.fy == fy))).scalar_one()
    at = (last_lock - timedelta(days=1)) if last_lock else _now()
    sites = {p.id: p.name for p in (await db.execute(select(Plant).where(Plant.id.in_(list(best))))).scalars()}
    for _key, r, found, version in sorted(best.values(), key=lambda x: (sites.get(x[1].plantId, ""), x[1].periodMonth)):
        metric = METRIC_BY_CODE.get(r.metricCode, {}).get("name", r.metricCode)
        just = (f"Year-end review before locking {fy}: checked with {sites.get(r.plantId, 'the site')} against the "
                f"{metric.lower()} register for {month(r.periodMonth)}. The figure is correct as recorded.")
        for f in found:
            db.add(EsgEntryAnomaly(partition=t.partition, recordId=r.id, taskId=r.taskId, plantId=r.plantId, periodMonth=r.periodMonth,
                                   metricCode=r.metricCode, ruleCode=f.rule, severity=f.severity, observed=f.observed,
                                   expectedLow=f.expected_low, expectedHigh=f.expected_high, explanation=f.explanation,
                                   suggestionJson=f.suggestion, computedAt=at, rulesVersion=version, status=AN_OVERRIDDEN,
                                   resolvedById=lead.id, resolvedAt=at, reasonCode="VERIFIED_WITH_SITE", justification=just))
        await audit(db, t.partition, lead, "ANOMALY_SIGN_OFF", "EsgActivityRecord", r.id,
                    {"fy": fy, "rules": sorted({f.rule for f in found}), "yearEndReview": True}, reason=just)
    return f"{len(best)} site outliers in {fy} signed off at the year-end review"


async def _copilot(db: AsyncSession, t: Tenant, setting: M.EsgTenantSetting) -> str:
    if not setting.aiEnabled:
        return "skipped (AI off)"
    if (await db.execute(select(func.count()).select_from(M.EsgAiDraft).where(M.EsgAiDraft.partition == t.partition))).scalar_one():
        return "already there"
    lead = await _user(db, t, "sustainability.lead")
    locked = await A._locked_fys(db, t.partition)
    if lead is None or not locked:
        return "skipped (no lead or locked year)"
    ctx, fy = await _ctx(db, t, lead, setting), locked[-1]
    slot = next((s for s in NARRATIVE_SLOTS if s == "NARR.P6"), NARRATIVE_SLOTS[0])
    await A.copilot_draft(A.DraftIn(slotKey=slot, fy=fy), ctx=ctx, db=db)
    await A.copilot_ask(A.AskIn(question=f"What was total water withdrawal in {fy}?", fy=fy), ctx=ctx, db=db)
    return f"1 draft ({slot}) and 1 answer for {fy}"


async def _legacy(db: AsyncSession, t: Tenant, setting: M.EsgTenantSetting) -> str:
    if (await db.execute(select(func.count()).select_from(M.LegacyImportBatch).where(M.LegacyImportBatch.partition == t.partition))).scalar_one():
        return "already there"
    admin = await _user(db, t, "esg.admin")
    get_settings()  # sets ESG_DATA_DIR
    name = "legacy-esg-export-FY2022-23.csv" if t.slug == "ktw" else f"legacy-esg-export-{t.slug}-FY2022-23.csv"
    path = os.path.join(os.environ["ESG_DATA_DIR"], "demo-uploads", name)
    if admin is None or not os.path.exists(path):
        return f"skipped ({name} not found)"
    site = f"{t.codePrefix}-S01"
    with open(path, encoding="utf-8") as fh:
        lines = fh.read().splitlines()
    keep = [lines[0]] + [ln for ln in lines[1:] if ln.split(",", 1)[0] == site]
    raw = ("\n".join(keep) + "\n").encode()
    ctx = await _ctx(db, t, admin, setting)
    b = await A.upload_batch(file=UploadFile(file=io.BytesIO(raw), filename=name.replace(".csv", f"-{site}.csv")), ctx=ctx, db=db)
    mapping = A.suggest_mapping(b["columns"])
    seen: dict[str, str] = {}
    for row in csv.DictReader(io.StringIO(raw.decode())):
        seen.setdefault(row[mapping["metric"]], row[mapping["unit"]])
    metric_map = {v: m for v, u in seen.items() if (m := A.suggest_metric(v, u))}
    await A.set_mapping(b["id"], A.MappingIn(mapping=mapping, metricMap=metric_map), ctx=ctx, db=db)
    await A.validate_batch(b["id"], ctx=ctx, db=db)
    v = await db.get(M.LegacyImportBatch, b["id"])
    return f"{site}: {v.rowCount} rows, {v.validCount} valid, {v.errorCount} with errors ({v.status.lower()}, not imported)"


async def _chemistry(db: AsyncSession, t: Tenant, setting: M.EsgTenantSetting) -> str:
    """Screened on the seed's "today", so the CAPAs fall due 30 days after it (the apparel step gave the
    failing lines their lab results and raised the wastewater CAPAs)."""
    from seed.clock import as_of, at

    if (await db.execute(select(func.count()).select_from(M.EsgIssueCapa).where(
            M.EsgIssueCapa.partition == t.partition, M.EsgIssueCapa.sourceKind == "CHEMISTRY"))).scalar_one():
        return "already screened"
    lead = await _user(db, t, "sustainability.lead")
    if lead is None:
        return "skipped (lead)"
    r = await VC.screen_sites(db, await _ctx(db, t, lead, setting), at(as_of(), 10, 30))
    return (f"{r['screened']} lines screened, {r['nonConformant']} non-conformant, {r['needsTest']} needing a test result, "
            f"CAPAs {', '.join(r['capasCreated']) or 'none'}")


def _sample_pdf(p: M.ValueChainPartner, q: M.SupplierQuestionnaire) -> bytes:
    from fpdf import FPDF

    pdf = FPDF(format="A4")
    pdf.set_creation_date(clock.at(clock.as_of() - timedelta(days=40), 11, 0))
    pdf.add_page()
    pdf.set_font("Helvetica", "B", 14)
    pdf.cell(0, 10, f"Energy, water and effluent summary - {FY}", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font("Helvetica", size=11)
    for line in (f"Supplier: {p.name} ({p.code})", f"Category: {p.category.replace('_', ' ').title()}", f"Questionnaire: {q.id}",
                 "Attached by the supplier to support the energy, water and wastewater answers.",
                 "SAMPLE DOCUMENT: generated for the ESG portal's sample data. It was not issued by the supplier, a laboratory "
                 "or any authority."):
        pdf.multi_cell(0, 7, line, new_x="LMARGIN", new_y="NEXT")
    return bytes(pdf.output())


async def _suppliers(db: AsyncSession, t: Tenant, setting: M.EsgTenantSetting) -> str:
    rows = (await db.execute(select(M.SupplierQuestionnaire, M.ValueChainPartner)
                             .join(M.ValueChainPartner, M.ValueChainPartner.id == M.SupplierQuestionnaire.partnerId)
                             .where(M.SupplierQuestionnaire.partition == t.partition, M.ValueChainPartner.fyLabel == FY,
                                    M.ValueChainPartner.isTwoPct.is_(True),
                                    M.SupplierQuestionnaire.status.in_([Q_SUBMITTED, "REVIEWED"]))
                             .order_by(M.ValueChainPartner.code))).all()
    linked = {r for (r,) in (await db.execute(select(M.EsgEvidenceLink.recordId).where(
        M.EsgEvidenceLink.recordKind == "SUPPLIER_QUESTIONNAIRE", M.EsgEvidenceLink.recordId.in_([q.id for q, _ in rows] or ["-"])))).all()}
    attached = 0
    for q, p in rows:
        if q.id in linked:
            continue
        content = _sample_pdf(p, q)
        sha, key = store_bytes(t.partition, content, ".pdf")
        label = f"supplier:{q.tokenPrefix}"
        e = M.EsgEvidence(partition=t.partition, plantId=None, storageKey=key, sha256=sha, sizeBytes=len(content), mimeType="application/pdf",
                          originalName=f"{p.code}-energy-water-summary-FY2025-26.pdf", captureMethod="UPLOAD", capturedById=label,
                          capturedAt=q.submittedAt or q.respondedAt or _now())
        db.add(e)
        await db.flush()
        db.add(M.EsgEvidenceLink(evidenceId=e.id, recordId=q.id, recordKind="SUPPLIER_QUESTIONNAIRE"))
        db.add(M.EsgEvidenceAccess(evidenceId=e.id, userId=None, actorLabel=label, action="UPLOAD", ip=None))
        await audit(db, t.partition, None, "SUPPLIER_EVIDENCE_UPLOAD", "EsgEvidence", e.id,
                    {"questionnaireId": q.id, "questionCode": None, "sha256": sha, "sample": True}, actor_label=label)
        attached += 1

    returned = "a returned answer is already there"
    if not (await db.execute(select(func.count()).select_from(M.SupplierQuestionnaire).where(
            M.SupplierQuestionnaire.partition == t.partition, M.SupplierQuestionnaire.status == "RETURNED"))).scalar_one():
        waiting = [(q, p) for q, p in rows if q.status == Q_SUBMITTED and p.code not in KEEP_WAITING]
        found = await S.findings(db, [q.id for q, _ in waiting], open_only=True)
        pick = next(((q, p) for q, p in waiting if not any(a.severity == C.BLOCK for a in found.get(q.id, []))), None)
        proc = await _user(db, t, "procurement.owner")
        if pick is None or proc is None:
            returned = "no answer could be sent back"
        else:
            q, p = pick
            defn = await S.definition(db, t.partition, q.templateCode, q.templateVersion)
            codes = set(T.by_code(defn))
            code = next((c for c in ("WATER_KL", "WATER_WITHDRAWAL_KL") if c in codes), None) or sorted(codes)[0]
            await S.return_fields(db, await _ctx(db, t, proc, setting), q,
                                  [{"questionCode": code, "comment": "Please give the figure from the meter log, not the estimate, "
                                                                   "and attach the log for March."}],
                                  "One figure needs a meter reading before we can accept the answers.", _now())
            returned = f"{p.code} sent back ({code})"
    return f"{attached} sample documents attached; {returned}"


async def seed(db: AsyncSession, t: Tenant) -> str:
    setting = await _setting(db, t)
    out = {}
    for name, part in (("queries", _queries), ("review", _year_end_review), ("copilot", _copilot), ("legacy", _legacy), ("chemistry", _chemistry), ("suppliers", _suppliers)):
        out[name] = await part(db, t, setting)
        await db.commit()
    return "; ".join(f"{k}: {v}" for k, v in out.items())
