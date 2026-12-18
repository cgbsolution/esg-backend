"""Apparel standards (WS4): Higg FEM imports, ZDHC chemistry for suppliers, and the checks on the
company's own sites.

1. ZDHC wastewater limits (V2.2 foundational, cited) for the company.
2. The restricted-substance list gets its proper name, version and effective date (the company's
   own list: its MRSL part is built on the ZDHC MRSL v3.1 substance groups; it is not a ZDHC
   release). The site inventory lines that carry a listed substance get the lab result the screen
   judges them by (above the group's limit at three sites); one more line declares a member CAS of
   the NP/NPEO group with no lab result yet, so it shows as "needs test result".
3. The five fictional facilities of the synthetic Higg FEM sample, mapped to five flagged partners
   of the latest year (two fabric mills, a yarn spinner, an elastic-tape maker and a packaging
   supplier) with the company's share of each facility's output.
4. The sample imported as it would be from the Higg screen: five assessments wait in the review
   queue (source ``higg_import``) and pre-fill the partners' questionnaires. None is accepted here:
   that year's results are issued, and accepting one changes the partner's Scope 3 figure and asks
   for a restatement, which is a person's decision.
5. The company's MRSL conformance register (built from its formulators' declarations, not a ZDHC
   Gateway export) holding every product of the site inventories and most supplier products.
6. Chemical inventories for three suppliers. One product of the first fabric mill is not on the
   register, so it is screened NOT_FOUND, becomes a Chemical management finding on the partner and
   contradicts the mill's "Yes" to MRSL conformance waiting in review.
7. Wastewater tests for two suppliers; the dye house's COD is above the ZDHC limit, which becomes a
   Wastewater finding and contradicts its "Yes" to wastewater compliance.
8. Every site wastewater exceedance gets its CAPA (Unit 11's COD among them), raised the way a
   recorded result raises one, a few days before the seed's "today".

Safe to run again: rows are matched by natural key (file hash, product, sample date, CAPA source).
Dates follow the seed's clock (seed/clock.py) or the latest partner year.
"""

from __future__ import annotations

import csv
import io
from datetime import date, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.esg import models as M
from app.esg.access import EsgCtx, _perm_set, audit, fy_bounds
from app.esg.apparel import higg as H
from app.esg.apparel import rsl as R
from app.esg.apparel import site_checks as SC
from app.esg.apparel import zdhc as Z
from app.esg.common import site_map, store_bytes
from app.esg.flags import load_flags
from app.esg.models_apparel import EsgHiggFacility, EsgHiggImport, EsgSupplierChemical, EsgSupplierWwTest, EsgZdhcList
from app.esg.social.forms import corporate_site
from app.models.user import User
from seed import clock
from seed.clock import as_of, days_ago, fy_start
from seed.tenants import Tenant

LIST_FILE = "mrsl-conformance-register.csv"
HIGG_FILE = "higg-fem-sample.csv"
RSL_BASIS = ("Company list. The MRSL part (input chemicals) is built on the ZDHC MRSL v3.1 substance groups; the RSL part "
             "(finished goods) on the substance groups brand RSLs share. Limits are set by the company.")
SITE_LAB = "Coastline Analytical Labs"
# What the lab found of each group in the sites' products that declare it (mg/kg).
SITE_RESULTS = {"NP_NPEO": 420.0, "PFOA": 0.31, "FORMALDEHYDE": 180.0}
# A line that declares a member of a group under another CAS than the list names, with no lab result yet.
UNTESTED_CAS, UNTESTED_PRODUCT = "68412-54-4", "KTX Scouring agent SC"

