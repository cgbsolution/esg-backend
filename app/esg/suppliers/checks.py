"""Checks on a supplier's answers, and the data-quality score on their scorecard.

Pure and deterministic, like ``quality.anomaly``: everything is passed in. The
rules are the WS1 rules where they carry over to a yearly answer (a negative
value, an impossible one, a zero after a non-zero year, a thousandfold jump), the
year-on-year and peer comparisons that replace month-on-month ones, the evidence
rules, and the site-audit contradiction that existed before the portal.
"""

from __future__ import annotations

import math
import statistics
from dataclasses import dataclass, field

from ..formatting import num
from . import templates as T

RULES_VERSION = "s1"
BLOCK, WARN = "BLOCK", "WARN"

RULES = {
    "NEGATIVE": ("Negative value", BLOCK, None),
    "PHYSICAL_BOUND": ("Outside what is possible", BLOCK, None),
    "UNIT_MISMATCH": ("Unit does not fit the question", BLOCK, None),
    "ZERO_WHERE_HISTORY": ("Zero after a non-zero year", BLOCK, None),
    "ORDER_OF_MAGNITUDE": ("Order of magnitude off", BLOCK, 10.0),
    "YOY_CHANGE": ("Change vs last year", WARN, 35.0),
    "PEER_OUTLIER": ("Unusual among similar suppliers", WARN, 3.5),
    "EVIDENCE_MISSING": ("Evidence missing", WARN, None),
    "DUPLICATE_EVIDENCE": ("Evidence used twice", BLOCK, None),
    "AUDIT_CONTRADICTION": ("Contradicts the site audit", BLOCK, None),
}
MIN_PEERS = 5


@dataclass
class Answer:
    code: str
    numeric: float | None = None  # canonical unit
    text: str | None = None
    unit: str | None = None  # as entered
    evidence_sha: str | None = None


@dataclass
class Context:
    """Everything the rules need beyond the answers themselves."""

    defn: dict
    last_year: dict[str, Answer] = field(default_factory=dict)
    peers: dict[str, list[float]] = field(default_factory=dict)  # code -> same-category suppliers' values this year
    audit_ncs: list[dict] = field(default_factory=list)  # {"area", "note"} of NCs in the partner's site audit
    audit_ref: str = ""
    audit_date: str = ""
    shared_evidence: dict[str, str] = field(default_factory=dict)  # sha -> where else it is attached
    thresholds: dict[str, float] = field(default_factory=dict)


@dataclass
class Finding:
    code: str
    rule: str
    severity: str
    explanation: str
    observed: float | None = None
    low: float | None = None
    high: float | None = None
    suggestion: dict | None = None

    def as_dict(self) -> dict:
        return {"questionCode": self.code, "ruleCode": self.rule, "severity": self.severity, "explanation": self.explanation,
                "observed": self.observed, "expectedLow": self.low, "expectedHigh": self.high, "suggestion": self.suggestion}


def _th(ctx: Context, rule: str) -> float:
    return ctx.thresholds.get(rule, RULES[rule][2])


def _u(q: dict) -> str:
    return q.get("unit") or ""


def _v(x: float, q: dict) -> str:
    u = _u(q)
    return f"{num(x, 2)}{'' if u == '%' else ' '}{u}".strip()


def contradiction(q: dict, text: str | None, ncs: list[dict], ref: str = "", when: str = "") -> str | None:
    """The note when a Yes contradicts a non-conformity found in an area this question covers: by the site
    audit, or (WS4) by ZDHC screening of the supplier's chemicals or a failed wastewater test, which say so in ``by``."""
    if q.get("kind") != "yesno" or T.answered_yes(text) is not True:
        return None
    for f in ncs:
        if f.get("area") in (q.get("auditAreas") or []):
            who = f.get("by") or f"Site audit {ref} ({when or 'date n/a'})"
            return (f"{who} recorded a non-conformance in {f.get('area')}: {str(f.get('note', '')).rstrip('.')}. "
                    f"The supplier answered \"{(text or '').strip()[:120].rstrip('.')}\".")
    return None


def evaluate(answers: dict[str, Answer], ctx: Context) -> list[Finding]:
    """Findings on one submission, in question order."""
    out: list[Finding] = []
    plain = {c: {"answer": a.text, "numericValue": a.numeric} for c, a in answers.items()}
    for q in T.questions(ctx.defn):
        a = answers.get(q["code"])
        if a is None or not T.visible(q, plain):
            continue
        c = q["code"]
        if q["kind"] in ("number", "percent") and a.numeric is not None:
            out += _numeric(q, a, ctx)
        if a.unit and q["kind"] == "number" and a.unit not in (q.get("units") or [q.get("unit")]):
            out.append(Finding(c, "UNIT_MISMATCH", BLOCK, f"{a.unit} is not a unit of this question; it takes {', '.join(q.get('units') or [_u(q)])}."))
        note = contradiction(q, a.text, ctx.audit_ncs, ctx.audit_ref, ctx.audit_date)
        if note:
            out.append(Finding(c, "AUDIT_CONTRADICTION", BLOCK, note))
        rule = q.get("evidence", "none")
        if not a.evidence_sha and (rule == "optional" and q["kind"] != "file" and q.get("required") or T.needs_evidence(q, a.text)):
            out.append(Finding(c, "EVIDENCE_MISSING", WARN, "No document is attached to support this answer."))
        if a.evidence_sha and a.evidence_sha in ctx.shared_evidence:
            out.append(Finding(c, "DUPLICATE_EVIDENCE", BLOCK,
                               f"The same file is already attached to {ctx.shared_evidence[a.evidence_sha]}."))
    order = {q["code"]: i for i, q in enumerate(T.questions(ctx.defn))}
    out.sort(key=lambda f: (order.get(f.code, 999), 0 if f.severity == BLOCK else 1, f.rule))
    return out


