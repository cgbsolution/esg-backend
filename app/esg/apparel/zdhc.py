"""ZDHC chemistry (WS4): the conformance list a company uploads, screening of site and supplier
chemical inventories against it, supplier wastewater tests against the ZDHC limits, and the
findings this raises on a supplier.

Screening an inventory line (the restricted-substance list is read as substance groups, see ``rsl``):

1. a CAS number of a group on the MRSL (or RSL), tested above the group's limit (or present at all,
   when the limit is zero) → ``NON_CONFORMANT``, whatever the product list says;
2. the product on the conformance list as not conformant, or its conformance expired → ``NON_CONFORMANT``;
3. a group CAS number without a tested concentration → ``NEEDS_TEST``;
4. else, with a conformance list uploaded: the product on it at level 1–3 → ``CONFORMANT`` (with the
   level); not on it → ``NOT_FOUND``;
5. else (no list): a CAS number not on the lists, or tested within the limit → ``CONFORMANT``; no CAS
   number → ``UNSCREENED``.

A supplier's non-conformant or not-found products, and its wastewater parameters over the limit,
become non-conformities on the supplier (``ValueChainPartner.auditFindingSummary``), in the areas
the questionnaire's chemistry questions name. The existing audit-contradiction check then reads
them: a supplier answering "Yes" to MRSL conformance with a product not on the list is a blocking
contradiction, as a "Yes" to wastewater compliance is after a failed test.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import models as M
from ..access import EsgCtx, audit, fy_of
from ..formatting import day, num
from ..models_apparel import (C_CONFORMANT, C_NON_CONFORMANT, C_NOT_FOUND, C_UNSCREENED, EsgSupplierChemical, EsgSupplierWwTest, EsgZdhcList,
                              EsgZdhcProduct, EsgZdhcWwLimit)
from . import rsl

# A restricted-substance group's CAS number is on the line but no lab result says how much.
C_NEEDS_TEST = "NEEDS_TEST"
CONFORMANCES = (C_CONFORMANT, C_NOT_FOUND, C_NON_CONFORMANT, C_NEEDS_TEST, C_UNSCREENED)
# Substance check of a matched line.
ABOVE_LIMIT, WITHIN_LIMIT, NEEDS_TEST = "ABOVE_LIMIT", "WITHIN_LIMIT", "NEEDS_TEST"

LEVELS = ("LEVEL_1", "LEVEL_2", "LEVEL_3")
NOT_CONFORMANT = "NOT_CONFORMANT"
FINDING_SOURCES = ("ZDHC", "ZDHC_WASTEWATER")
CHEM_AREA, WW_AREA = "Chemical management", "Wastewater"

# ── wastewater limits ───────────────────────────────────────────────────────
_T3 = "ZDHC Wastewater Guidelines V2.2 (September 2024), Table 3 (conventional parameters and anions), textile, foundational limit"
_T2 = "ZDHC Wastewater Guidelines V2.2 (September 2024), Table 2 (heavy metals), textile, foundational limit"
# (parameter, unit, min, max, citation). Read from the guideline's text; the company can change them.
LIMITS: list[tuple[str, str, float | None, float | None, str]] = [
    ("pH", "pH", 6.0, 9.0, _T3), ("Temperature difference", "°C", None, 15.0, _T3 + " (direct discharge)"),
    ("TSS", "mg/L", None, 50.0, _T3), ("COD", "mg/L", None, 150.0, _T3), ("BOD5", "mg/L", None, 30.0, _T3),
    ("Ammonium-N", "mg/L", None, 10.0, _T3), ("Total nitrogen", "mg/L", None, 20.0, _T3), ("Total phosphorus", "mg/L", None, 3.0, _T3),
    ("AOX", "mg/L", None, 3.0, _T3), ("Oil and grease", "mg/L", None, 10.0, _T3), ("Total phenols", "mg/L", None, 0.5, _T3),
    ("Colour (436 nm)", "m⁻¹", None, 7.0, _T3), ("Colour (525 nm)", "m⁻¹", None, 5.0, _T3), ("Colour (620 nm)", "m⁻¹", None, 3.0, _T3),
    ("E. coli", "MPN/100 mL", None, 126.0, _T3), ("Total cyanide", "mg/L", None, 0.2, _T3), ("Sulphide", "mg/L", None, 0.5, _T3),
    ("Antimony", "mg/L", None, 0.1, _T2), ("Arsenic", "mg/L", None, 0.05, _T2), ("Cadmium", "mg/L", None, 0.1, _T2),
    ("Total chromium", "mg/L", None, 0.2, _T2), ("Chromium (VI)", "mg/L", None, 0.05, _T2), ("Cobalt", "mg/L", None, 0.05, _T2),
    ("Copper", "mg/L", None, 1.0, _T2), ("Lead", "mg/L", None, 0.1, _T2), ("Mercury", "mg/L", None, 0.01, _T2),
    ("Nickel", "mg/L", None, 0.2, _T2), ("Silver", "mg/L", None, 0.1, _T2), ("Zinc", "mg/L", None, 5.0, _T2),
]
# Other names labs write for the same parameter.
ALIASES = {"bod": "BOD5", "bod 5": "BOD5", "biochemical oxygen demand": "BOD5", "chemical oxygen demand": "COD", "total suspended solids": "TSS",
           "chromium total": "Total chromium", "chromium, total": "Total chromium", "total cr": "Total chromium", "cr vi": "Chromium (VI)",
           "hexavalent chromium": "Chromium (VI)", "ammonium nitrogen": "Ammonium-N", "nh4-n": "Ammonium-N", "phenol index": "Total phenols",
           "total phenol": "Total phenols", "cyanide": "Total cyanide", "cyanide, total": "Total cyanide", "colour": "Colour (436 nm)",
           "color": "Colour (436 nm)", "e.coli": "E. coli", "ecoli": "E. coli", "temperature": "Temperature difference", "o&g": "Oil and grease"}
UNIT_ALIASES = {"mg/l": "mg/L", "ppm": "mg/L", "m-1": "m⁻¹", "1/m": "m⁻¹", "m^-1": "m⁻¹", "mpn/100ml": "MPN/100 mL", "mpn/100 ml": "MPN/100 mL",
                "c": "°C", "deg c": "°C", "°c": "°C", "ph": "pH", "ph units": "pH"}


async def ensure_limits(db: AsyncSession, partition: str) -> int:
    """The ZDHC limits a company starts with. Re-runnable: a row the company changed is kept."""
    have = {r.parameter for r in (await db.execute(select(EsgZdhcWwLimit).where(EsgZdhcWwLimit.partition == partition))).scalars()}
    n = 0
    for i, (par, unit, lo, hi, cite) in enumerate(LIMITS):
        if par in have:
            continue
        db.add(EsgZdhcWwLimit(partition=partition, parameter=par, unit=unit, limitMin=lo, limitMax=hi, level="FOUNDATIONAL", status="verified",
                              citation=cite, sortOrder=i))
        n += 1
    await db.flush()
    return n


def canonical_parameter(name: str, known: list[str]) -> str | None:
    k = re.sub(r"\s+", " ", (name or "").strip()).lower()
    by_lower = {p.lower(): p for p in known}
    if k in by_lower:
        return by_lower[k]
    a = ALIASES.get(k)
    return a if a in known else None


def canonical_unit(u: str) -> str:
    k = (u or "").strip()
    return UNIT_ALIASES.get(k.lower(), k)


def judge(value: float, limit: EsgZdhcWwLimit | None) -> bool | None:
    if limit is None:
        return None
    if limit.limitMin is not None and value < limit.limitMin:
        return False
    if limit.limitMax is not None and value > limit.limitMax:
        return False
    return True


def limit_text(lo: float | None, hi: float | None, unit: str) -> str:
    if lo is not None and hi is not None:
        return f"{num(lo)}–{num(hi)} {unit}"
    return f"≤ {num(hi)} {unit}" if hi is not None else f"≥ {num(lo)} {unit}"


# ── the conformance list ────────────────────────────────────────────────────
HEADERS = {
    "product": ["product name", "chemical product", "product", "commercial name", "trade name"],
    "formulator": ["formulator", "formulator name", "chemical supplier", "supplier", "company", "manufacturer"],
    "level": ["conformance level", "mrsl conformance level", "zdhc mrsl level", "level", "mrsl level"],
    "validUntil": ["valid until", "expiry date", "expiry", "valid to"],
    "gatewayRef": ["gateway id", "zdhc reference id", "reference id", "gateway reference", "zdhc id"],
}
_LEGAL = re.compile(r"\b(private|pvt|limited|ltd|llp|inc|gmbh|co|company|corp|corporation|sa|ag|plc|india)\b")


def match_key(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def formulator_key(s: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", _LEGAL.sub(" ", (s or "").lower().replace(".", " ")))


def level_of(v) -> str | None:
    s = re.sub(r"\s+", " ", str(v or "").strip().lower())
    m = re.fullmatch(r"(?:level|l|mrsl level|zdhc mrsl level)?\s*-?\s*([123])", s)
    if m:
        return f"LEVEL_{m.group(1)}"
    if s in ("not conformant", "non-conformant", "non conformant", "nonconformant", "expired", "failed", "not conforming", "withdrawn"):
        return NOT_CONFORMANT
    return None


def _date(v) -> date | None:
    if v in (None, ""):
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v).strip()
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d-%b-%Y", "%d %b %Y", "%d.%m.%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    raise ValueError(s)


def read_list(header: list[str], rows: list[dict]) -> tuple[list[dict], list[dict], list[str]]:
    """The products of an uploaded list, row problems, and file problems."""
    lower = {h.strip().lower(): h for h in header}
    col = {k: next((lower[a] for a in names if a in lower), None) for k, names in HEADERS.items()}
    missing = [k for k in ("product", "level") if not col[k]]
    if missing:
        return [], [], [f"The file needs a column for the {' and the '.join('product name' if m == 'product' else 'conformance level' for m in missing)}."]
    out, bad = [], []
    for i, r in enumerate(rows):
        name = str(r.get(col["product"]) or "").strip()
        if not name:
            continue
        lv = level_of(r.get(col["level"]))
        if lv is None:
            bad.append({"row": i + 2, "message": f"{name}: conformance level {r.get(col['level'])!r} is not Level 1, 2, 3 or not conformant."})
            continue
        try:
            vu = _date(r.get(col["validUntil"])) if col["validUntil"] else None
        except ValueError:
            bad.append({"row": i + 2, "message": f"{name}: {r.get(col['validUntil'])!r} is not a date."})
            continue
        out.append({"productName": name, "formulator": (str(r.get(col["formulator"]) or "").strip() or None) if col["formulator"] else None,
                    "level": lv, "validUntil": vu, "gatewayRef": (str(r.get(col["gatewayRef"]) or "").strip() or None) if col["gatewayRef"] else None})
    return out, bad, []


async def current_list(db: AsyncSession, partition: str) -> EsgZdhcList | None:
    return (await db.execute(select(EsgZdhcList).where(EsgZdhcList.partition == partition, EsgZdhcList.isCurrent.is_(True))
                             .order_by(EsgZdhcList.createdAt.desc()))).scalars().first()


async def save_list(db: AsyncSession, ctx: EsgCtx, *, file_name: str, sha: str, evidence_id: str | None, kind: str, version: str,
                    header: list[str], rows: list[dict], now: datetime) -> EsgZdhcList:
    products, bad, problems = read_list(header, rows)
    if problems or not products:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, {"code": "BAD_LIST", "message": " ".join(problems) or "The file lists no products.",
                                                                   "rows": bad[:50]})
    before = await current_list(db, ctx.partition)
    for o in (await db.execute(select(EsgZdhcList).where(EsgZdhcList.partition == ctx.partition, EsgZdhcList.isCurrent.is_(True)))).scalars():
        o.isCurrent = False
    lst = EsgZdhcList(partition=ctx.partition, fileName=file_name, evidenceId=evidence_id, sha256=sha, kind=kind, listVersion=version,
                      rows=len(products), problemsJson=bad, isCurrent=True, uploadedById=ctx.user.id, createdAt=now)
    db.add(lst)
    await db.flush()
    for p in products:
        db.add(EsgZdhcProduct(partition=ctx.partition, listId=lst.id, matchKey=match_key(p["productName"]), **p))
    await db.flush()
    await audit(db, ctx.partition, ctx.user, "ZDHC_LIST_UPLOAD", "EsgZdhcList", lst.id,
                {"fileName": file_name, "sha256": sha, "kind": kind, "version": version, "products": len(products), "rowsLeftOut": len(bad)},
                before={"listId": before.id, "version": before.listVersion} if before else None, after={"listId": lst.id, "version": version})
    return lst


@dataclass(frozen=True)
class Match:
    """A line's CAS number found in a restricted-substance group, and how its test compares."""

    entry: rsl.Entry
    status: str  # ABOVE_LIMIT | WITHIN_LIMIT | NEEDS_TEST
    tested: float | None  # in the line's unit
    tested_unit: str | None
    note: str

    @property
    def row(self) -> M.EsgRestrictedSubstance:
        return self.entry.row

    def out(self) -> dict:
        e = self.entry
        return {"casNumber": e.cas, "substance": e.substance, "groupCode": e.group_code, "group": e.group_name,
                "basis": rsl.BASIS_TEXT[e.basis], "groupMembers": e.members, "listCode": e.row.listCode, "listVersion": e.row.listVersion,
                "limitValue": e.limit, "limitUnit": e.unit, "notIntentionallyAdded": not e.limit, "status": self.status,
                "testedValue": self.tested, "testedUnit": self.tested_unit}


