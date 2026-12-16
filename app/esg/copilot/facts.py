"""The facts a turn's tools returned, and the check that keeps the answer to them.

Every figure a tool returns is registered here and given a citation, ``C1``, ``C2`` … The model
must cite each number it writes. After it answers:

* a number that matches no figure the tools returned is taken out and replaced by "—", and the
  answer ends with "Could not verify …";
* a number that matches a figure but carries no citation in its sentence gets that figure's
  citation added, so every number shown links to where it came from;
* citations the tools never gave are dropped.

A number matches a figure when the figure, rounded to the digits the number shows, is that
number (also counting lakh, crore, thousand and million, and a sign written as a word).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

UNIT_WORDS = {"thousand": 10 ** 3, "lakh": 10 ** 5, "lakhs": 10 ** 5, "million": 10 ** 6, "crore": 10 ** 7, "crores": 10 ** 7}
# Small numbers that name things rather than measure them: Scope 2, Category 1, Principle 6, P6.
NAMING_WORDS = {"scope", "scopes", "category", "categories", "cat", "principle", "section", "step", "tier", "mission", "objective",
                "question", "indicator", "phase", "part", "level", "rank", "unit", "site", "site-", "round", "version", "essential",
                "leadership", "no", "number", "item", "page", "table", "annexure", "gri", "rule"}
MONTHS = "january|february|march|april|may|june|july|august|september|october|november|december|jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec"
NUM = re.compile(r"(?<![\w.\-/\[])([-−]?\d{1,3}(?:,\d{2,3})+(?:\.\d+)?|[-−]?\d+(?:\.\d+)?)(?![\w\]]|[.,]\d)")
CITE = re.compile(r"\[(C\d+)\]")
UNIT_AFTER = re.compile(r"(?:\s?%|\s(?:thousand|lakhs?|million|crores?|tCO2e/₹ crore|tCO2e|kgCO2e/kWh|kgCO2e/piece|kgCO2e|kWh|MWh|GJ|kL|pcs|pieces|t|L)\b)")
SKIP = [
    re.compile(r"FY\s?\d{4}\s?[-–]\s?\d{2,4}", re.I),                    # FY 2025-26
    re.compile(r"\b\d{4}-\d{2}(?:-\d{2})?\b"),                            # 2025-04, 2025-04-01
    re.compile(rf"\b(?:{MONTHS})\.?\s+\d{{4}}\b", re.I),                  # April 2025
    re.compile(rf"\b\d{{1,2}}\s+(?:{MONTHS})\b", re.I),                   # 15 April
    re.compile(r"\[C\d+\]"),                                              # citations
    re.compile(r"\b[A-Z]{1,6}-[A-Z]{0,3}\d+\b"),                          # site codes KTW-S05, P-001
    re.compile(r"\b[A-Za-z]+\d+[A-Za-z0-9]*\b"),                          # P6, S05, M1, ISO14001
    re.compile(r"^\s*\d+[.)]\s", re.M),                                   # list markers
    re.compile(r"\b[0-9a-f]{8,64}\b"),                                    # hashes
]


@dataclass
class Fact:
    ref: str
    label: str
    value: float | str | None
    unit: str | None
    href: str | None
    kind: str  # result | record | factor | derived | run | count | other
    meta: dict = field(default_factory=dict)

    def out(self) -> dict:
        return {"ref": self.ref, "label": self.label, "value": self.value, "unit": self.unit, "href": self.href, "kind": self.kind, **self.meta}


class Facts:
    """The figures of one turn, numbered in the order the tools returned them."""

    def __init__(self) -> None:
        self.items: list[Fact] = []
        self.loose: list[float] = []  # numbers tools returned that are not facts of their own (counts, years)

    def add(self, label: str, value, unit: str | None = None, href: str | None = None, kind: str = "result", **meta) -> str:
        if isinstance(value, float):
            value = round(value, 6)
        f = Fact(f"C{len(self.items) + 1}", label, value, unit, href, kind, {k: v for k, v in meta.items() if v is not None})
        self.items.append(f)
        return f.ref

    def note(self, *values) -> None:
        for v in values:
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                self.loose.append(float(v))

    def absorb(self, out) -> None:
        """Every number a tool returned, also inside its text (an anomaly's explanation, a note),
        counts as returned; only the figures registered with ``add`` carry a citation."""
        if isinstance(out, dict):
            for v in out.values():
                self.absorb(v)
        elif isinstance(out, list):
            for v in out:
                self.absorb(v)
        elif isinstance(out, str):
            for m in NUM.finditer(out):
                p = _parse(m.group(1))
                if p:
                    self.loose.append(float(p[0]))
        else:
            self.note(out)

    def by_ref(self) -> dict[str, Fact]:
        return {f.ref: f for f in self.items}

    def numbers(self) -> list[tuple[float, str | None]]:
        out: list[tuple[float, str | None]] = []
        for f in self.items:
            if isinstance(f.value, (int, float)) and not isinstance(f.value, bool):
                out.append((float(f.value), f.ref))
        out += [(v, None) for v in self.loose]
        return out


def _parse(tok: str) -> tuple[Decimal, int] | None:
    t = tok.replace(",", "").replace("−", "-")
    try:
        d = Decimal(t)
    except InvalidOperation:
        return None
    places = len(t.split(".")[1]) if "." in t else 0
    return d, places


def _skipped(text: str) -> list[tuple[int, int]]:
    spans = []
    for rx in SKIP:
        spans += [m.span() for m in rx.finditer(text)]
    return spans


def _naming(text: str, start: int) -> bool:
    before = text[:start].rstrip()
    m = re.search(r"([A-Za-z\-]+)\.?$", before)
    return bool(m and m.group(1).lower().rstrip("-") in NAMING_WORDS)


def _year(d: Decimal, places: int, tok: str) -> bool:
    return places == 0 and "," not in tok and 1990 <= d <= 2100


def _matches(d: Decimal, places: int, scale: int, candidates: list[tuple[float, str | None]]) -> str | None | bool:
    """None when nothing the tools returned matches. Otherwise the citation to add, but only when
    exactly one cited figure matches and nothing else does; True when the number is matched but
    which figure it is cannot be told (a 1 or a 6 can be many things)."""
    q = Decimal(1).scaleb(-places)
    refs: set[str] = set()
    loose = False
    for v, ref in candidates:
        vv = Decimal(str(v)) / scale
        if any(x.quantize(q, rounding=ROUND_HALF_UP) in (d, abs(d)) for x in (vv, abs(vv))):
            if ref:
                refs.add(ref)
            else:
                loose = True
    if not refs and not loose:
        return None
    return next(iter(refs)) if len(refs) == 1 and not loose else True


@dataclass
class Checked:
    text: str
    removed: list[str]
    cited: list[str]


def check(text: str, facts: Facts) -> Checked:
    """Keep the answer to the tools' figures; see the module notes."""
    known = facts.by_ref()
    # citations nobody gave go first
    text = CITE.sub(lambda m: m.group(0) if m.group(1) in known else "", text)
    skip = _skipped(text)
    candidates = facts.numbers()
    removed: list[str] = []
    edits: list[tuple[int, int, str]] = []  # (start, end, replacement)
    adds: list[tuple[int, str]] = []  # (sentence end, citation to add)
    nums = [m for m in NUM.finditer(text)
            if not any(a <= m.start(1) < b for a, b in skip) and not _naming(text, m.start(1)) and _parse(m.group(1))
            and not _year(*_parse(m.group(1)), m.group(1))]
    for i, m in enumerate(nums):
        s, e = m.span(1)
        d, places = _parse(m.group(1))
        after = text[e:e + 12].lower()
        w = re.match(r"\s*(thousand|lakhs?|million|crores?)\b", after)
        scale = UNIT_WORDS[w.group(1)] if w else 1
        found = _matches(d, places, scale, candidates)
        if found is None and scale != 1:
            found = _matches(d, places, 1, candidates)
        if found is None:
            removed.append(m.group(1))
            edits.append((s, e, "—"))
            continue
        # this number's own stretch: up to the next number or the end of its sentence
        end = len(text)
        mm = re.search(r"[.;\n](?:\s|$)", text[e:])
        if mm:
            end = e + mm.start()
        if i + 1 < len(nums):
            end = min(end, nums[i + 1].start(1))
        if not CITE.search(text[e:end + 1]) and isinstance(found, str):
            u = UNIT_AFTER.match(text, e)
            adds.append((u.end() if u else e, f" [{found}]"))
    # apply from the end so positions hold
    ops = [(a, b, r) for a, b, r in edits] + [(a, a, r) for a, r in adds]
    for a, b, r in sorted(ops, key=lambda o: (o[0], o[1]), reverse=True):
        text = text[:a] + r + text[b:]
    if removed:
        n = len(removed)
        text = text.rstrip() + ("\n\nCould not verify: " + ("one figure was taken out because no look-up returned it." if n == 1
                                                          else f"{n} figures were taken out because no look-up returned them."))
    cited = []
    for ref in CITE.findall(text):
        if ref not in cited:
            cited.append(ref)
    return Checked(text, removed, cited)
