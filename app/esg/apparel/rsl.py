"""The company's restricted-substance list (RSL for finished goods, MRSL for input chemicals), read
as substance groups.

A list names a substance by one CAS number, but the same substance is sold under others: its
isomers, its ethoxylates, its salts. Screening therefore treats every member of a group as the
listed substance. A line that declares any member CAS is matched to the group and judged against
the group's limit with the line's tested concentration:

* above the limit (or present at all, when the limit is zero: not intentionally added)
  → non-conformant;
* at or below it → the substance check passes;
* no tested concentration → "needs test result", never silently conformant.

The limits are the company's: they are the ``EsgRestrictedSubstance`` rows of its list. A group
has one limit, the strictest of its rows. Members the list does not name take the group's limit.
The groups below only say which CAS numbers belong together.

The list's name, version and effective date live in ``EsgTenantSetting.settingsJson["restrictedList"]``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .. import models as M

SUM, EACH = "sum", "each"
BASIS_TEXT = {SUM: "sum of the group", EACH: "each substance"}


@dataclass(frozen=True)
class Group:
    code: str
    name: str
    basis: str  # SUM | EACH: how a lab compares a test with the limit
    members: tuple[tuple[str, str], ...]  # (CAS, name)


GROUPS: tuple[Group, ...] = (
    Group("NP_NPEO", "Nonylphenol and nonylphenol ethoxylates (NP, NPEO)", SUM, (
        ("25154-52-3", "Nonylphenol (mixed isomers)"), ("104-40-5", "4-Nonylphenol"), ("84852-15-3", "4-Nonylphenol, branched"),
        ("11066-49-2", "Isononylphenol"), ("90481-04-2", "Nonylphenol, branched"), ("9016-45-9", "Nonylphenol ethoxylates (NPEO)"),
        ("26027-38-3", "4-Nonylphenol, ethoxylated"), ("127087-87-0", "4-Nonylphenol, branched, ethoxylated"),
        ("68412-54-4", "Nonylphenol, branched, ethoxylated"), ("37205-87-1", "Isononylphenol, ethoxylated"))),
    Group("OP_OPEO", "Octylphenol and octylphenol ethoxylates (OP, OPEO)", SUM, (
        ("140-66-9", "4-tert-Octylphenol"), ("1806-26-4", "4-Octylphenol"), ("27193-28-8", "Octylphenol"),
        ("9002-93-1", "Octylphenol ethoxylates (OPEO)"), ("9036-19-5", "Octylphenol ethoxylates, mixed"),
        ("68987-90-6", "Octylphenol, ethoxylated, branched"))),
    Group("PFOA", "PFOA and its salts", SUM, (
        ("335-67-1", "Perfluorooctanoic acid (PFOA)"), ("3825-26-1", "Ammonium perfluorooctanoate (APFO)"),
        ("335-95-5", "Sodium perfluorooctanoate"), ("2395-00-8", "Potassium perfluorooctanoate"), ("335-93-3", "Silver perfluorooctanoate"))),
    Group("PFOS", "PFOS, its salts and PFOSF", SUM, (
        ("1763-23-1", "Perfluorooctane sulfonic acid (PFOS)"), ("2795-39-3", "Potassium perfluorooctane sulfonate"),
        ("29081-56-9", "Ammonium perfluorooctane sulfonate"), ("29457-72-5", "Lithium perfluorooctane sulfonate"),
        ("70225-14-8", "Diethanolamine perfluorooctane sulfonate"), ("307-35-7", "Perfluorooctane sulfonyl fluoride (PFOSF)"))),
    Group("FORMALDEHYDE", "Formaldehyde", SUM, (("50-00-0", "Formaldehyde"), ("30525-89-4", "Paraformaldehyde"))),
    Group("ARYLAMINES", "Carcinogenic arylamines (from azo dyes)", EACH, (
        ("92-67-1", "4-Aminobiphenyl"), ("92-87-5", "Benzidine"), ("95-69-2", "4-Chloro-o-toluidine"), ("91-59-8", "2-Naphthylamine"),
        ("97-56-3", "o-Aminoazotoluene"), ("99-55-8", "5-Nitro-o-toluidine"), ("106-47-8", "4-Chloroaniline"),
        ("615-05-4", "4-Methoxy-m-phenylenediamine"), ("101-77-9", "4,4'-Methylenedianiline"), ("91-94-1", "3,3'-Dichlorobenzidine"),
        ("119-90-4", "3,3'-Dimethoxybenzidine"), ("119-93-7", "3,3'-Dimethylbenzidine"), ("838-88-0", "4,4'-Methylenedi-o-toluidine"),
        ("120-71-8", "p-Cresidine"), ("101-14-4", "4,4'-Methylene-bis(2-chloroaniline)"), ("101-80-4", "4,4'-Oxydianiline"),
        ("139-65-1", "4,4'-Thiodianiline"), ("95-53-4", "o-Toluidine"), ("95-80-7", "2,4-Toluenediamine"),
        ("137-17-7", "2,4,5-Trimethylaniline"), ("90-04-0", "o-Anisidine"), ("60-09-3", "4-Aminoazobenzene"))),
    Group("CHLORINATED_SOLVENTS", "Chlorinated solvents", EACH, (
        ("79-01-6", "Trichloroethylene"), ("127-18-4", "Tetrachloroethylene"), ("75-09-2", "Dichloromethane"),
        ("107-06-2", "1,2-Dichloroethane"))),
    Group("BENZENE", "Benzene", SUM, (("71-43-2", "Benzene"),)),
    Group("TOLUENE", "Toluene", SUM, (("108-88-3", "Toluene"),)),
    Group("POLAR_SOLVENTS", "Polar aprotic solvents (DMF, DMAC, NMP)", EACH, (
        ("68-12-2", "Dimethylformamide (DMF)"), ("127-19-5", "Dimethylacetamide (DMAC)"), ("872-50-4", "N-Methylpyrrolidone (NMP)"))),
    Group("PHTHALATES", "Ortho-phthalates", SUM, (
        ("117-81-7", "Bis(2-ethylhexyl) phthalate (DEHP)"), ("84-74-2", "Dibutyl phthalate (DBP)"), ("85-68-7", "Benzyl butyl phthalate (BBP)"),
        ("84-69-5", "Diisobutyl phthalate (DIBP)"), ("28553-12-0", "Diisononyl phthalate (DINP)"), ("68515-48-0", "Diisononyl phthalate (DINP)"),
        ("26761-40-0", "Diisodecyl phthalate (DIDP)"), ("68515-49-1", "Diisodecyl phthalate (DIDP)"), ("117-84-0", "Di-n-octyl phthalate (DNOP)"),
        ("84-75-3", "Di-n-hexyl phthalate (DnHP)"))),
    Group("CADMIUM", "Cadmium and its compounds", SUM, (
        ("7440-43-9", "Cadmium"), ("10108-64-2", "Cadmium chloride"), ("1306-19-0", "Cadmium oxide"), ("1306-23-6", "Cadmium sulphide"))),
    Group("LEAD", "Lead and its compounds", SUM, (
        ("7439-92-1", "Lead"), ("301-04-2", "Lead(II) acetate"), ("10099-74-8", "Lead(II) nitrate"), ("1317-36-8", "Lead(II) oxide"))),
    Group("CHROMIUM_VI", "Chromium (VI) compounds", SUM, (
        ("18540-29-9", "Chromium (VI)"), ("7778-50-9", "Potassium dichromate"), ("10588-01-9", "Sodium dichromate"),
        ("1333-82-0", "Chromium trioxide"), ("7789-00-6", "Potassium chromate"))),
    Group("MERCURY", "Mercury and its compounds", SUM, (
        ("7439-97-6", "Mercury"), ("7487-94-7", "Mercury(II) chloride"), ("21908-53-2", "Mercury(II) oxide"))),
    Group("ANTIMONY", "Antimony and its compounds", SUM, (("1309-64-4", "Antimony trioxide"), ("7440-36-0", "Antimony"))),
    Group("PCP", "Pentachlorophenol, its salts and esters", SUM, (
        ("87-86-5", "Pentachlorophenol (PCP)"), ("131-52-2", "Sodium pentachlorophenolate"), ("3772-94-9", "Pentachlorophenyl laurate"))),
    Group("TBT", "Tributyltin compounds", SUM, (("56-35-9", "Tributyltin oxide"), ("1461-22-9", "Tributyltin chloride"))),
    Group("CHLOROBENZENES", "Chlorobenzenes", EACH, (
        ("95-50-1", "1,2-Dichlorobenzene"), ("541-73-1", "1,3-Dichlorobenzene"), ("106-46-7", "1,4-Dichlorobenzene"),
        ("87-61-6", "1,2,3-Trichlorobenzene"), ("120-82-1", "1,2,4-Trichlorobenzene"), ("108-70-3", "1,3,5-Trichlorobenzene"))),
    Group("PAHS", "Polycyclic aromatic hydrocarbons (PAHs)", EACH, (
        ("91-20-3", "Naphthalene"), ("50-32-8", "Benzo[a]pyrene"), ("56-55-3", "Benz[a]anthracene"), ("218-01-9", "Chrysene"),
        ("205-99-2", "Benzo[b]fluoranthene"), ("207-08-9", "Benzo[k]fluoranthene"), ("53-70-3", "Dibenz[a,h]anthracene"),
        ("192-97-2", "Benzo[e]pyrene"))),
    Group("CARCINOGENIC_DYES", "Carcinogenic dyes", EACH, (
        ("2602-46-2", "Direct Blue 6"), ("1937-37-7", "Direct Black 38"), ("569-61-9", "Basic Red 9"), ("3761-53-3", "Acid Red 26"),
        ("1694-09-3", "Acid Violet 49"), ("573-58-0", "Direct Red 28"), ("632-99-5", "Basic Violet 14"), ("2475-45-8", "Disperse Blue 1"),
        ("82-28-0", "Disperse Orange 11"))),
    Group("VINYL_CHLORIDE", "Vinyl chloride", SUM, (("75-01-4", "Vinyl chloride"),)),
    Group("BPA", "Bisphenol A", SUM, (("80-05-7", "Bisphenol A"),)),
    Group("UV_ABSORBERS", "Benzotriazole UV absorbers", EACH, (
        ("3864-99-1", "UV-327"), ("3846-71-7", "UV-320"), ("25973-55-1", "UV-328"), ("36437-37-3", "UV-350"))),
    Group("SCCP", "Short-chain chlorinated paraffins (SCCP)", SUM, (("85535-84-8", "Short-chain chlorinated paraffins"),)),
)

BY_CAS: dict[str, tuple[Group, str]] = {}
for _g in GROUPS:
    for _cas, _name in _g.members:
        assert _cas not in BY_CAS, f"{_cas} is in two groups"
        BY_CAS[_cas] = (_g, _name)

CAS_RE = re.compile(r"\d{2,7}-\d{2}-\d")


def cas_numbers(field: str | None) -> list[str]:
    """Every CAS number on an inventory line (a formulation may declare several)."""
    s = (field or "").strip()
    if not s:
        return []
    found = CAS_RE.findall(s)
    return list(dict.fromkeys(found)) if found else [s]


# ── units of a tested concentration ─────────────────────────────────────────
# (dimension, factor to the dimension's base unit): mass fraction in mg/kg, area density in µg/m².
UNITS = {"mg/kg": ("w", 1.0), "ppm": ("w", 1.0), "µg/g": ("w", 1.0), "ug/g": ("w", 1.0), "µg/kg": ("w", 0.001), "ug/kg": ("w", 0.001),
         "ppb": ("w", 0.001), "g/kg": ("w", 1000.0), "%": ("w", 10000.0), "µg/m²": ("a", 1.0), "ug/m2": ("a", 1.0), "µg/m2": ("a", 1.0),
         "mg/m²": ("a", 1000.0), "mg/m2": ("a", 1000.0)}


def convert(value: float, unit: str | None, to: str | None) -> float | None:
    """``value`` in ``unit`` expressed in ``to``; None when the two cannot be compared."""
    a, b = UNITS.get((unit or "mg/kg").strip()), UNITS.get((to or "mg/kg").strip())
    if a is None or b is None or a[0] != b[0]:
        return None
    return value * a[1] / b[1]


# ── the list as groups ──────────────────────────────────────────────────────
@dataclass(frozen=True)
class Entry:
    """What a CAS number means on the company's list."""

    cas: str
    substance: str
    row: M.EsgRestrictedSubstance  # the list row the match is reported against
    group_code: str
    group_name: str
    basis: str
    limit: float | None  # None or 0: not intentionally added
    unit: str | None
    members: int


