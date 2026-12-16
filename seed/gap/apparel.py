"""Apparel standards (WS4): Higg FEM imports and ZDHC chemistry for suppliers.

1. ZDHC wastewater limits (V2.2 foundational, cited) for the company.
2. The five fictional facilities of the synthetic Higg FEM sample, mapped to five flagged
   FY 2025-26 partners (two fabric mills, a yarn spinner, an elastic-tape maker and a
   packaging supplier) with the company's share of each facility's output.
3. The sample imported as it would be from the Higg screen: five assessments wait in
   the review queue (source ``higg_import``) and pre-fill the partners' questionnaires.
   None is accepted here: FY 2025-26 results are issued, and accepting one changes the
   partner's Scope 3 figure and asks for a restatement, which is a person's decision.
4. A synthetic ZDHC conformance list (generated, not a ZDHC Gateway export) holding every
   product of the company's own site inventories and most supplier products.
5. Chemical inventories for three suppliers. One product of the first fabric mill is not on
   the list, so it is screened NOT_FOUND, becomes a Chemical management finding on the
   partner and contradicts the mill's "Yes" to MRSL conformance waiting in review.
6. Wastewater tests for two suppliers; the dye house's COD is above the ZDHC limit, which
   becomes a Wastewater finding and contradicts its "Yes" to wastewater compliance.

Safe to run again: rows are matched by natural key (file hash, product, sample date).
"""

from __future__ import annotations

import csv
import io
from datetime import date, datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.esg import models as M
from app.esg.access import EsgCtx, _perm_set, audit
from app.esg.apparel import higg as H
from app.esg.apparel import zdhc as Z
from app.esg.common import store_bytes
from app.esg.flags import load_flags
from app.esg.models_apparel import EsgHiggFacility, EsgHiggImport, EsgSupplierChemical, EsgSupplierWwTest, EsgZdhcList
from app.esg.social.forms import corporate_site
from app.models.user import User
from seed.tenants import Tenant

FY = "FY 2025-26"
UTC = timezone.utc
LIST_VERSION = "Synthetic demo list 2026-06 (generated; not a ZDHC Gateway export)"
LIST_FILE = "zdhc-conformance-demo.csv"
HIGG_FILE = "higg-fem-sample.csv"

