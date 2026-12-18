"""Bill reading (WS2A): upload -> pages -> classify -> extract -> validate -> drafts -> the contributor confirms.

Each step is a job. With Inngest each is its own function and starts the next;
without it ``start`` runs them one after another in this process. A step never
raises for a bad document: it marks the document FAILED with a reason a
contributor can act on. Nothing here approves anything. Confirmed values are
filed as submitted entries and go to the review queue like typed ones.
"""

from __future__ import annotations

import hashlib
import logging
import mimetypes
from datetime import date, datetime, timedelta, timezone

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import User

from .. import jobs
from .. import models as M
from ..access import EsgCtx, audit, get_period, need_site
from ..ai.client import AiError
from ..catalog import METRIC_BY_CODE
from ..common import month_label, read_bytes, site_map, store_bytes, user_names
from ..formatting import IST, num
from ..models_intake import (DOC_BUSY, DOC_CLASSIFIED, DOC_CONFIRMED, DOC_DRAFTED, DOC_EXTRACTED, DOC_FAILED, DOC_PAGED, DOC_UPLOADED,
                             DOC_VALIDATED, EsgDocument, EsgExtractionField, EsgSiteMeter)
from ..notify import tell
from ..params import value as param_value
from ..quality.service import effective, load_rules
from ..tenancy import tenant
from ..units import UnitError, to_canonical
from . import checks as C
from . import reader
from .doctypes import DATE, DOC_TYPES, NUMBER, Target, field_label, period_of, targets
from .parse import as_text, norm_ref, to_date, to_number
from .pdf import MAX_PAGES, Unreadable, page_count, render_pages, text_layers

log = logging.getLogger("esg.intake")

MAX_BYTES = 15 * 1024 * 1024
ACCEPTED = ("application/pdf", "image/jpeg", "image/png", "image/webp")
PROVIDERS = ("mock", "anthropic")
LIVE = ("complete", "partial")  # draft states a contributor can submit


class Duplicate(Exception):
    def __init__(self, existing: dict):
        super().__init__("This file was uploaded before.")
        self.existing = existing


class CapReached(Exception):
    pass