# Higg facility -> (partner category, rank within that category among flagged partners, share of output %)
FACILITY_PARTNER = {
    "HGF-482301": ("FABRIC_MILL", 0, 40.0),
    "HGF-482302": ("YARN", 0, 25.0),
    "HGF-482303": ("ELASTIC_TRIMS", 0, 60.0),
    "HGF-482304": ("FABRIC_MILL", 1, 35.0),
    "HGF-482305": ("PACKAGING", 0, 50.0),
}
DYES, AUX, SPEC = "Kalindi Colourchem Pvt Ltd", "Nirmal Auxichem LLP", "Tunga Speciality Chemicals"
# Fictional products. (product, formulator, CAS, kg, usage, on the conformance register at level)
INVENTORY = {
    ("FABRIC_MILL", 0): [
        ("Kalfix Black RB-200", DYES, None, 1_250, "Dyeing", "Level 3"),
        ("Nirsoft Silicone SF-40", AUX, None, 820, "Finishing", "Level 2"),
        ("Nirwet WA-7", AUX, None, 410, "Pretreatment", "Level 1"),
        ("Tungafix FX-9", SPEC, None, 260, "Dyeing", None),  # not on the register
    ],
    ("YARN", 0): [
        ("Nirspin SP-3", AUX, None, 540, "Spinning", "Level 2"),
        ("Kalwhite OB-1", DYES, None, 120, "Bleaching", "Level 1"),
    ],
    ("FABRIC_MILL", 1): [
        ("Kalfix Black RB-200", DYES, None, 3_400, "Dyeing", "Level 3"),
        ("Nirseq SQ-5", AUX, None, 900, "Dyeing", "Level 2"),
        ("Tungasoap SO-2", SPEC, None, 610, "Washing", "Level 1"),
    ],
}
LAB = "Greenfield Environmental Laboratory"
# (partner key, facility, (month, day) in the partner year, [(parameter, value, unit)])
TESTS = [
    (("FABRIC_MILL", 1), "Palar Dye House", (11, 18),
     [("pH", 7.4, "pH"), ("COD", 182.0, "mg/L"), ("BOD5", 24.0, "mg/L"), ("TSS", 38.0, "mg/L"), ("Colour (436 nm)", 5.2, "m-1"),
      ("Total chromium", 0.08, "mg/L")]),
    (("ELASTIC_TRIMS", 0), "Amaravathi Elastic Tapes", (12, 9),
     [("pH", 7.9, "pH"), ("COD", 96.0, "mg/L"), ("BOD5", 18.0, "mg/L"), ("TSS", 22.0, "mg/L")]),
]


async def _user(db: AsyncSession, t: Tenant, local: str) -> User | None:
    return (await db.execute(select(User).where(User.email == t.email(local)))).scalar_one_or_none()


async def _ctx(db: AsyncSession, t: Tenant, user: User, setting: M.EsgTenantSetting) -> EsgCtx:
    return EsgCtx(user=user, partition=t.partition, setting=setting, site_ids=[], all_sites=True, perms=await _perm_set(db, user.id),
                  flags=await load_flags(db, t.partition))


async def _evidence(db: AsyncSession, ctx: EsgCtx, content: bytes, name: str, mime: str, use: str) -> M.EsgEvidence:
    sha, key = store_bytes(ctx.partition, content, "." + name.rsplit(".", 1)[-1])
    e = (await db.execute(select(M.EsgEvidence).where(M.EsgEvidence.partition == ctx.partition, M.EsgEvidence.sha256 == sha))).scalars().first()
    if e is None:
        e = M.EsgEvidence(partition=ctx.partition, plantId=await corporate_site(db, ctx.partition), storageKey=key, sha256=sha,
                          sizeBytes=len(content), mimeType=mime, originalName=name, captureMethod="UPLOAD", capturedById=ctx.user.id,
                          capturedAt=clock.now())
        db.add(e)
        await db.flush()
        await audit(db, ctx.partition, ctx.user, "EVIDENCE_UPLOAD", "EsgEvidence", e.id, {"sha256": sha, "use": use, "seed": True})
    return e


def _csv(header: list[str], rows: list[dict]) -> bytes:
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=header, lineterminator="\n")
    w.writeheader()
    w.writerows(rows)
    return buf.getvalue().encode("utf-8")


def _in_year(fy: str, month: int, day: int) -> date:
    y = fy_bounds(fy)[0].year
    return date(y if month >= 4 else y + 1, month, day)


def _plain(name: str) -> str:
    return name.replace(" (demo)", "").strip()