@dataclass(frozen=True)
class Result:
    conformance: str
    level: str | None
    product: EsgZdhcProduct | None
    match: Match | None
    note: str

    @property
    def failed_substance(self) -> bool:
        """The substance check itself failed: this is what raises a CAPA."""
        return self.match is not None and self.match.status == ABOVE_LIMIT


def _limit(e: rsl.Entry) -> str:
    return "not intentionally added" if not e.limit else f"{num(e.limit, 4)} {e.unit or ''}".strip()


def judge_substance(e: rsl.Entry, tested: float | None, unit: str | None) -> Match:
    where = f"{e.row.listCode}, {e.row.listVersion}"
    what = f"{e.substance} (CAS {e.cas}), group {e.group_name}"
    if tested is not None and tested < 0:
        tested = None
    if not e.limit:  # zero limit: declared on the line means present, unless a test found none
        if tested is not None and tested == 0:
            return Match(e, WITHIN_LIMIT, tested, unit, f"{what}: not detected by the lab; the group may not be intentionally added ({where}).")
        shown = f"lab result {num(tested, 4)} {unit or 'mg/kg'}" if tested is not None else "declared in the formulation"
        return Match(e, ABOVE_LIMIT, tested, unit, f"{what}: {shown}; the group may not be intentionally added ({where}).")
    if tested is None:
        return Match(e, NEEDS_TEST, None, None, f"{what}, limit {_limit(e)} ({where}): needs a lab result for this product.")
    v = rsl.convert(tested, unit, e.unit)
    if v is None:
        return Match(e, NEEDS_TEST, tested, unit,
                     f"{what}: lab result in {unit or 'no unit'}, the limit is in {e.unit}; needs a lab result in {e.unit} ({where}).")
    shown = f"lab result {num(tested, 4)} {unit or e.unit}" + (f" ({num(v, 4)} {e.unit})" if (unit or e.unit) != e.unit else "")
    if v > e.limit:
        return Match(e, ABOVE_LIMIT, tested, unit, f"{what}: {shown}, above the limit of {_limit(e)} ({where}).")
    return Match(e, WITHIN_LIMIT, tested, unit, f"{what}: {shown}, within the limit of {_limit(e)} ({where}).")