def entries(subs: list[M.EsgRestrictedSubstance]) -> dict[str, Entry]:
    """CAS → entry, for every member of every group the company's list names. An MRSL row wins over
    an RSL one for the same CAS; a group's limit is the strictest of its rows."""
    rows: dict[str, M.EsgRestrictedSubstance] = {}
    for s in sorted(subs, key=lambda s: s.listCode != "MRSL"):
        rows.setdefault(s.casNumber.strip(), s)
    out: dict[str, Entry] = {}
    seen: set[str] = set()
    for cas, row in rows.items():
        g = BY_CAS.get(cas)
        if g is None:  # on the list but in no known group: a group of its own
            out[cas] = Entry(cas, row.substance, row, cas, row.substance, SUM, row.limitValue, row.limitUnit, 1)
            continue
        grp = g[0]
        if grp.code in seen:
            continue
        seen.add(grp.code)
        on_list = [rows[c] for c, _ in grp.members if c in rows]
        anchor = min(on_list, key=lambda r: (r.listCode != "MRSL", r.limitValue if r.limitValue is not None else -1))
        same_unit = [r.limitValue for r in on_list if (r.limitUnit or "") == (anchor.limitUnit or "")]
        limit = None if any(v is None for v in same_unit) else min(same_unit)
        for c, name in grp.members:
            out[c] = Entry(c, name, rows.get(c, anchor), grp.code, grp.name, grp.basis, limit, anchor.limitUnit, len(grp.members))
    return out