async def _site_chemistry(db: AsyncSession, t: Tenant, setting: M.EsgTenantSetting) -> str:
    """The list's name and version; plain supplier and lab names; the lab results of the lines that declare a listed substance."""
    start = fy_start(as_of())
    info = {"name": f"{t.shortName} Restricted Substances List (RSL and MRSL)", "version": f"{start.year}.1",
            "effectiveFrom": start.isoformat(), "basis": RSL_BASIS}
    if (setting.settingsJson or {}).get("restrictedList") != info:
        setting.settingsJson = {**(setting.settingsJson or {}), "restrictedList": info}
    label = f"{t.shortName} RSL/MRSL {info['version']}"
    subs = (await db.execute(select(M.EsgRestrictedSubstance).where(M.EsgRestrictedSubstance.partition == t.partition))).scalars().all()
    for s in subs:
        if s.listVersion != label:
            s.listVersion = label
    chems = (await db.execute(select(M.EsgSiteChemical).where(M.EsgSiteChemical.partition == t.partition))).scalars().all()
    for c in chems:
        if c.supplierName != _plain(c.supplierName):
            c.supplierName = _plain(c.supplierName)
    for w in (await db.execute(select(M.EsgWastewaterTest).where(M.EsgWastewaterTest.partition == t.partition,
                                                                 M.EsgWastewaterTest.labName.like("% (demo)")))).scalars():
        w.labName = _plain(w.labName)

    ent = R.entries(list(subs))
    tested, n = 0, 0
    for c in sorted(chems, key=lambda c: c.id):
        hit = next((ent[x] for x in R.cas_numbers(c.casNumber) if x in ent), None)
        if hit is None or hit.group_code not in SITE_RESULTS or c.testedConcentration is not None or c.casNumber == UNTESTED_CAS:
            continue  # the untested line keeps waiting for its result on a second run
        n += 1
        c.testedConcentration, c.testedUnit = SITE_RESULTS[hit.group_code], "mg/kg"
        c.testReportRef = f"CAL/RSL/{as_of().year}/{410 + n:04d}"
        c.testedOn = as_of() - timedelta(days=24)
        tested += 1

    added = 0
    sm = await site_map(db, t.partition)
    with_lines = sorted({c.plantId for c in chems}, key=lambda p: sm.get(p, {}).get("code") or "")
    flagged = {c.plantId for c in chems if c.testedConcentration is not None}
    site = next((p for p in with_lines if p not in flagged), None)
    if site and subs and not any(c.casNumber == UNTESTED_CAS for c in chems):
        code = sm[site]["code"]
        supplier = next((c.supplierName for c in sorted(chems, key=lambda c: c.productName) if c.plantId == site), "Not stated")
        db.add(M.EsgSiteChemical(partition=t.partition, plantId=site, productName=f"{UNTESTED_PRODUCT}-{code[-2:]}", supplierName=supplier,
                                 casNumber=UNTESTED_CAS, usage="CLEANING", quantityKg=260.0))
        added = 1
    await db.flush()
    return f"list '{label}' effective {start.isoformat()}, {tested} lines given lab results, {added} line without one"


async def _wastewater_capas(db: AsyncSession, t: Tenant, actor: User) -> str:
    failing = await SC.failing_site_tests(db, t.partition)
    capas = await SC.raise_ww_capas(db, t.partition, actor, failing, days_ago(6))
    return f"{len(failing)} exceedances, CAPAs {', '.join(c.refNo for c in capas) or 'already raised'}"