class Screen:
    """Screening rules for one run: the MRSL / RSL read as substance groups, and the current conformance list."""

    def __init__(self, subs: list[M.EsgRestrictedSubstance], products: list[EsgZdhcProduct], today: date):
        self.entries = rsl.entries(list(subs))
        self.products: dict[str, list[EsgZdhcProduct]] = {}
        for p in products:
            self.products.setdefault(p.matchKey, []).append(p)
        self.has_list = bool(products)
        self.today = today

    def product(self, name: str, formulator: str | None) -> EsgZdhcProduct | None:
        cands = self.products.get(match_key(name)) or []
        fk = formulator_key(formulator)
        for p in cands:  # the same product name from another formulator is another product
            if not p.formulator or not fk or formulator_key(p.formulator) == fk:
                return p
        return None

    def substance(self, cas: str | None, tested: float | None = None, unit: str | None = None) -> Match | None:
        """The worst of the line's CAS numbers that fall in a group: above the limit, then needing a test."""
        found = [judge_substance(self.entries[c], tested, unit) for c in rsl.cas_numbers(cas) if c in self.entries]
        order = {ABOVE_LIMIT: 0, NEEDS_TEST: 1, WITHIN_LIMIT: 2}
        return min(found, key=lambda m: order[m.status]) if found else None

    def assess(self, name: str, formulator: str | None, cas: str | None, tested: float | None = None, unit: str | None = None) -> Result:
        m = self.substance(cas, tested, unit)
        p = self.product(name, formulator) if self.has_list else None
        lv = p.level if p else None
        if m is not None and m.status == ABOVE_LIMIT:
            return Result(C_NON_CONFORMANT, lv, p, m, m.note)
        if p is not None and p.level == NOT_CONFORMANT:
            return Result(C_NON_CONFORMANT, lv, p, m, "On the ZDHC conformance list as not conformant.")
        if p is not None and p.validUntil and p.validUntil < self.today:
            return Result(C_NON_CONFORMANT, lv, p, m, f"Its ZDHC conformance expired on {day(p.validUntil)}.")
        if m is not None and m.status == NEEDS_TEST:
            return Result(C_NEEDS_TEST, lv, p, m, m.note)
        tested_ok = f" {m.note}" if m is not None else ""
        if self.has_list:
            if p is None:
                return Result(C_NOT_FOUND, None, None, m, "Not on the ZDHC conformance list: ask the formulator for its conformance evidence." + tested_ok)
            return Result(C_CONFORMANT, lv, p, m, f"ZDHC MRSL conformance {lv.replace('_', ' ').title()}." + tested_ok)
        if not (cas or "").strip():
            return Result(C_UNSCREENED, None, None, None, "No CAS number, and no ZDHC conformance list uploaded.")
        return Result(C_CONFORMANT, None, None, m, m.note if m else "CAS number not on the MRSL or RSL.")

    def line(self, name: str, formulator: str | None, cas: str | None) -> tuple[str, str | None, EsgZdhcProduct | None, M.EsgRestrictedSubstance | None, str]:
        """(conformance, ZDHC level, product, substance matched, note) for a line without a test result."""
        r = self.assess(name, formulator, cas)
        return r.conformance, r.level, r.product, (r.match.row if r.match else None), r.note


