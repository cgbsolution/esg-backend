"""The offline reader: the ``mock`` provider's stand-in for the classify and extract prompts.

It works only on PDFs with a text layer (generated bills, e-bills); a photo needs
Claude. It finds each field's printed caption and reads the value after it on the
same line, with the box around the value. Deterministic: same file, same answer.
"""

from __future__ import annotations

import re

from ..ai.client import offline
from .doctypes import CLASSIFY_ORDER, DATE, DISCOMS, DOC_TYPES, NUMBER, TOD_ROW, FieldSpec
from .parse import REF, clean_digits, to_date, to_number
from .pdf import TextLayer

# Between a caption and its value: spaces, a colon or dash, a unit in brackets, a currency sign.
_GAP = r"(?:[^\S\r\n]|[:=\-–]|\([^()\r\n]{0,16}\)|Rs\.?|INR|₹)*?"
_NUM_V = r"[-+]?[\dOo](?:[\d,.]|[Oo](?=[\d,.]|\b))*"
_DATE_V = r"\d{1,2}[-/. ](?:[\dOo]{1,2}|[A-Za-z]{3,9})[-/. ][\dOo]{2,4}"
_RANGE_SEP = r"[^\S\r\n]*(?:to|till|-|–)[^\S\r\n]*"

CONF_CLEAN, CONF_ALT_LABEL, CONF_REPAIRED, CONF_TEXT = 0.97, 0.93, 0.62, 0.95


def _value_rx(spec: FieldSpec) -> str:
    if spec.pattern:
        return spec.pattern
    return {NUMBER: _NUM_V, DATE: _DATE_V}.get(spec.kind, REF)


def _coerce(spec: FieldSpec, raw: str) -> tuple[object, bool]:
    """The value, and whether a scanning slip had to be undone to get it."""
    raw = raw.strip().rstrip(".,")
    if spec.kind == NUMBER:
        s, fixed = clean_digits(raw)
        return to_number(s), fixed
    if spec.kind == DATE:
        s, fixed = clean_digits(raw)
        d = to_date(s)
        return (d.isoformat() if d else None), fixed
    return raw, False


def _found(layer: TextLayer, i: int, j: int, value: object, conf: float, unit: str | None) -> dict:
    return {"value": value, "unit": unit, "confidence": conf, "page": layer.page, "bbox": layer.bbox(i, j)}


def read_field(layers: list[TextLayer], spec: FieldSpec) -> dict | None:
    vrx = re.compile(_GAP + r"(" + _value_rx(spec) + r")", re.I if spec.kind != "text" or spec.pattern else 0)
    for rank, label in enumerate(spec.labels):
        lrx = re.compile(r"(?<![A-Za-z])" + label + r"(?![A-Za-z])", re.I)
        for layer in layers:
            for m in lrx.finditer(layer.text):
                v = vrx.match(layer.text, m.end())
                if not v:
                    continue
                value, fixed = _coerce(spec, v.group(1))
                if value is None or value == "":
                    continue
                conf = CONF_REPAIRED if fixed else (CONF_TEXT if spec.kind == "text" else CONF_CLEAN if rank == 0 else CONF_ALT_LABEL)
                return _found(layer, v.start(1), v.end(1), value, conf, spec.unit)
    return None


def _range_end(layers: list[TextLayer], start: dict | None) -> dict | None:
    """"Billing period: 16-05-2026 to 15-06-2026": the second date, when the first was read from such a line."""
    if not start:
        return None
    layer = next(lr for lr in layers if lr.page == start["page"])
    rx = re.compile(r"(" + _DATE_V + r")" + _RANGE_SEP + r"(" + _DATE_V + r")", re.I)
    for m in rx.finditer(layer.text):
        first = to_date(clean_digits(m.group(1))[0])
        if first and first.isoformat() == start["value"]:
            s, fixed = clean_digits(m.group(2))
            d = to_date(s)
            if d:
                return _found(layer, m.start(2), m.end(2), d.isoformat(), CONF_REPAIRED if fixed else CONF_CLEAN, None)
    return None


def read_tod(layers: list[TextLayer]) -> list[dict]:
    out = []
    for layer in layers:
        for m in TOD_ROW.finditer(layer.text):
            v = to_number(m.group(2))
            if v is not None:
                slot = re.sub(r"\s+", " ", m.group(1)).strip()
                out.append({"slot": slot, "value": v, "unit": "kWh", "confidence": 0.95, "page": layer.page, "bbox": layer.bbox(m.start(2), m.end(2))})
    return out


def _upper(layers: list[TextLayer]) -> str:
    return "\n".join(lr.text for lr in layers).upper()


def _header(layers: list[TextLayer]) -> str | None:
    for line in (layers[0].text.splitlines() if layers else []):
        s = line.strip()
        if s and "SYNTHETIC" not in s.upper() and len(s) <= 80:
            return s[:60]
    return None


@offline("intake.classify")
def classify(ctx: dict) -> dict:
    layers: list[TextLayer] = ctx.get("layers") or []
    if not layers or not "".join(lr.text for lr in layers).strip():
        return {"docType": "UNKNOWN", "issuer": None, "siteHint": None, "confidence": 0.0}
    text = _upper(layers)
    code = next((c for c in CLASSIFY_ORDER if re.search(DOC_TYPES[c].keywords, text)), "UNKNOWN")
    issuer = next((k for k, rx in DISCOMS.items() if re.search(rx, text)), None) if code == "ELECTRICITY_BILL" else None
    return {"docType": code, "issuer": issuer or _header(layers), "siteHint": None, "confidence": 0.92 if code != "UNKNOWN" else 0.2}


def extract(ctx: dict) -> dict:
    layers: list[TextLayer] = ctx.get("layers") or []
    dt = DOC_TYPES[ctx["docType"]]
    fields: dict[str, dict | None] = {f.name: read_field(layers, f) for f in dt.fields}
    if fields.get("periodStart") and not fields.get("periodEnd"):
        fields["periodEnd"] = _range_end(layers, fields["periodStart"])
    return {"fields": fields, "tod": read_tod(layers) if dt.tod else []}


for _code in DOC_TYPES:
    offline(f"intake.extract.{_code}")(extract)