# Higg facility -> (partner category, rank within that category among flagged partners, share of output %)
FACILITY_PARTNER = {
    "HG-DEMO-10001": ("FABRIC_MILL", 0, 40.0),
    "HG-DEMO-10002": ("YARN", 0, 25.0),
    "HG-DEMO-10003": ("ELASTIC_TRIMS", 0, 60.0),
    "HG-DEMO-10004": ("FABRIC_MILL", 1, 35.0),
    "HG-DEMO-10005": ("PACKAGING", 0, 50.0),
}
# Fictional products. (product, formulator, CAS, kg, usage, on the conformance list at level)
INVENTORY = {
    ("FABRIC_MILL", 0): [
        ("Demo Reactive Black RB-200", "Demo Dyestuff Co (demo)", None, 1_250, "Dyeing", "Level 3"),
        ("Demo Silicone Softener SF-40", "Demo Auxiliaries (demo)", None, 820, "Finishing", "Level 2"),
        ("Demo Wetting Agent WA-7", "Demo Auxiliaries (demo)", None, 410, "Pretreatment", "Level 1"),
        ("Demo Fixing Agent FX-9", "Demo Speciality Chem (demo)", None, 260, "Dyeing", None),  # not on the list
    ],
    ("YARN", 0): [
        ("Demo Spin Finish SP-3", "Demo Auxiliaries (demo)", None, 540, "Spinning", "Level 2"),
        ("Demo Optical Brightener OB-1", "Demo Dyestuff Co (demo)", None, 120, "Bleaching", "Level 1"),
    ],
    ("FABRIC_MILL", 1): [
        ("Demo Reactive Black RB-200", "Demo Dyestuff Co (demo)", None, 3_400, "Dyeing", "Level 3"),
        ("Demo Sequestering Agent SQ-5", "Demo Auxiliaries (demo)", None, 900, "Dyeing", "Level 2"),
        ("Demo Soaping Agent SO-2", "Demo Speciality Chem (demo)", None, 610, "Washing", "Level 1"),
    ],
}
# (partner key, facility, sample date, lab, [(parameter, value, unit)])
TESTS = [
    (("FABRIC_MILL", 1), "Demo Dye House", date(2025, 11, 18), "Demo Environmental Lab (NABL, demo)",
     [("pH", 7.4, "pH"), ("COD", 182.0, "mg/L"), ("BOD5", 24.0, "mg/L"), ("TSS", 38.0, "mg/L"), ("Colour (436 nm)", 5.2, "m-1"),
      ("Total chromium", 0.08, "mg/L")]),
    (("ELASTIC_TRIMS", 0), "Demo Elastic Tapes", date(2025, 12, 9), "Demo Environmental Lab (NABL, demo)",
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
                          capturedAt=datetime.now(UTC))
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


async def seed(db: AsyncSession, t: Tenant) -> str:
    if not (await load_flags(db, t.partition)).get("ff_apparel"):
        return "skipped: apparel features are off for this company"
    proc, ehs = await _user(db, t, "procurement.owner"), await _user(db, t, "esg.admin")
    if proc is None or ehs is None:
        return "skipped: demo users not found"
    setting = (await db.execute(select(M.EsgTenantSetting).where(M.EsgTenantSetting.partition == t.partition))).scalar_one()
    now = datetime.now(UTC)
    out: dict[str, int | str] = {}
    vc, chem = await _ctx(db, t, proc, setting), await _ctx(db, t, ehs, setting)

    # 1. limits
    out["limits"] = await Z.ensure_limits(db, t.partition)

    # 2. facilities -> partners
    flagged = sorted([p for p in (await db.execute(select(M.ValueChainPartner).where(
        M.ValueChainPartner.partition == t.partition, M.ValueChainPartner.fyLabel == FY))).scalars() if p.isTwoPct or p.isTopTen],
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

    # 3. the sample import
    ev = await _evidence(db, vc, content, HIGG_FILE, "text/csv", "higg_import")
    if (await db.execute(select(EsgHiggImport.id).where(EsgHiggImport.partition == t.partition, EsgHiggImport.sha256 == ev.sha256))).first():
        out["higg"] = "already imported"
    else:
        imp = await H.run_import(db, vc, file_name=HIGG_FILE, sha=ev.sha256, evidence_id=ev.id, header=header, rows=rows, t=template, fy=None,
                                 now=now)
        out["higg"] = f"{imp.filed} filed, {imp.unmapped} unmapped"

    # 4. the conformance list
    site = (await db.execute(select(M.EsgSiteChemical.productName, M.EsgSiteChemical.supplierName).where(
        M.EsgSiteChemical.partition == t.partition).distinct().order_by(M.EsgSiteChemical.productName, M.EsgSiteChemical.supplierName))).all()
    listed = [(n, f, ["Level 1", "Level 2", "Level 3"][i % 3]) for i, (n, f) in enumerate(site)]
    seen = {(n, f) for n, f, _ in listed}
    for lines in INVENTORY.values():
        for prod, form, _cas, _kg, _use, level in lines:
            if level and (prod, form) not in seen:
                listed.append((prod, form, level))
                seen.add((prod, form))
    lheader = ["Product Name", "Formulator", "Conformance Level", "Valid Until", "Reference ID"]
    lrows = [{"Product Name": n, "Formulator": f or "", "Conformance Level": lv, "Valid Until": "31-03-2027", "Reference ID": f"DEMO-{i + 1:05d}"}
             for i, (n, f, lv) in enumerate(listed)]
    lcontent = _csv(lheader, lrows)
    lev = await _evidence(db, chem, lcontent, LIST_FILE, "text/csv", "zdhc_list")
    new_list = not (await db.execute(select(EsgZdhcList.id).where(EsgZdhcList.partition == t.partition, EsgZdhcList.sha256 == lev.sha256))).first()
    if new_list:
        lst = await Z.save_list(db, chem, file_name=LIST_FILE, sha=lev.sha256, evidence_id=lev.id, kind="MRSL_CONFORMANCE", version=LIST_VERSION,
                                header=lheader, rows=lrows, now=now)
        out["zdhcList"] = f"{lst.rows} products"
    else:
        out["zdhcList"] = "unchanged"

    # 5. supplier inventories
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
                                       usage=use, sourceType="manual", sourceRef="FY 2025-26 chemical inventory sent by the supplier (demo)",
                                       ingestedById=ehs.id, ingestedAt=now))
            added += 1
    out["inventoryLines"] = added
    await db.flush()
    if added or new_list:
        rules, _lst = await Z.screen_rules(db, t.partition, now.date())
        s = await Z.screen_suppliers(db, chem, rules, now)
        out["screened"] = f"{s['screened']} ({s['notFound']} not on the list)"

    # 6. supplier wastewater tests
    tests = 0
    for key, facility, sampled, lab, results in TESTS:
        p = partner(key)
        if p is None or (await db.execute(select(EsgSupplierWwTest.id).where(EsgSupplierWwTest.partition == t.partition,
                                                                             EsgSupplierWwTest.partnerCode == p.code,
                                                                             EsgSupplierWwTest.sampleDate == sampled))).first():
            continue
        made = await Z.record_tests(db, chem, partner_code=p.code, facility=facility, sample_date=sampled, lab=lab,
                                    results=[{"parameter": a, "value": v, "unit": u} for a, v, u in results], evidence_id=None, now=now)
        tests += len(made)
    out["wastewaterResults"] = tests
    await db.flush()
    return ", ".join(f"{k} {v}" for k, v in out.items())