async def screen_rules(db: AsyncSession, partition: str, today: date) -> tuple[Screen, EsgZdhcList | None]:
    subs = (await db.execute(select(M.EsgRestrictedSubstance).where(M.EsgRestrictedSubstance.partition == partition))).scalars().all()
    lst = await current_list(db, partition)
    products = (await db.execute(select(EsgZdhcProduct).where(EsgZdhcProduct.listId == lst.id))).scalars().all() if lst else []
    return Screen(subs, products, today), lst


async def screen_suppliers(db: AsyncSession, ctx: EsgCtx, rules: Screen, now: datetime) -> dict:
    """Screen every supplier inventory line, then bring each supplier's findings up to date."""
    counts = {k: 0 for k in CONFORMANCES}
    codes: set[str] = set()
    for c in (await db.execute(select(EsgSupplierChemical).where(EsgSupplierChemical.partition == ctx.partition))).scalars():
        c.conformance, c.zdhcLevel, p, hit, c.screenNote = rules.line(c.productName, c.formulator, c.casNumber)
        c.zdhcProductId, c.matchedSubstanceId, c.screenedAt = p.id if p else None, hit.id if hit else None, now
        counts[c.conformance] += 1
        codes.add(c.partnerCode)
    await db.flush()
    findings = await sync_findings(db, ctx, codes, now)
    return {"screened": sum(counts.values()), "conformant": counts[C_CONFORMANT], "notFound": counts[C_NOT_FOUND],
            "nonConformant": counts[C_NON_CONFORMANT], "needsTest": counts[C_NEEDS_TEST], "unscreened": counts[C_UNSCREENED], "findings": findings}