# ── intake ──────────────────────────────────────────────────────────────────
def _month_start(now: datetime) -> datetime:
    n = now.astimezone(IST)
    return n.replace(day=1, hour=0, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


async def pages_used(db: AsyncSession, partition: str, now: datetime | None = None) -> int:
    now = now or datetime.now(timezone.utc)
    q = select(func.coalesce(func.sum(EsgDocument.pagesRead), 0)).where(EsgDocument.partition == partition, EsgDocument.createdAt >= _month_start(now))
    return int((await db.execute(q)).scalar_one())


async def page_cap(db: AsyncSession, partition: str) -> int:
    v = await param_value(db, partition, "OCR_PAGE_CAP")
    return int(v) if v is not None else 2000


def cap_message(cap: int, now: datetime) -> str:
    n = now.astimezone(IST)
    nxt = (n.replace(day=1) + timedelta(days=32)).replace(day=1)
    return (f"Your company has used its {num(cap, 0)} bill pages for this month. Reading starts again on {nxt.day} {nxt.strftime('%B')}. "
            "You can still type the values in, or ask your administrator to raise the monthly limit.")


async def find_duplicate(db: AsyncSession, partition: str, sha: str) -> dict | None:
    """The file already in this company's evidence, with where it is used."""
    ev = (await db.execute(select(M.EsgEvidence).where(M.EsgEvidence.partition == partition, M.EsgEvidence.sha256 == sha,
                                                       M.EsgEvidence.deletedAt.is_(None)).order_by(M.EsgEvidence.capturedAt).limit(1))).scalar_one_or_none()
    if ev is None:
        return None
    doc = (await db.execute(select(EsgDocument).where(EsgDocument.partition == partition, EsgDocument.evidenceId == ev.id).limit(1))).scalar_one_or_none()
    rec_id = (await db.execute(select(M.EsgEvidenceLink.recordId).where(M.EsgEvidenceLink.evidenceId == ev.id).limit(1))).scalar_one_or_none()
    href = f"/intake/{doc.id}" if doc else f"/records/{rec_id}" if rec_id else None
    return {"evidenceId": ev.id, "name": ev.originalName, "uploadedAt": ev.capturedAt.isoformat(), "documentId": doc.id if doc else None,
            "recordId": rec_id, "href": href}


def sniff(content: bytes, filename: str, mime: str | None) -> str:
    m = (mime or mimetypes.guess_type(filename or "")[0] or "").lower()
    if content[:5] == b"%PDF-":
        return "application/pdf"
    if content[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if content[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    return "image/jpeg" if m == "image/jpg" else m


async def ingest(db: AsyncSession, *, partition: str, user: User, content: bytes, filename: str, mime: str | None, channel: str,
                 plant_id: str | None, sender: str | None = None, now: datetime | None = None) -> EsgDocument:
    """Store the file as evidence and open a document for it. Raises ValueError (bad file), Duplicate or CapReached."""
    now = now or datetime.now(timezone.utc)
    if not content:
        raise ValueError("The file is empty.")
    if len(content) > MAX_BYTES:
        raise ValueError("Files up to 15 MB are accepted.")
    mime = sniff(content, filename, mime)
    if mime not in ACCEPTED:
        raise ValueError("Upload a PDF, or a JPEG or PNG photo of the bill.")
    sha = hashlib.sha256(content).hexdigest()
    dup = await find_duplicate(db, partition, sha)
    if dup:
        raise Duplicate(dup)
    try:
        pages = page_count(content, mime)
    except Unreadable as e:
        raise ValueError(str(e)) from e
    cap, used = await page_cap(db, partition), await pages_used(db, partition, now)
    if used + min(pages, MAX_PAGES) > cap:
        raise CapReached(cap_message(cap, now))
    ext = ".pdf" if mime == "application/pdf" else "." + mime.split("/")[1].replace("jpeg", "jpg")
    _, key = store_bytes(partition, content, ext)
    name = (filename or "upload").strip()[:200] or "upload"
    ev = M.EsgEvidence(partition=partition, plantId=plant_id, storageKey=key, sha256=sha, sizeBytes=len(content), mimeType=mime, originalName=name,
                       captureMethod={"CAMERA": "CAMERA", "EMAIL": "EMAIL"}.get(channel, "UPLOAD"), capturedById=user.id, capturedAt=now)
    db.add(ev)
    await db.flush()
    doc = EsgDocument(partition=partition, evidenceId=ev.id, sha256=sha, mimeType=mime, originalName=name, channel=channel, senderEmail=sender,
                      uploadedById=user.id, plantId=plant_id, status=DOC_UPLOADED, pageCount=pages, pagesRead=min(pages, MAX_PAGES), run=1)
    db.add(doc)
    await db.flush()
    await audit(db, partition, user, "DOCUMENT_UPLOAD", "EsgDocument", doc.id,
                {"sha256": sha, "channel": channel, "pages": pages, "name": name, "plantId": plant_id})
    return doc


def payload_of(doc: EsgDocument) -> dict:
    return {"partition": doc.partition, "documentId": doc.id, "run": doc.run}


_payload = payload_of


async def start(payload: dict, step: str = "document.uploaded") -> None:
    """Run the pipeline from ``step`` for ``payload_of(doc)``. Call after the document is committed;
    it uses its own sessions, so it can run after the request has ended."""
    key = f"{payload['documentId']}:{payload['run']}"
    if jobs.inngest_on():
        await jobs.emit(step, payload, key=f"{step}:{key}")
        return
    while step:
        run = await jobs.run(step, payload, key=f"{step}:{key}")
        step = (run.resultJson or {}).get("next") if run.status == "DONE" else None


# ── pipeline steps ──────────────────────────────────────────────────────────
async def _doc(db: AsyncSession, payload: dict) -> EsgDocument | None:
    doc = await db.get(EsgDocument, payload["documentId"])
    if doc is None or doc.partition != payload["partition"] or doc.run != payload.get("run", doc.run):
        return None  # gone, or a newer "read again" took over
    return doc


async def _fail(db: AsyncSession, doc: EsgDocument, code: str, message: str) -> dict:
    doc.status, doc.errorCode, doc.error = DOC_FAILED, code, message
    user = await db.get(User, doc.uploadedById)
    tell(db, doc.partition, [user] if user else [], "DOCUMENT_FAILED", f"{doc.originalName} could not be read", message, f"/intake/{doc.id}")
    await audit(db, doc.partition, None, "DOCUMENT_FAILED", "EsgDocument", doc.id, {"code": code, "run": doc.run}, actor_label="bill reading")
    await db.commit()
    return {"documentId": doc.id, "status": DOC_FAILED, "code": code}


async def _advance(db: AsyncSession, doc: EsgDocument, to: str, nxt: str | None) -> dict:
    doc.status, doc.error, doc.errorCode = to, None, None
    await db.commit()
    if nxt and jobs.inngest_on():
        await jobs.emit(nxt, _payload(doc), key=f"{nxt}:{doc.id}:{doc.run}")
    return {"documentId": doc.id, "status": to, "next": nxt}


async def _provider(db: AsyncSession, doc: EsgDocument) -> tuple[str | None, str | None]:
    s = (await db.execute(select(M.EsgTenantSetting).where(M.EsgTenantSetting.partition == doc.partition))).scalar_one_or_none()
    if s is None or not s.aiEnabled:
        return None, "Reading bills is turned off for your company. Type the value in on the entry instead."
    if s.aiProvider not in PROVIDERS:
        return None, "Reading bills needs the Claude provider. Ask your administrator to change the AI provider in Settings."
    return s.aiProvider, None


def _content(doc: EsgDocument, ev: M.EsgEvidence) -> bytes:
    return read_bytes(ev.storageKey)


def _images(doc: EsgDocument) -> list[bytes]:
    return [read_bytes(p["key"]) for p in (doc.pagesJson or [])]


async def _guard(db: AsyncSession, payload: dict, fn):
    with tenant(db, payload["partition"]):
        doc = await _doc(db, payload)
        if doc is None:
            return {"skipped": True}
        try:
            return await fn(db, doc)
        except AiError as e:
            return await _fail(db, doc, "AI_ERROR", f"The document could not be read. {e} You can type the value in instead.")
        except Unreadable as e:
            return await _fail(db, doc, "UNREADABLE", str(e))
        except Exception:  # noqa: BLE001 - recorded on the document; the job itself must not retry a bad file
            log.exception("bill reading failed for %s", doc.id)
            await db.rollback()
            doc = await _doc(db, payload)
            return await _fail(db, doc, "ERROR", "Reading stopped because of an error on our side. Try \"Read again\", or type the value in.") if doc else {}


@jobs.job("document.uploaded", retries=2)
async def step_pages(db: AsyncSession, now: datetime, payload: dict) -> dict:
    """Pages: count them (done at upload), draw the first ten as images for the model and the screen."""
    async def go(db, doc):
        ev = await db.get(M.EsgEvidence, doc.evidenceId)
        pages = []
        for n, (png, w, h) in enumerate(render_pages(_content(doc, ev), doc.mimeType), 1):
            _, key = store_bytes(doc.partition, png, ".png")
            pages.append({"n": n, "key": key, "width": w, "height": h})
        doc.pagesJson = pages
        return await _advance(db, doc, DOC_PAGED, "document.classify")
    return await _guard(db, payload, go)


@jobs.job("document.classify", retries=2)
async def step_classify(db: AsyncSession, now: datetime, payload: dict) -> dict:
    """What kind of document (fast model), unless a person chose it."""
    async def go(db, doc):
        provider, why = await _provider(db, doc)
        if provider is None:
            return await _fail(db, doc, "AI_OFF", why)
        doc.provider = provider
        if doc.docTypeChosen and doc.docType in DOC_TYPES:
            return await _advance(db, doc, DOC_CLASSIFIED, "document.extract")
        ev = await db.get(M.EsgEvidence, doc.evidenceId)
        layers = text_layers(_content(doc, ev), doc.mimeType)
        if provider == "mock" and not any(lr.text.strip() for lr in layers):
            return await _fail(db, doc, "NO_TEXT", "This file is a scan or photo without a text layer. The offline reader cannot read it; "
                                                   "type the value in, or ask your administrator to switch the AI provider to Claude.")
        r = await reader.classify(partition=doc.partition, provider=provider, layers=layers, images=_images(doc) if provider == "anthropic" else [],
                                  user_id=doc.uploadedById, ref=("EsgDocument", doc.id))
        doc.docType, doc.issuer, doc.siteHint, doc.classifyConfidence, doc.model = r.doc_type, r.issuer, r.site_hint, r.confidence, r.model
        doc.aiCallIds = [*(doc.aiCallIds or []), *r.call_ids]
        doc.promptVersions = {**(doc.promptVersions or {}), **r.prompts}
        if r.doc_type not in DOC_TYPES:
            return await _fail(db, doc, "UNKNOWN_TYPE", "We could not tell what kind of document this is. Choose its type and read it again.")
        return await _advance(db, doc, DOC_CLASSIFIED, "document.extract")
    return await _guard(db, payload, go)


@jobs.job("document.extract", retries=2)
async def step_extract(db: AsyncSession, now: datetime, payload: dict) -> dict:
    """Every field with value, unit, confidence, page and box (vision model, schema of the document type)."""
    async def go(db, doc):
        provider, why = await _provider(db, doc)
        if provider is None:
            return await _fail(db, doc, "AI_OFF", why)
        ev = await db.get(M.EsgEvidence, doc.evidenceId)
        layers = text_layers(_content(doc, ev), doc.mimeType)
        r = await reader.extract(doc.docType, partition=doc.partition, provider=provider, layers=layers,
                                 images=_images(doc) if provider == "anthropic" else [], pages=len(doc.pagesJson or []) or 1,
                                 user_id=doc.uploadedById, ref=("EsgDocument", doc.id))
        doc.aiCallIds = [*(doc.aiCallIds or []), *r.call_ids]
        doc.promptVersions = {**(doc.promptVersions or {}), **r.prompts}
        doc.model = doc.model or r.model
        if not r.fields:
            return await _fail(db, doc, "NOTHING_READ", "Nothing could be read from this document. Check it is the right file, or type the value in.")
        doc.fieldsJson = {k: {**v, "original": v["value"], "corrected": False, "checked": False} for k, v in r.fields.items()}
        doc.todJson = r.tod
        ev.aiAssisted = True
        ev.aiExtractionJson = {"provider": provider, "method": "intake", "documentId": doc.id, "docType": doc.docType,
                               "fields": {k: {"value": v["value"], "confidence": v["confidence"]} for k, v in r.fields.items()}}
        return await _advance(db, doc, DOC_EXTRACTED, "document.validate")
    return await _guard(db, payload, go)


@jobs.job("document.validate", retries=2)
async def step_validate(db: AsyncSession, now: datetime, payload: dict) -> dict:
    """Deterministic checks: period, tariff, meter, site; the months the period falls in."""
    async def go(db, doc):
        checks, tg = await evaluate(db, doc)
        doc.checksJson, doc.targetsJson = checks, [_target_out(t) for t in tg]
        return await _advance(db, doc, DOC_VALIDATED, "document.to_draft")
    return await _guard(db, payload, go)


@jobs.job("document.to_draft", retries=2)
async def step_draft(db: AsyncSession, now: datetime, payload: dict) -> dict:
    """Draft entries, one per measure and month, waiting for the contributor to confirm."""
    async def go(db, doc):
        drafts, notes = await apply_drafts(db, doc, _targets(doc))
        doc.draftsJson = drafts
        doc.checksJson = [c for c in (doc.checksJson or []) if c["code"] != "PERIOD_CLOSED"] + notes
        user = await db.get(User, doc.uploadedById)
        tell(db, doc.partition, [user] if user else [], "DOCUMENT_READY", f"{doc.originalName} is read",
             "Check the values against the bill and confirm them.", f"/intake/{doc.id}")
        await audit(db, doc.partition, None, "DOCUMENT_DRAFTED", "EsgDocument", doc.id,
                    {"docType": doc.docType, "drafts": [f"{d['metricCode']}:{d['month']}:{d['state']}" for d in drafts],
                     "prompts": doc.promptVersions, "provider": doc.provider}, actor_label="bill reading")
        return await _advance(db, doc, DOC_DRAFTED, None)
    return await _guard(db, payload, go)


# ── checks and drafts ───────────────────────────────────────────────────────
def _target_out(t: Target) -> dict:
    return {"metricCode": t.metric_code, "value": t.value, "unit": t.unit, "start": t.start.isoformat(), "end": t.end.isoformat(),
            "valueField": t.value_field, "fields": list(t.fields)}


def _targets(doc: EsgDocument) -> list[Target]:
    return [Target(t["metricCode"], t["value"], t["unit"], date.fromisoformat(t["start"]), date.fromisoformat(t["end"]), t["valueField"],
                   tuple(t["fields"])) for t in (doc.targetsJson or [])]


async def low_threshold(db: AsyncSession, partition: str, metric: str | None = None, site_type: str | None = None) -> float:
    on, _, t = effective(await load_rules(db, partition), metric or "*", site_type).get("OCR_LOW_CONFIDENCE")
    return float(t) if on and t is not None else 0.85


def _site(sites: dict, pid: str | None) -> str:
    s = sites.get(pid or "")
    # The name alone ("Unit 01 (Arkavathi Pete)"): it already says which site, and the code in
    # brackets after it would nest them.
    return (s["name"] or s["code"]) if s else "the chosen site"


async def evaluate(db: AsyncSession, doc: EsgDocument) -> tuple[list[dict], list[Target]]:
    """The checks a contributor sees next to the fields, and what the document says per measure. May set the site from the meter."""
    dt = DOC_TYPES[doc.docType]
    fields = doc.fieldsJson or {}

    def v(k):
        return (fields.get(k) or {}).get("value")

    out: list[dict] = []
    sites = await site_map(db, doc.partition)
    if dt.account_field and v(dt.account_field):
        acc = v(dt.account_field)
        meters = (await db.execute(select(EsgSiteMeter).where(EsgSiteMeter.partition == doc.partition, EsgSiteMeter.kind == dt.meter_kind,
                                                              EsgSiteMeter.active))).scalars().all()
        hit = next((m for m in meters if norm_ref(m.accountNo) == norm_ref(acc)), None)
        if hit and doc.plantId and hit.plantId != doc.plantId:
            out.append(C.check("SITE_MATCH", C.BLOCK, f"Account {acc} is the meter of {_site(sites, hit.plantId)}, but this bill was uploaded for "
                                                       f"{_site(sites, doc.plantId)}. Choose the right site.", meterSite=hit.plantId))
        elif hit:
            doc.plantId = hit.plantId
            out.append(C.check("METER_KNOWN", C.OK, f"Account {acc} is the meter of {_site(sites, hit.plantId)}."))
        elif doc.plantId:
            out.append(C.check("METER_UNKNOWN", C.WARN, f"Account {acc} is not on your company's list of site meters. Check that this bill is for "
                                                        f"{_site(sites, doc.plantId)}, and ask an administrator to add the meter."))
    if not doc.plantId:
        out.append(C.check("SITE_MISSING", C.BLOCK, "Choose the site this document belongs to."))
    start, end, _ = period_of(dt, fields)
    if dt.period == "range" or (dt.period == "either" and (v("periodStart") or v("periodEnd"))):
        out += C.period_checks(start, end)
    elif start is None:
        spec = dt.field(dt.date_field)
        out.append(C.check("DATE_READ", C.BLOCK, f"The {(spec.label if spec else 'date').lower()} could not be read. Enter it."))
    tg = targets(doc.docType, fields)
    if not tg and not dt.note:
        out.append(C.check("VALUE_READ", C.BLOCK, "The quantity could not be read. Enter it."))
    if doc.docType in ("ELECTRICITY_BILL", "OPEN_ACCESS_INVOICE"):
        tc = C.tariff_check(to_number(v("unitsKwh")), to_number(v("tariffInrPerKwh")), to_number(v("energyChargesInr")))
        if tc:
            out.append(tc)
    for code, a, b, total, what in (("HOURS_RECONCILE", "openingHours", "closingHours", "runHours", "run hours"),):
        if doc.docType == "DG_LOGBOOK" and None not in (v(a), v(b), v(total)):
            ok = abs((to_number(v(b)) - to_number(v(a))) - to_number(v(total))) <= 0.5
            out.append(C.check(code, C.OK if ok else C.WARN, "Closing minus opening hour-meter reading matches the run hours." if ok else
                               f"Closing minus opening reading is {num(to_number(v(b)) - to_number(v(a)), 1)} h, but the {what} say {num(to_number(v(total)), 1)} h."))
    for code, a, b, total, label in (("LPG_RECONCILE", "cylinders", "cylinderSizeKg", "quantityKg", "cylinders × size"),
                                     ("TANKER_RECONCILE", "trips", "tankerCapacityKl", "volumeKl", "trips × tanker capacity")):
        if None not in (v(a), v(b), v(total)) and v(total):
            prod = to_number(v(a)) * to_number(v(b))
            ok = abs(prod - to_number(v(total))) <= max(0.01 * to_number(v(total)), 0.01)
            out.append(C.check(code, C.OK if ok else C.WARN, f"{label.capitalize()} matches the total." if ok else
                               f"{label.capitalize()} gives {num(prod, 2)}, but the total says {num(to_number(v(total)), 2)}."))
    if doc.docType == "REFRIGERANT_INVOICE" and v("refrigerant") and norm_ref(v("refrigerant")) != "R410A":
        out.append(C.check("REFRIGERANT_TYPE", C.WARN, f"Your measure is for R-410A; this invoice is for {v('refrigerant')}. "
                                                        "Ask your sustainability lead where it belongs before submitting."))
    th = await low_threshold(db, doc.partition)
    weak = [f for f in dt.fields if f.key and fields.get(f.name) and fields[f.name].get("value") is not None
            and (fields[f.name].get("confidence") or 0) < th and not (fields[f.name].get("corrected") or fields[f.name].get("checked"))]
    if weak:
        out.append(C.check("LOW_CONFIDENCE", C.WARN, "Check these against the document and tick them: "
                           + ", ".join(f"{f.label} ({num((fields[f.name]['confidence'] or 0) * 100, 0)}% sure)" for f in weak) + ".",
                           fields=[f.name for f in weak]))
    if dt.note:
        out.append(C.check("NO_MEASURE", C.INFO, dt.note))
    for t in tg:
        meta = METRIC_BY_CODE[t.metric_code]
        parts = C.split_by_month(t.start, t.end, t.value)
        if len(parts) > 1:
            out.append(C.check("SPLIT", C.INFO, f"{num(t.value, 3)} {t.unit} of {meta['name'].lower()} over {(t.end - t.start).days + 1} days, shared by days: "
                               + "; ".join(f"{month_label(p.month)}, {p.days} days ({num(p.value, 3)} {t.unit})" for p in parts) + ".",
                               metricCode=t.metric_code))
    out += await _duplicate_bill(db, doc, dt, fields)
    if doc.plantId:
        out += await _history_checks(db, doc, tg)
    return out, tg


def _key_field(dt) -> str | None:
    """The bill's own reference (bill or invoice number)."""
    return next((f.name for f in dt.fields if f.name in ("billNo", "invoiceNo")), None)


async def _duplicate_bill(db: AsyncSession, doc: EsgDocument, dt, fields: dict) -> list[dict]:
    """The same bill counted twice, whatever the file: another copy (a photo, a re-download) has the same account and
    the same bill number, or the same account and the same billing period."""
    def v(fs, k):
        return ((fs or {}).get(k) or {}).get("value")

    acc = v(fields, dt.account_field) if dt.account_field else None
    ref = v(fields, _key_field(dt)) if _key_field(dt) else None
    start, end, _ = period_of(dt, fields)
    if not acc and not ref:
        return []
    others = (await db.execute(select(EsgDocument).join(M.EsgEvidence, M.EsgEvidence.id == EsgDocument.evidenceId).where(
        EsgDocument.partition == doc.partition, EsgDocument.id != doc.id, EsgDocument.docType == doc.docType,
        EsgDocument.status.notin_([DOC_FAILED]), M.EsgEvidence.deletedAt.is_(None)))).scalars().all()
    for o in others:
        of = o.fieldsJson or {}
        same_acc = acc is not None and dt.account_field and norm_ref(v(of, dt.account_field) or "") == norm_ref(acc)
        same_ref = ref is not None and _key_field(dt) and norm_ref(v(of, _key_field(dt)) or "") == norm_ref(ref)
        o_start, o_end, _ = period_of(dt, of)
        same_period = start is not None and end is not None and (o_start, o_end) == (start, end)
        if (same_acc or not dt.account_field) and (same_ref or (same_acc and same_period)):
            what = f"bill {ref}" if same_ref else f"the bill for {start:%d %b %Y} to {end:%d %b %Y}"
            when = o.createdAt.astimezone(IST).strftime("%d %b %Y") if o.createdAt else ""
            return [C.check("DUPLICATE_BILL", C.BLOCK,
                            f"This is {what}{f' for account {acc}' if acc else ''}, already uploaded on {when} as {o.originalName}. "
                            "The same bill cannot be counted twice.", documentId=o.id)]
    return []


HISTORY_PCT = 40.0


async def _history_checks(db: AsyncSession, doc: EsgDocument, tg: list[Target]) -> list[dict]:
    """Each whole month the document covers, against the site's own last month and the same month last year,
    while the contributor can still fix it."""
    out: list[dict] = []
    for t in tg:
        meta = METRIC_BY_CODE.get(t.metric_code) or {}
        try:
            canon = to_canonical(t.value, t.unit, meta.get("unit") or t.unit)
        except UnitError:
            continue
        factor = canon.value / t.value if t.value else 1.0
        for part in C.split_by_month(t.start, t.end, t.value):
            if part.days < C.days_in(part.month):
                continue  # a part month says nothing about the month's total
            value = part.value * factor
            for label, back in (("last month", 1), ("the same month last year", 12)):
                y, m = divmod(part.month.year * 12 + part.month.month - 1 - back, 12)
                prev_month = date(y, m + 1, 1)
                prev = (await db.execute(select(M.EsgActivityRecord).where(
                    M.EsgActivityRecord.partition == doc.partition, M.EsgActivityRecord.plantId == doc.plantId,
                    M.EsgActivityRecord.metricCode == t.metric_code, M.EsgActivityRecord.periodMonth == prev_month,
                    M.EsgActivityRecord.isCurrent.is_(True),
                    M.EsgActivityRecord.status.in_([M.REC_SUBMITTED, M.REC_APPROVED])))).scalar_one_or_none()
                if prev is None or not prev.normalisedValue:
                    continue
                pct = (value - prev.normalisedValue) * 100 / prev.normalisedValue
                if abs(pct) > HISTORY_PCT:
                    unit = meta.get("unit") or t.unit
                    out.append(C.check("HISTORY", C.WARN,
                                       f"{meta.get('name', t.metric_code)} for {month_label(part.month)} is {num(value, 0)} {unit}, "
                                       f"{num(abs(pct), 0)}% {'above' if pct > 0 else 'below'} {label} "
                                       f"({num(prev.normalisedValue, 0)} {unit}, {month_label(prev_month)}). Check the bill; if it is right, "
                                       "say why when you send it.", metricCode=t.metric_code, month=part.month.isoformat(),
                                       previous=prev.normalisedValue, pct=round(pct, 1)))
                    break  # one warning per month is enough
    return out


def _portion_conf(doc: EsgDocument, t: Target) -> tuple[float, bool, bool]:
    """Lowest confidence of the fields behind a value; whether a person corrected any, and whether a person
    checked them (ticked or corrected each, or confirmed the document)."""
    fs = [(doc.fieldsJson or {}).get(n) or {} for n in t.fields]
    conf = min((f.get("confidence") if f.get("confidence") is not None else 0.0) for f in fs) if fs else 0.0
    checked = doc.status == DOC_CONFIRMED or all(f.get("corrected") or f.get("checked") for f in fs)
    return conf, any(f.get("corrected") for f in fs), checked


def flat_fields(doc: EsgDocument) -> dict:
    return {k: {"value": f.get("value"), "confidence": f.get("confidence"), "corrected": bool(f.get("corrected")), "checked": bool(f.get("checked")),
                "original": f.get("original")} for k, f in (doc.fieldsJson or {}).items()}


def _write_portions(t: M.EsgDataTask, portions: list[dict], unit: str | None, provider: str | None, fields: dict | None) -> tuple[float, int, int]:
    """The task's draft from the bills' shares of its month. Returns (total, days covered, days covered twice)."""
    portions = sorted(portions, key=lambda x: x["start"])
    if not portions:
        t.draftValue = t.draftUnit = t.draftAiFields = None
        return 0.0, 0, 0
    total = round(sum(x["value"] for x in portions), 3)
    covered, overlap = C.coverage([(date.fromisoformat(x["start"]), date.fromisoformat(x["end"])) for x in portions], t.periodMonth)
    t.draftValue, t.draftUnit = total, unit
    t.draftEvidenceIds = list(dict.fromkeys([*(t.draftEvidenceIds or []), *(x["evidenceId"] for x in portions)]))
    t.draftAiFields = {"origin": "ocr", "provider": provider, "documentIds": list(dict.fromkeys(x["documentId"] for x in portions)),
                       "evidenceId": portions[-1]["evidenceId"], "portions": portions, "fields": fields or {},
                       "coverage": {"days": covered, "monthDays": C.days_in(t.periodMonth), "overlap": overlap}}
    return total, covered, overlap


async def clear_drafts(db: AsyncSession, doc: EsgDocument) -> None:
    """Take this document's shares out of the drafts it made, before it is read or checked again."""
    for d in doc.draftsJson or []:
        if not d.get("taskId") or d.get("state") not in LIVE:
            continue
        t = await db.get(M.EsgDataTask, d["taskId"])
        if t is None or t.partition != doc.partition or t.status not in (M.TASK_OPEN, M.TASK_RETURNED):
            continue
        ai = t.draftAiFields or {}
        if ai.get("origin") != "ocr":
            continue
        rest = [p for p in ai.get("portions") or [] if p["documentId"] != doc.id]
        t.draftEvidenceIds = [e for e in t.draftEvidenceIds or [] if e != doc.evidenceId or any(p["evidenceId"] == e for p in rest)]
        _write_portions(t, rest, t.draftUnit, ai.get("provider"), ai.get("fields"))
    doc.draftsJson = []


async def apply_drafts(db: AsyncSession, doc: EsgDocument, tg: list[Target]) -> tuple[list[dict], list[dict]]:
    """Put this document's share of each month into the month's task as a draft. Other bills' shares stay."""
    await clear_drafts(db, doc)
    drafts, notes = [], []
    if not doc.plantId:
        return drafts, notes
    for t in tg:
        meta = METRIC_BY_CODE[t.metric_code]
        try:
            value = to_canonical(t.value, t.unit, meta["unit"]).value
        except UnitError:
            value = t.value
        conf, corrected, checked = _portion_conf(doc, t)
        for p in C.split_by_month(t.start, t.end, value):
            task = (await db.execute(select(M.EsgDataTask).where(M.EsgDataTask.partition == doc.partition, M.EsgDataTask.plantId == doc.plantId,
                                                                 M.EsgDataTask.metricCode == t.metric_code, M.EsgDataTask.periodMonth == p.month))).scalar_one_or_none()
            period = (await db.execute(select(M.EsgReportingPeriod).where(M.EsgReportingPeriod.partition == doc.partition,
                                                                          M.EsgReportingPeriod.periodMonth == p.month))).scalar_one_or_none()
            d = {"metricCode": t.metric_code, "month": p.month.isoformat(), "start": p.start.isoformat(), "end": p.end.isoformat(), "days": p.days,
                 "monthDays": p.month_days, "value": p.value, "unit": meta["unit"], "taskId": task.id if task else None}
            if task is None:
                d["state"] = "no_task"
            elif period is None or period.status in (M.PERIOD_LOCKED, M.PERIOD_RESTATED):
                d["state"] = "closed"
                notes.append(C.check("PERIOD_CLOSED", C.WARN, f"{month_label(p.month)} is closed, so its {p.days} days of this document are left out.",
                                     month=p.month.isoformat()))
            elif task.status not in (M.TASK_OPEN, M.TASK_RETURNED):
                d["state"] = "done"
            elif task.draftValue is not None and (task.draftAiFields or {}).get("origin") != "ocr":
                d["state"] = "typed"  # a value was typed in; confirming the bill does not overwrite it
            else:
                ai = task.draftAiFields or {}
                portions = [x for x in ai.get("portions") or [] if x["documentId"] != doc.id] + [{
                    "documentId": doc.id, "evidenceId": doc.evidenceId, "name": doc.originalName, "start": p.start.isoformat(), "end": p.end.isoformat(),
                    "days": p.days, "value": p.value, "valueField": t.value_field, "confidence": conf, "corrected": corrected, "checked": checked}]
                total, covered, overlap = _write_portions(task, portions, meta["unit"], doc.provider, flat_fields(doc))
                d.update(state="complete" if covered == p.month_days and not overlap else "partial", total=total, covered=covered, overlap=overlap,
                         bills=len(portions))
                if overlap:
                    notes.append(C.check("OVERLAP", C.WARN, f"{overlap} days of {month_label(p.month)} are covered by two documents. "
                                                            "Check that the same bill was not uploaded twice in different files.", month=p.month.isoformat()))
            drafts.append(d)
    return drafts, notes


def record_ai(t: M.EsgDataTask, override: dict | None = None) -> dict:
    """What a record filled from bills carries: the fields read, and ``metricValue``, what the bills say for this month."""
    d = t.draftAiFields or {}
    fields = {k: dict(v) for k, v in (d.get("fields") or {}).items()}
    for k, v in (override or {}).items():
        if k in fields and isinstance(v, dict):
            fields[k].update({x: v[x] for x in ("corrected", "checked") if x in v})
    portions = d.get("portions") or []
    if portions:
        fields["metricValue"] = {"value": round(sum(p["value"] for p in portions), 3), "unit": t.draftUnit,
                                 "confidence": min(p.get("confidence", 0.0) for p in portions),
                                 "corrected": any(p.get("corrected") for p in portions), "checked": all(p.get("checked") for p in portions)}
    for k, v in fields.items():
        v.setdefault("label", field_label(k))
    return {"fields": fields, "provider": d.get("provider"), "documentIds": d.get("documentIds") or [], "portions": portions,
            "coverage": d.get("coverage")}


# ── reading the document back ───────────────────────────────────────────────
async def live_drafts(db: AsyncSession, doc: EsgDocument) -> list[dict]:
    """The stored drafts with what happened since: submitted, approved, or another bill completing the month."""
    out = []
    tasks = {t.id: t for t in (await db.execute(select(M.EsgDataTask).where(M.EsgDataTask.id.in_([d["taskId"] for d in doc.draftsJson or [] if d.get("taskId")])))).scalars()}
    names = await user_names(db, {t.assigneeId for t in tasks.values()})
    for d in doc.draftsJson or []:
        d = dict(d)
        meta = METRIC_BY_CODE.get(d["metricCode"], {})
        d.update(metricName=meta.get("name"), nameHi=meta.get("nameHi"), nameKn=meta.get("nameKn"), nameTa=meta.get("nameTa"),
                 monthLabel=month_label(date.fromisoformat(d["month"])))
        t = tasks.get(d.get("taskId") or "")
        if t is not None:
            d.update(assigneeId=t.assigneeId, assigneeName=names.get(t.assigneeId), taskStatus=t.status)
            if t.status in (M.TASK_SUBMITTED, M.TASK_APPROVED) and t.currentRecordId:
                rec = await db.get(M.EsgActivityRecord, t.currentRecordId)
                mine = rec is not None and doc.id in ((rec.aiFieldsJson or {}).get("documentIds") or [])
                d.update(state=("approved" if t.status == M.TASK_APPROVED else "submitted") if mine else "done", recordId=rec.id if rec else None,
                         total=rec.value if rec else d.get("total"))
            elif d["state"] in LIVE and (t.draftAiFields or {}).get("origin") == "ocr":
                cov = (t.draftAiFields or {}).get("coverage") or {}
                d.update(total=t.draftValue, covered=cov.get("days"), overlap=cov.get("overlap"), bills=len((t.draftAiFields or {}).get("portions") or []),
                         state="complete" if cov.get("days") == d["monthDays"] and not cov.get("overlap") else "partial")
        out.append(d)
    return out


async def doc_out(db: AsyncSession, ctx: EsgCtx | None, doc: EsgDocument, *, brief: bool = False) -> dict:
    sites = await site_map(db, doc.partition)
    names = await user_names(db, {doc.uploadedById})
    dt = DOC_TYPES.get(doc.docType or "")
    site = sites.get(doc.plantId or "")
    base = {"id": doc.id, "name": doc.originalName, "status": doc.status, "busy": doc.status in DOC_BUSY, "error": doc.error,
            "errorCode": doc.errorCode, "channel": doc.channel, "createdAt": doc.createdAt.isoformat() if doc.createdAt else None,
            "uploadedById": doc.uploadedById, "uploadedBy": names.get(doc.uploadedById), "docType": doc.docType,
            "docTypeLabel": dt.label if dt else None, "issuer": doc.issuer, "site": {"id": site["id"], "code": site["code"], "name": site["name"]} if site else None,
            "pageCount": doc.pageCount, "evidenceId": doc.evidenceId, "mimeType": doc.mimeType}
    drafts = await live_drafts(db, doc)
    base["months"] = [{"metricCode": d["metricCode"], "month": d["month"], "state": d["state"]} for d in drafts]
    if brief:
        return base
    th = await low_threshold(db, doc.partition)
    fields = []
    for f in dt.fields if dt else []:
        cur = (doc.fieldsJson or {}).get(f.name) or {}
        fields.append({"name": f.name, "label": f.label, "kind": f.kind, "unit": cur.get("unit") or f.unit, "key": f.key, "value": cur.get("value"),
                       "original": cur.get("original"), "confidence": cur.get("confidence"), "page": cur.get("page"), "bbox": cur.get("bbox"),
                       "corrected": bool(cur.get("corrected")), "checked": bool(cur.get("checked")),
                       "low": cur.get("value") is not None and (cur.get("confidence") or 0) < th})
    locked = any(d["state"] in ("submitted", "approved") for d in drafts)
    can_edit = ctx is not None and doc.status in (DOC_DRAFTED, DOC_CONFIRMED) and not locked and (
        doc.uploadedById == ctx.user.id or ("ESG.ENTER" in ctx.perms and ctx.can_see_site(doc.plantId)))
    return {**base, "pages": [{"n": p["n"], "width": p["width"], "height": p["height"]} for p in doc.pagesJson or []],
            "docTypeChosen": doc.docTypeChosen, "classifyConfidence": doc.classifyConfidence, "provider": doc.provider, "model": doc.model,
            "promptVersions": doc.promptVersions, "fields": fields, "tod": doc.todJson or [], "checks": doc.checksJson or [], "drafts": drafts,
            "lowConfidence": th, "locked": locked, "canEdit": can_edit, "note": dt.note if dt else None,
            "confirmedAt": doc.confirmedAt.isoformat() if doc.confirmedAt else None, "siteHint": doc.siteHint,
            "docTypes": [{"code": c, "label": x.label} for c, x in DOC_TYPES.items()]}


# ── the contributor's confirmation ──────────────────────────────────────────
def _coerce(kind: str, raw: object, label: str) -> object:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    if kind == NUMBER:
        n = to_number(raw) if not isinstance(raw, (int, float)) else float(raw)
        if n is None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, {"message": f"{label}: enter a number.", "code": "BAD_FIELD"})
        return n
    if kind == DATE:
        d = to_date(str(raw))
        if d is None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, {"message": f"{label}: enter a date such as 15-06-2026.", "code": "BAD_FIELD"})
        return d.isoformat()
    return str(raw).strip()[:120]


async def save_fields(db: AsyncSession, ctx: EsgCtx, doc: EsgDocument, values: dict, checked: list[str], plant_id: str | None) -> list[str]:
    """Apply what the person typed and ticked, then check and draft again. Returns the fields they changed."""
    if doc.status not in (DOC_DRAFTED, DOC_CONFIRMED):
        raise HTTPException(status.HTTP_409_CONFLICT, "This document is still being read, or reading failed.")
    dt = DOC_TYPES[doc.docType]
    fields = {k: dict(v) for k, v in (doc.fieldsJson or {}).items()}
    changed = []
    for name, raw in (values or {}).items():
        spec = dt.field(name)
        if spec is None:
            continue
        new = _coerce(spec.kind, raw, spec.label)
        cur = fields.get(name) or {"unit": spec.unit, "confidence": None, "page": None, "bbox": None, "original": None}
        if as_text(spec.kind, new) != as_text(spec.kind, cur.get("value")):
            cur.update(value=new, corrected=as_text(spec.kind, new) != as_text(spec.kind, cur.get("original")))
            fields[name] = cur
            changed.append(name)
    if changed and any(d["state"] in ("submitted", "approved") for d in await live_drafts(db, doc)):
        raise HTTPException(status.HTTP_409_CONFLICT, "Values from this document are already submitted. Ask the reviewer to return the entry to change them.")
    for name in checked or []:
        if name in fields:
            fields[name]["checked"] = True
    doc.fieldsJson = fields
    if plant_id and plant_id != doc.plantId:
        need_site(ctx, plant_id)
        if plant_id not in await site_map(db, doc.partition):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Unknown site")
        doc.plantId = plant_id
    checks, tg = await evaluate(db, doc)
    drafts, notes = await apply_drafts(db, doc, tg)
    doc.checksJson, doc.targetsJson, doc.draftsJson = checks + notes, [_target_out(t) for t in tg], drafts
    return changed


async def confirm(db: AsyncSession, ctx: EsgCtx, doc: EsgDocument, values: dict, checked: list[str], plant_id: str | None,
                  submit: list[str]) -> list[dict]:
    from ..routers.core import file_record  # the same filing as a typed value

    changed = await save_fields(db, ctx, doc, values, checked, plant_id)
    weak = next((c for c in doc.checksJson or [] if c["code"] == "LOW_CONFIDENCE"), None)
    if weak:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, {"message": weak["message"], "code": "CHECK_FIELDS", "fields": weak["detail"]["fields"]})
    blocks = [c for c in doc.checksJson or [] if c["level"] == C.BLOCK]
    if blocks:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, {"message": blocks[0]["message"], "code": "BLOCKED", "checks": blocks})
    now = datetime.now(timezone.utc)
    first = doc.confirmedAt is None
    doc.status, doc.confirmedAt, doc.confirmedById = DOC_CONFIRMED, doc.confirmedAt or now, doc.confirmedById or ctx.user.id
    doc.draftsJson, _ = await apply_drafts(db, doc, _targets(doc))  # its shares now count as checked by a person
    if first:  # what was read against what was kept, once per document: the accuracy dashboard
        for spec in DOC_TYPES[doc.docType].fields:
            f = (doc.fieldsJson or {}).get(spec.name)
            if not f:
                continue
            ext, fin = as_text(spec.kind, f.get("original")), as_text(spec.kind, f.get("value"))
            db.add(EsgExtractionField(partition=doc.partition, documentId=doc.id, docType=doc.docType, issuer=doc.issuer, field=spec.name,
                                      extracted=ext, final=fin, confidence=f.get("confidence"), edited=ext != fin, provider=doc.provider,
                                      promptVersion=(doc.promptVersions or {}).get("extract"), confirmedById=ctx.user.id, confirmedAt=now))
    results = []
    drafts = {f"{d['metricCode']}|{d['month']}": d for d in await live_drafts(db, doc)}
    for key in dict.fromkeys(submit or []):
        d = drafts.get(key)
        if d is None or d["state"] not in LIVE:
            results.append({"key": key, "status": "skipped", "reason": "Nothing to submit for this month."})
            continue
        t = await db.get(M.EsgDataTask, d["taskId"])
        if t.assigneeId != ctx.user.id:
            results.append({"key": key, "status": "skipped", "reason": f"This entry is assigned to {d.get('assigneeName') or 'someone else'}."})
            continue
        period = await get_period(db, ctx.partition, t.periodMonth)
        if period.status in (M.PERIOD_LOCKED, M.PERIOD_RESTATED):
            results.append({"key": key, "status": "skipped", "reason": f"{d['monthLabel']} is closed."})
            continue
        ai = record_ai(t)
        waiting = [p["name"] for p in ai["portions"] if p["documentId"] != doc.id
                   and getattr(await db.get(EsgDocument, p["documentId"]), "status", None) != DOC_CONFIRMED]
        if waiting:
            results.append({"key": key, "status": "skipped",
                            "reason": f"Confirm {', '.join(dict.fromkeys(waiting))} first: it covers part of {d['monthLabel']}."})
            continue
        partial = d["state"] == "partial"
        note = f"Read from {', '.join(dict.fromkeys(p['name'] for p in ai['portions']))}"
        if partial:
            note += f"; the bills cover {d.get('covered')} of {d['monthDays']} days"
        rec, found, _ = await file_record(db, ctx, t, period, t.draftValue, t.draftUnit, note + ".", ai, origin="ocr",
                                          extraction_confidence=ai["fields"].get("metricValue", {}).get("confidence"), raw_hash=doc.sha256)
        results.append({"key": key, "status": "submitted", "recordId": rec.id, "partial": partial, "flags": [x.as_dict() for x in found]})
    await audit(db, ctx.partition, ctx.user, "DOCUMENT_CONFIRM", "EsgDocument", doc.id,
                {"changed": changed, "checked": checked, "submitted": [r["key"] for r in results if r["status"] == "submitted"]})
    return results


