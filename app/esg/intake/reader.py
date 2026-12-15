"""Read one document: classify it, extract its fields, tidy what came back.

Used by the pipeline and by ``scripts.eval_ocr``. One call carries one
document of one tenant.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..ai.client import Image, ask
from ..ai.prompts.intake import CLASSIFY, extract_prompt
from . import offline as _offline  # noqa: F401 - registers the mock provider's readers
from .doctypes import DATE, DOC_TYPES, NUMBER
from .parse import to_date, to_number
from .pdf import TextLayer

PII_KEYS = re.compile(r"name|address|phone|mobile|email", re.I)


@dataclass
class Reading:
    doc_type: str
    issuer: str | None
    site_hint: str | None
    confidence: float
    fields: dict[str, dict] = field(default_factory=dict)
    tod: list[dict] = field(default_factory=list)
    call_ids: list[str] = field(default_factory=list)
    prompts: dict[str, str] = field(default_factory=dict)
    model: str | None = None


def mask(data: object) -> object:
    """What is stored of an answer: no personal names, addresses or contact details, whatever the model returned."""
    if isinstance(data, dict):
        return {k: ("[masked]" if PII_KEYS.search(k) and v not in (None, "") else mask(v)) for k, v in data.items()}
    if isinstance(data, list):
        return [mask(v) for v in data]
    return data


def _bbox(v: object) -> list[float] | None:
    if not isinstance(v, list) or len(v) != 4 or not all(isinstance(x, (int, float)) for x in v):
        return None
    x, y, w, h = (float(n) for n in v)
    if not (0 <= x <= 1 and 0 <= y <= 1 and 0 < w <= 1 and 0 < h <= 1):
        return None
    return [round(x, 4), round(y, 4), round(min(w, 1 - x), 4), round(min(h, 1 - y), 4)]


def tidy_field(kind: str, unit: str | None, raw: object, pages: int) -> dict | None:
    """One field in the shape every screen expects, or None when nothing usable was read."""
    if not isinstance(raw, dict):
        return None
    v = raw.get("value")
    if kind == NUMBER:
        v = to_number(v) if not isinstance(v, (int, float)) else float(v)
    elif kind == DATE:
        d = to_date(str(v)) if v not in (None, "") else None
        v = d.isoformat() if d else None
    else:
        v = str(v).strip() if v not in (None, "") else None
    if v is None:
        return None
    try:
        conf = max(0.0, min(1.0, float(raw.get("confidence") or 0)))
    except (TypeError, ValueError):
        conf = 0.0
    page = raw.get("page")
    page = page if isinstance(page, int) and 1 <= page <= max(pages, 1) else None
    return {"value": v, "unit": raw.get("unit") or unit, "confidence": round(conf, 3), "page": page, "bbox": _bbox(raw.get("bbox")) if page else None}


def tidy(code: str, raw: dict, pages: int) -> tuple[dict[str, dict], list[dict]]:
    dt = DOC_TYPES[code]
    raw_fields = raw.get("fields", raw) if isinstance(raw, dict) else {}
    fields = {}
    for f in dt.fields:
        t = tidy_field(f.kind, f.unit, raw_fields.get(f.name), pages)
        if t is not None:
            fields[f.name] = t
    tod = []
    for row in (raw.get("tod") or raw_fields.get("tod") or []) if dt.tod else []:
        t = tidy_field(NUMBER, "kWh", row, pages)
        if t is not None and isinstance(row, dict) and row.get("slot"):
            tod.append({"slot": str(row["slot"])[:60], **t})
    return fields, tod


async def classify(*, partition: str, provider: str, layers: list[TextLayer], images: list[bytes],
                   user_id: str | None = None, ref: tuple[str, str] | None = None) -> Reading:
    """What kind of document, and who issued it. The first two pages are enough."""
    a = await ask(CLASSIFY, partition=partition, provider=provider, text="Classify this document.", images=[Image(b) for b in images[:2]],
                  context={"layers": layers}, user_id=user_id, ref=ref, redact=mask)
    code = a.data.get("docType") or "UNKNOWN"
    try:
        conf = max(0.0, min(1.0, float(a.data.get("confidence") or 0)))
    except (TypeError, ValueError):
        conf = 0.0
    issuer = (str(a.data.get("issuer")).strip()[:60] or None) if a.data.get("issuer") else None
    hint = (str(a.data.get("siteHint")).strip()[:60] or None) if a.data.get("siteHint") else None
    return Reading(code if code in DOC_TYPES else "UNKNOWN", issuer, hint, conf, call_ids=[a.call_id],
                   prompts={"classify": CLASSIFY.id}, model=a.model)


async def extract(doc_type: str, *, partition: str, provider: str, layers: list[TextLayer], images: list[bytes], pages: int,
                  user_id: str | None = None, ref: tuple[str, str] | None = None) -> Reading:
    """The fields of a document whose kind is known, each with confidence, page and box."""
    p = extract_prompt(doc_type)
    a = await ask(p, partition=partition, provider=provider, text=f"Extract the fields of this {DOC_TYPES[doc_type].label.lower()}.",
                  images=[Image(b) for b in images], context={"layers": layers, "docType": doc_type}, user_id=user_id, ref=ref, redact=mask)
    fields, tod = tidy(doc_type, mask(a.data), pages)
    return Reading(doc_type, None, None, 1.0, fields, tod, [a.call_id], {"extract": p.id}, a.model)


async def read(*, partition: str, provider: str, layers: list[TextLayer], images: list[bytes], pages: int,
               user_id: str | None = None, ref: tuple[str, str] | None = None, doc_type: str | None = None) -> Reading:
    """Classify (unless a person chose the type) and extract. Raises ``AiError`` with a message fit for the user."""
    kw = dict(partition=partition, provider=provider, layers=layers, images=images, user_id=user_id, ref=ref)
    c = Reading(doc_type, None, None, 1.0) if doc_type else await classify(**kw)
    if c.doc_type not in DOC_TYPES:
        return c
    x = await extract(c.doc_type, pages=pages, **kw)
    return Reading(c.doc_type, c.issuer, c.site_hint, c.confidence, x.fields, x.tod, c.call_ids + x.call_ids,
                   {**c.prompts, **x.prompts}, c.model or x.model)