# ── supplier wastewater tests ───────────────────────────────────────────────
async def record_tests(db: AsyncSession, ctx: EsgCtx, *, partner_code: str, facility: str | None, sample_date: date, lab: str,
                       results: list[dict], evidence_id: str | None, now: datetime) -> list[EsgSupplierWwTest]:
    limits = {r.parameter: r for r in (await db.execute(select(EsgZdhcWwLimit).where(EsgZdhcWwLimit.partition == ctx.partition))).scalars()}
    out, bad = [], []
    for i, r in enumerate(results):
        par = canonical_parameter(str(r.get("parameter") or ""), list(limits))
        unit = canonical_unit(str(r.get("unit") or ""))
        lim = limits.get(par) if par else None
        if lim is not None and unit != lim.unit:
            bad.append(f"{r.get('parameter')}: the limit is in {lim.unit}, the result in {unit or 'no unit'}.")
            continue
        out.append(EsgSupplierWwTest(
            partition=ctx.partition, partnerCode=partner_code, facilityName=facility, sampleDate=sample_date, labName=lab,
            parameter=par or str(r.get("parameter") or "").strip(), value=float(r["value"]), unit=unit,
            limitMin=lim.limitMin if lim else None, limitMax=lim.limitMax if lim else None, level=lim.level if lim else None,
            passed=judge(float(r["value"]), lim), sourceType="manual", sourceRef=f"{lab} report, sample {sample_date.isoformat()}, line {i + 1}",
            evidenceIds=[evidence_id] if evidence_id else [], ingestedById=ctx.user.id, ingestedAt=now, createdAt=now))
    if bad:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, {"code": "UNIT_MISMATCH", "message": " ".join(bad)})
    for t in out:
        db.add(t)
    await db.flush()
    await audit(db, ctx.partition, ctx.user, "SUPPLIER_WASTEWATER_TEST", "EsgSupplierWwTest", out[0].id if out else None,
                {"partnerCode": partner_code, "facility": facility, "sampleDate": sample_date.isoformat(), "lab": lab, "parameters": len(out),
                 "failed": [t.parameter for t in out if t.passed is False], "evidenceId": evidence_id})
    await sync_findings(db, ctx, {partner_code}, now)
    return out