async def documents_for(db: AsyncSession, partition: str, ai_fields: dict | None) -> list[dict]:
    """The bills behind a record filled from bills: pages and boxes for the reviewer's viewer, and each bill's share of the month."""
    ids = (ai_fields or {}).get("documentIds") or []
    if not ids:
        return []
    docs = (await db.execute(select(EsgDocument).where(EsgDocument.partition == partition, EsgDocument.id.in_(ids)))).scalars().all()
    portions = {p["documentId"]: p for p in (ai_fields or {}).get("portions") or []}
    out = []
    for doc in sorted(docs, key=lambda d: ids.index(d.id)):
        dt = DOC_TYPES.get(doc.docType or "")
        fields = []
        for f in dt.fields if dt else []:
            cur = (doc.fieldsJson or {}).get(f.name)
            if cur and cur.get("value") is not None:
                fields.append({"name": f.name, "label": f.label, "kind": f.kind, "unit": cur.get("unit") or f.unit, "value": cur.get("value"),
                               "original": cur.get("original"), "confidence": cur.get("confidence"), "page": cur.get("page"),
                               "bbox": cur.get("bbox"), "corrected": bool(cur.get("corrected")), "key": f.key})
        out.append({"id": doc.id, "name": doc.originalName, "evidenceId": doc.evidenceId, "docType": doc.docType,
                     "docTypeLabel": dt.label if dt else None, "issuer": doc.issuer, "provider": doc.provider,
                     "promptVersions": doc.promptVersions, "pages": [{"n": p["n"], "width": p["width"], "height": p["height"]} for p in doc.pagesJson or []],
                     "fields": fields, "portion": portions.get(doc.id)})
    return out