def list_info(setting: M.EsgTenantSetting | None, subs: list[M.EsgRestrictedSubstance]) -> dict | None:
    """The list's name, version and effective date, for the page header."""
    if not subs and not ((setting.settingsJson or {}).get("restrictedList") if setting else None):
        return None
    info = ((setting.settingsJson or {}) if setting else {}).get("restrictedList") or {}
    who = (setting.shortName or setting.companyName) if setting else None
    name = info.get("name") or (f"{who} restricted substances list" if who else "Restricted substances list")
    version = info.get("version") or (subs[0].listVersion if subs else None)
    return {"name": name, "version": version, "effectiveFrom": info.get("effectiveFrom"), "basis": info.get("basis"),
            "label": f"{name}, version {version}" if version and version not in name else name}


def groups_out(subs: list[M.EsgRestrictedSubstance]) -> list[dict]:
    """The list read as groups: each with its limit and every member CAS, and whether the list names it."""
    named = {s.casNumber.strip() for s in subs}
    by: dict[str, dict] = {}
    for e in entries(subs).values():
        g = by.setdefault(e.group_code, {"code": e.group_code, "name": e.group_name, "listCode": e.row.listCode,
                                         "category": e.row.substanceGroup, "limitValue": e.limit, "limitUnit": e.unit,
                                         "basis": BASIS_TEXT[e.basis], "notIntentionallyAdded": not e.limit, "members": []})
        g["members"].append({"casNumber": e.cas, "substance": e.substance, "onList": e.cas in named})
    return sorted(by.values(), key=lambda g: (g["listCode"], g["category"], g["name"]))