# ── findings on the supplier ────────────────────────────────────────────────
async def sync_findings(db: AsyncSession, ctx: EsgCtx, codes: set[str], now: datetime) -> dict[str, int]:
    """Replace the ZDHC findings on each supplier: inventory problems on its latest year's record, failed
    wastewater tests on the year they were sampled in. Then re-check its answers waiting for review."""
    out: dict[str, int] = {}
    for code in sorted(codes):
        partners = (await db.execute(select(M.ValueChainPartner).where(M.ValueChainPartner.partition == ctx.partition,
                                                                        M.ValueChainPartner.code == code))).scalars().all()
        if not partners:
            continue
        latest = max(partners, key=lambda p: p.fyLabel)
        chems = (await db.execute(select(EsgSupplierChemical).where(
            EsgSupplierChemical.partition == ctx.partition, EsgSupplierChemical.partnerCode == code,
            EsgSupplierChemical.conformance.in_([C_NOT_FOUND, C_NON_CONFORMANT, C_NEEDS_TEST])).order_by(EsgSupplierChemical.productName))).scalars().all()
        tests = (await db.execute(select(EsgSupplierWwTest).where(
            EsgSupplierWwTest.partition == ctx.partition, EsgSupplierWwTest.partnerCode == code, EsgSupplierWwTest.passed.is_(False))
            .order_by(EsgSupplierWwTest.sampleDate, EsgSupplierWwTest.parameter))).scalars().all()
        chem_f = [{"area": CHEM_AREA, "result": "NC", "source": "ZDHC", "ref": c.id,
                   "by": f"ZDHC screening of the supplier's chemical inventory ({day((c.screenedAt or now).date())})",
                   "note": f"{c.productName} ({c.formulator}{', CAS ' + c.casNumber if c.casNumber else ''}): {c.screenNote or c.conformance}"}
                  for c in chems]
        total = 0
        for p in partners:
            ww_f = [{"area": WW_AREA, "result": "NC", "source": "ZDHC_WASTEWATER", "ref": t.id,
                     "by": f"Wastewater test by {t.labName} ({day(t.sampleDate)})",
                     "note": f"{t.parameter} {num(t.value)} {t.unit} against the ZDHC limit {limit_text(t.limitMin, t.limitMax, t.unit)}"
                             + (f" at {t.facilityName}" if t.facilityName else "")}
                    for t in tests if fy_of(t.sampleDate) == p.fyLabel]
            new = ww_f + (chem_f if p is latest else [])
            s = dict(p.auditFindingSummary or {})
            old = list(s.get("findings") or [])
            keep = [f for f in old if f.get("source") not in FINDING_SOURCES]
            if keep + new == old:
                total += len(new)
                continue
            p.auditFindingSummary = {**s, "findings": keep + new}
            await audit(db, ctx.partition, ctx.user, "SUPPLIER_FINDINGS_SYNC", "ValueChainPartner", p.id,
                        {"partnerCode": code, "fy": p.fyLabel, "chemistry": sum(1 for f in new if f["source"] == "ZDHC"),
                         "wastewater": sum(1 for f in new if f["source"] == "ZDHC_WASTEWATER")},
                        before={"findings": [f for f in old if f.get("source") in FINDING_SOURCES]}, after={"findings": new})
            total += len(new)
        out[code] = total
        await db.flush()
        await _rescore(db, partners, now)
    return out