async def seed(db: AsyncSession, t: Tenant) -> str:
    if not (await load_flags(db, t.partition)).get("ff_apparel"):
        return "skipped: apparel features are off for this company"
    proc, ehs = await _user(db, t, "procurement.owner"), await _user(db, t, "esg.admin")
    if proc is None or ehs is None:
        return "skipped: the company's users were not found"
    setting = (await db.execute(select(M.EsgTenantSetting).where(M.EsgTenantSetting.partition == t.partition))).scalar_one()
    now = clock.now()  # the screening date is written into the supplier finding
    out: dict[str, int | str] = {}
    vc, chem = await _ctx(db, t, proc, setting), await _ctx(db, t, ehs, setting)

    # 1. limits
    out["limits"] = await Z.ensure_limits(db, t.partition)

    # 2. the sites' restricted-substance list and lab results (before the register is built from the site lines)
    out["sites"] = await _site_chemistry(db, t, setting)

    # 3. facilities -> partners, in the latest partner year
    fy = (await db.execute(select(func.max(M.ValueChainPartner.fyLabel)).where(M.ValueChainPartner.partition == t.partition))).scalar_one_or_none()
    if fy is None:
        return "skipped: no value-chain partners"
    flagged = sorted([p for p in (await db.execute(select(M.ValueChainPartner).where(
        M.ValueChainPartner.partition == t.partition, M.ValueChainPartner.fyLabel == fy))).scalars() if p.isTwoPct or p.isTopTen],
        key=lambda p: -p.spendInr)
    by_cat: dict[str, list[M.ValueChainPartner]] = {}
    for p in flagged:
        by_cat.setdefault(p.category, []).append(p)

    def partner(key: tuple[str, int]) -> M.ValueChainPartner | None:
        cat, rank = key
        lst = by_cat.get(cat) or []
        return lst[rank] if rank < len(lst) else None

    template = H.template_of(setting)
    header, rows = H.sample_rows(template)
    content = H.sample_csv(template)
    for hid, name, country, *_ in H.SAMPLE_FACILITIES:
        if (await db.execute(select(EsgHiggFacility).where(EsgHiggFacility.partition == t.partition, EsgHiggFacility.higgId == hid))).scalar_one_or_none():
            continue
        cat, rank, share = FACILITY_PARTNER[hid]
        p = partner((cat, rank))
        db.add(EsgHiggFacility(partition=t.partition, higgId=hid, facilityName=name, country=country, partnerCode=p.code if p else None,
                               sharePct=share if p else None, updatedById=proc.id))
    await db.flush()

    # 4. the sample import
    ev = await _evidence(db, vc, content, HIGG_FILE, "text/csv", "higg_import")
    if (await db.execute(select(EsgHiggImport.id).where(EsgHiggImport.partition == t.partition, EsgHiggImport.sha256 == ev.sha256))).first():
        out["higg"] = "already imported"
    else:
        imp = await H.run_import(db, vc, file_name=HIGG_FILE, sha=ev.sha256, evidence_id=ev.id, header=header, rows=rows, t=template, fy=None,
                                 now=now)
        out["higg"] = f"{imp.filed} filed, {imp.unmapped} unmapped"

    # 5. the conformance register
    site = (await db.execute(select(M.EsgSiteChemical.productName, M.EsgSiteChemical.supplierName).where(
        M.EsgSiteChemical.partition == t.partition).distinct().order_by(M.EsgSiteChemical.productName, M.EsgSiteChemical.supplierName))).all()
    listed = [(n, f, ["Level 1", "Level 2", "Level 3"][i % 3]) for i, (n, f) in enumerate(site)]
    seen = {(n, f) for n, f, _ in listed}
    for lines in INVENTORY.values():
        for prod, form, _cas, _kg, _use, level in lines:
            if level and (prod, form) not in seen:
                listed.append((prod, form, level))
                seen.add((prod, form))
    valid_until = date(fy_start(as_of()).year + 1, 3, 31).strftime("%d-%m-%Y")
    lheader = ["Product Name", "Formulator", "Conformance Level", "Valid Until", "Reference ID"]
    lrows = [{"Product Name": n, "Formulator": f or "", "Conformance Level": lv, "Valid Until": valid_until,
              "Reference ID": f"{t.codePrefix}-CR-{i + 1:05d}"} for i, (n, f, lv) in enumerate(listed)]
    lcontent = _csv(lheader, lrows)
    lev = await _evidence(db, chem, lcontent, LIST_FILE, "text/csv", "zdhc_list")
    new_list = not (await db.execute(select(EsgZdhcList.id).where(EsgZdhcList.partition == t.partition, EsgZdhcList.sha256 == lev.sha256))).first()
    if new_list:
        version = f"{t.shortName} MRSL conformance register, {as_of():%B %Y} (from formulators' declarations)"
        lst = await Z.save_list(db, chem, file_name=LIST_FILE, sha=lev.sha256, evidence_id=lev.id, kind="MRSL_CONFORMANCE", version=version,
                                header=lheader, rows=lrows, now=now)
        out["conformanceRegister"] = f"{lst.rows} products"
    else:
        out["conformanceRegister"] = "unchanged"

    # 6. supplier inventories
    added = 0
    for key, lines in INVENTORY.items():
        p = partner(key)
        if p is None:
            continue
        for prod, form, cas, kg, use, _lv in lines:
            if (await db.execute(select(EsgSupplierChemical.id).where(EsgSupplierChemical.partition == t.partition, EsgSupplierChemical.partnerCode == p.code,
                                                                      EsgSupplierChemical.productName == prod))).first():
                continue
            db.add(EsgSupplierChemical(partition=t.partition, partnerCode=p.code, productName=prod, formulator=form, casNumber=cas, quantityKg=kg,
                                       usage=use, sourceType="manual", sourceRef=f"{fy} chemical inventory sent by the supplier",
                                       ingestedById=ehs.id, ingestedAt=now))
            added += 1
    out["inventoryLines"] = added
    await db.flush()
    if added or new_list:
        rules, _lst = await Z.screen_rules(db, t.partition, now.date())
        s = await Z.screen_suppliers(db, chem, rules, now)
        out["screened"] = f"{s['screened']} ({s['notFound']} not on the register)"

    # 7. supplier wastewater tests
    tests = 0
    for key, facility, (mo, dd), results in TESTS:
        p = partner(key)
        sampled = _in_year(fy, mo, dd)
        if p is None or sampled > as_of() or (await db.execute(select(EsgSupplierWwTest.id).where(
                EsgSupplierWwTest.partition == t.partition, EsgSupplierWwTest.partnerCode == p.code, EsgSupplierWwTest.sampleDate == sampled))).first():
            continue
        made = await Z.record_tests(db, chem, partner_code=p.code, facility=facility, sample_date=sampled, lab=LAB,
                                    results=[{"parameter": a, "value": v, "unit": u} for a, v, u in results], evidence_id=None, now=now)
        tests += len(made)
    out["wastewaterResults"] = tests

    # 8. a CAPA for every site wastewater exceedance
    out["siteWastewater"] = await _wastewater_capas(db, t, ehs)
    await db.flush()
    return ", ".join(f"{k} {v}" for k, v in out.items())