def _numeric(q: dict, a: Answer, ctx: Context) -> list[Finding]:
    c, v, out = q["code"], a.numeric, []
    if v < 0:
        return [Finding(c, "NEGATIVE", BLOCK, f"{_v(v, q)} is below zero; this figure cannot be negative.", v, 0, None)]
    hi = q.get("max")
    if hi is not None and v > hi:
        out.append(Finding(c, "PHYSICAL_BOUND", BLOCK, f"{_v(v, q)} is above {_v(hi, q)}, the most this answer can be.", v, q.get("min"), hi))
    last = ctx.last_year.get(c)
    lv = last.numeric if last else None
    if lv is not None:
        if v == 0 and lv > 0:
            out.append(Finding(c, "ZERO_WHERE_HISTORY", BLOCK, f"0 this year after {_v(lv, q)} last year.", v, lv, lv))
        elif lv > 0 and v > 0:
            k = _th(ctx, "ORDER_OF_MAGNITUDE")
            ratio = v / lv
            if ratio >= k or ratio <= 1 / k:
                low, high = lv / k, lv * k
                f = Finding(c, "ORDER_OF_MAGNITUDE", BLOCK,
                            f"{_v(v, q)} is {num(ratio, 1) if ratio >= 1 else num(1 / ratio, 1)} times "
                            f"{'last year' if ratio >= 1 else 'below last year'} ({_v(lv, q)}).", v, low, high)
                for mult, why in ((0.001, "entered in kg instead of tonnes?"), (1000, "entered in tonnes instead of kg?")):
                    if q["kind"] == "number" and low <= v * mult <= high:
                        f.suggestion = {"value": round(v * mult, 6), "unit": _u(q), "why": why}
                        f.explanation += f" Possible unit error: {_v(v * mult, q)} would be in line ({why})."
                        break
                out.append(f)
            else:
                pct = (v - lv) * 100 / lv
                if abs(pct) > _th(ctx, "YOY_CHANGE"):
                    out.append(Finding(c, "YOY_CHANGE", WARN, f"{'Up' if pct > 0 else 'Down'} {num(abs(pct), 1)}% on last year "
                                                                f"({_v(lv, q)} → {_v(v, q)}).", v, lv, lv))
    peers = [p for p in ctx.peers.get(c, []) if p is not None and p > 0]
    if v > 0 and len(peers) >= MIN_PEERS:
        z = robust_z(math.log(v), [math.log(p) for p in peers])
        if z is not None and abs(z) > _th(ctx, "PEER_OUTLIER"):
            med = statistics.median(peers)
            out.append(Finding(c, "PEER_OUTLIER", WARN, f"{_v(v, q)} is far {'above' if z > 0 else 'below'} similar suppliers "
                                                         f"(median {_v(med, q)} across {len(peers)}).", v, min(peers), max(peers)))
    return out


def robust_z(x: float, sample: list[float]) -> float | None:
    if len(sample) < 3:
        return None
    med = statistics.median(sample)
    mad = statistics.median([abs(s - med) for s in sample])
    if mad == 0:
        return None
    return 0.6745 * (x - med) / mad


def worst(findings: list[Finding] | list[dict]) -> str | None:
    sev = {f.severity if isinstance(f, Finding) else f["severity"] for f in findings}
    return BLOCK if BLOCK in sev else WARN if WARN in sev else None


# ── scorecard ───────────────────────────────────────────────────────────────
def dqi(defn: dict, answers: dict[str, dict], *, accepted: bool, verified: bool, evidence_share: float) -> dict:
    """GHG Protocol data-quality indicators for a supplier's submission, 1 (best) to 5.

    Technology and geography are 1 because the answer is about the supplier's own
    facilities; time is 1 because it is asked for the reporting year. Completeness
    follows the share of required answers given; reliability follows verification,
    evidence and whether we have accepted the answers."""
    done, asked = T.completeness(defn, answers)
    share = done / asked if asked else 0.0
    completeness = 1 if share >= 1 else 2 if share >= 0.9 else 3 if share >= 0.75 else 4 if share >= 0.5 else 5
    reliability = 1 if verified and accepted else 2 if accepted and evidence_share >= 0.5 else 3 if accepted or evidence_share >= 0.5 else 4
    parts = {"technology": 1, "temporal": 1, "geographical": 1, "completeness": completeness, "reliability": reliability}
    return {"score": round(sum(parts.values()) / len(parts), 2), "parts": parts, "completenessPct": round(share * 100, 1)}