async def _rescore(db: AsyncSession, partners: list[M.ValueChainPartner], now: datetime) -> None:
    """Answers waiting for review are checked again, so a contradiction shows before anyone accepts them."""
    from ..models_supplier import Q_SUBMITTED
    from ..suppliers import service as S

    by_id = {p.id: p for p in partners}
    qs = (await db.execute(select(M.SupplierQuestionnaire).where(M.SupplierQuestionnaire.partnerId.in_(list(by_id)),
                                                                 M.SupplierQuestionnaire.status == Q_SUBMITTED))).scalars().all()
    for q in qs:
        defn = await S.definition(db, q.partition, q.templateCode, q.templateVersion)
        await S.score(db, q, by_id[q.partnerId], defn, now)


def chemical_out(c: EsgSupplierChemical) -> dict:
    return {"id": c.id, "partnerCode": c.partnerCode, "facilityName": c.facilityName, "productName": c.productName, "formulator": c.formulator,
            "casNumber": c.casNumber, "usage": c.usage, "quantityKg": c.quantityKg, "conformance": c.conformance, "zdhcLevel": c.zdhcLevel,
            "screenNote": c.screenNote, "screenedAt": c.screenedAt.isoformat() if c.screenedAt else None,
            "provenance": {"sourceType": c.sourceType, "sourceRef": c.sourceRef, "evidenceIds": c.evidenceIds or []}}


def ww_test_out(t: EsgSupplierWwTest) -> dict:
    return {"id": t.id, "partnerCode": t.partnerCode, "facilityName": t.facilityName, "sampleDate": t.sampleDate.isoformat(), "labName": t.labName,
            "parameter": t.parameter, "value": t.value, "unit": t.unit, "limitMin": t.limitMin, "limitMax": t.limitMax, "level": t.level,
            "limit": limit_text(t.limitMin, t.limitMax, t.unit) if (t.limitMin is not None or t.limitMax is not None) else None, "passed": t.passed}
