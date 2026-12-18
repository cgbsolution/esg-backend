"""Factor library and Scope 3 by line item (WS3).

1. Library entries:
   - IPCC 2006 defaults for stationary combustion (diesel / HSD, LPG, PNG, petrol,
     furnace oil) and road diesel, per TJ by gas, and refrigerant blends by
     composition. These are checked values, approved at setup, for reference.
     Scope 1 and 2 are still calculated from the published factor set.
   - CEA grid factors, one version per financial year, with the same values and
     versions as the published factor sets (app.esg.catalog.CEA_GRID).
   - DEFRA / DESNZ and India EEIO defaults. Their values were not checked against the
     source here, so they are seeded as NEEDS_SOURCE_CHECK with no value and a "To confirm"
     citation. They are never selected until someone fills them in and a second person
     approves them. The list is in docs/gap-build/factor-gaps.md.
2. A relevance screen for all 15 categories (on the first year, later years
   inherit it). For PAGE_DEMO every justification asks the business team
   to confirm it.
3. The mapping table: material groups and modes to factor activities.
4. Purchase-register lines for category 1, FY 2025-26: one line per supplier,
   spend only. They were made from the generated value-chain register, not from
   real customer data. Sent by the procurement owner, approved by the
   sustainability lead.
5. A restatement run that moves Scope 3 to line items (engine 2), so the
   figures shown are by line, and its reason is on record.
6. Supplier-specific factors for three suppliers, sent for approval and not yet
   approved. Approving them is the demo: the method share and data-quality score
   move, and the next run has to be a restatement.

Safe to run again: factors are matched by code and version, mappings by key,
the batch by its SHA-256, and the restatement run only happens while the latest
run is not by line item.
"""

from __future__ import annotations

import csv
import hashlib
import io
from datetime import date, datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.esg import models as M
from app.esg import models_scope3 as S
from app.esg.access import audit
from app.esg.calc import S3_ENGINES, pending_changes, run_calculation
from app.esg.catalog import CEA_GRID
from app.esg.common import latest_run
from app.models.user import User
from seed import clock
from seed.tenants import Tenant

BATCH_FY = "FY 2025-26"
IPCC_URL = "https://www.ipcc-nggip.iges.or.jp/public/2006gl/vol2.html"
IPCC_LICENCE = "IPCC material; free to reuse with attribution to the IPCC."
IPCC_STATIONARY = ("IPCC 2006 Guidelines for National Greenhouse Gas Inventories, Vol. 2 Energy: Ch. 1 Table 1.4 (CO2 default) and "
                   "Ch. 2 Table 2.3 (CH4 and N2O, manufacturing industries and construction). kg of gas per TJ on a net calorific value basis.")
IPCC_ROAD = ("IPCC 2006 Guidelines, Vol. 2 Energy, Ch. 3 Mobile combustion: Table 3.2.1 (CO2) and Table 3.2.2 (CH4 and N2O, road transport, "
             "diesel). kg of gas per TJ.")
BLEND_CITE = ("Composition by mass per ASHRAE Standard 34 designation; each gas is turned into CO2e with the company's GWP set "
              "(IPCC AR5 WG1 Ch. 8 Table 8.A.1 for AR5).")
TODO_DESNZ = ("To confirm: take the value from the UK Government GHG Conversion Factors for Company Reporting (DESNZ), the edition for the year, "
              "https://www.gov.uk/government/collections/government-conversion-factors-for-company-reporting . Note the table and row.")
TODO_EEIO = ("To confirm: take the value from an India environmentally-extended input-output model (for example one derived from Exiobase), "
             "in kg CO2e per rupee at the year's prices, and note the sector mapping used.")
SEEDER = "system:setup"


def _f(code, version, name, source, source_version, region, at, unit, scope, cat, level, valid_from, citation, *, valid_to=None,
       gases=None, co2e=None, url=None, licence=None, status=S.F_APPROVED, published=None) -> dict:
    return dict(code=code, version=version, name=name, source=source, sourceVersion=source_version, region=region, activityType=at,
                activityUnit=unit, scope=scope, scope3Category=cat, level=level, validFrom=valid_from, validTo=valid_to, gasesJson=gases,
                co2ePerUnit=co2e, citation=citation, citationUrl=url, licenceNote=licence, status=status, publishedDate=published)


def library() -> list[dict]:
    d06 = date(2006, 4, 1)
    rows = [
        _f("IPCC_STAT_DIESEL", 1, "Diesel / HSD (gas/diesel oil), stationary combustion", "IPCC", "IPCC 2006", "GLOBAL", "fuel.diesel", "TJ", "S1",
           None, "DEFAULT", d06, IPCC_STATIONARY, gases={"CO2": 74100.0, "CH4": 3.0, "N2O": 0.6}, url=IPCC_URL, licence=IPCC_LICENCE),
        _f("IPCC_STAT_LPG", 1, "LPG, stationary combustion", "IPCC", "IPCC 2006", "GLOBAL", "fuel.lpg", "TJ", "S1", None, "DEFAULT", d06,
           IPCC_STATIONARY, gases={"CO2": 63100.0, "CH4": 1.0, "N2O": 0.1}, url=IPCC_URL, licence=IPCC_LICENCE),
        _f("IPCC_STAT_NATURAL_GAS", 1, "PNG (natural gas), stationary combustion", "IPCC", "IPCC 2006", "GLOBAL", "fuel.natural_gas", "TJ", "S1",
           None, "DEFAULT", d06, IPCC_STATIONARY, gases={"CO2": 56100.0, "CH4": 1.0, "N2O": 0.1}, url=IPCC_URL, licence=IPCC_LICENCE),
        _f("IPCC_STAT_PETROL", 1, "Petrol (motor gasoline), stationary combustion", "IPCC", "IPCC 2006", "GLOBAL", "fuel.petrol", "TJ", "S1", None,
           "DEFAULT", d06, IPCC_STATIONARY, gases={"CO2": 69300.0, "CH4": 3.0, "N2O": 0.6}, url=IPCC_URL, licence=IPCC_LICENCE),
        _f("IPCC_STAT_FURNACE_OIL", 1, "Furnace oil (residual fuel oil), stationary combustion", "IPCC", "IPCC 2006", "GLOBAL", "fuel.furnace_oil",
           "TJ", "S1", None, "DEFAULT", d06, IPCC_STATIONARY, gases={"CO2": 77400.0, "CH4": 3.0, "N2O": 0.6}, url=IPCC_URL, licence=IPCC_LICENCE),
        _f("IPCC_ROAD_DIESEL", 1, "Diesel in road vehicles", "IPCC", "IPCC 2006", "GLOBAL", "fuel.diesel_road", "TJ", "S1", None, "DEFAULT", d06,
           IPCC_ROAD, gases={"CO2": 74100.0, "CH4": 3.9, "N2O": 3.9}, url=IPCC_URL, licence=IPCC_LICENCE),
        _f("IPCC_ROAD_PETROL", 1, "Petrol in road vehicles", "IPCC", "IPCC 2006", "GLOBAL", "fuel.petrol", "TJ", "S1", None, "DEFAULT", d06,
           "To confirm: IPCC 2006 Vol. 2 Ch. 3 Table 3.2.2 gives CH4 and N2O for motor gasoline by emission-control technology. Choose the row "
           "for the vehicles used and enter CO2 (Table 3.2.1), CH4 and N2O per TJ.", url=IPCC_URL, licence=IPCC_LICENCE, status=S.F_CHECK),
        _f("REFRIGERANT_R410A", 1, "R-410A (HFC-32 50%, HFC-125 50%)", "IPCC", "AR5 GWP, ASHRAE 34 composition", "GLOBAL", "refrigerant.R-410A", "kg",
           "S1", None, "DEFAULT", d06, BLEND_CITE, gases={"HFC-32": 0.5, "HFC-125": 0.5}),
        _f("REFRIGERANT_R32", 1, "R-32 (HFC-32)", "IPCC", "AR5 GWP", "GLOBAL", "refrigerant.R-32", "kg", "S1", None, "DEFAULT", d06, BLEND_CITE,
           gases={"HFC-32": 1.0}),
        _f("REFRIGERANT_R134A", 1, "R-134a (HFC-134a)", "IPCC", "AR5 GWP", "GLOBAL", "refrigerant.R-134a", "kg", "S1", None, "DEFAULT", d06,
           BLEND_CITE, gases={"HFC-134a": 1.0}),
        _f("REFRIGERANT_R22", 1, "R-22 (HCFC-22)", "IPCC", "AR5 GWP", "GLOBAL", "refrigerant.R-22", "kg", "S1", None, "DEFAULT", d06, BLEND_CITE,
           gases={"HCFC-22": 1.0}),
        _f("REFRIGERANT_R404A", 1, "R-404A (HFC-125 44%, HFC-143a 52%, HFC-134a 4%)", "IPCC", "AR5 GWP, ASHRAE 34 composition", "GLOBAL",
           "refrigerant.R-404A", "kg", "S1", None, "DEFAULT", d06, BLEND_CITE, gases={"HFC-125": 0.44, "HFC-143a": 0.52, "HFC-134a": 0.04}),
    ]
    # CEA: one version per financial year, with the values the published factor sets use
    # (app.esg.catalog.CEA_GRID), so the library and the factor sets never disagree. Only the
    # versions CEA had released by the seed's date are there; the latest carries forward.
    released = [x for x in CEA_GRID if x[3] <= clock.as_of()] or CEA_GRID[:1]
    for v, (y, value, ver, rel) in enumerate(released, start=1):
        last = v == len(released)
        fy = f"FY {y}-{str(y + 1)[2:]}"
        rows.append(_f("CEA_GRID_IN", v, f"Grid electricity, all-India weighted average ({fy})", "CEA", f"CO2 Baseline Database v{ver}",
                       "IN", "electricity.grid", "kWh", "S2", None, "NATIONAL", date(y, 4, 1),
                       f"CEA CO2 Baseline Database for the Indian Power Sector, version {ver}, released {rel:%d %b %Y}: weighted average "
                       f"emission factor of the grid for {fy}, {value} tCO2/MWh"
                       + ("; used for later years until CEA publishes the next version." if last else "."),
                       valid_to=None if last else date(y + 1, 4, 1), co2e=value,
                       url="https://cea.nic.in/cdm-co2-baseline-database/", licence="Government of India publication.", published=rel))
    desnz = [("freight.road", "tkm", 4, "Road freight, average HGV"), ("freight.rail", "tkm", 4, "Rail freight"),
             ("freight.sea", "tkm", 4, "Sea freight, container ship"), ("freight.air", "tkm", 4, "Air freight"),
             ("travel.air", "pkm", 6, "Air travel, economy, with radiative forcing"), ("travel.rail_road", "pkm", 6, "Rail and bus travel"),
             ("travel.hotel", "night", 6, "Hotel stay, per room night"), ("commute.bus", "pkm", 7, "Commuting by bus"),
             ("commute.car", "pkm", 7, "Commuting by car, average"), ("commute.two_wheeler", "pkm", 7, "Commuting by motorbike, average"),
             ("waste.landfill", "t", 5, "Commercial and industrial waste to landfill"), ("waste.incineration", "t", 5, "Waste incinerated")]
    for at, unit, cat, name in desnz:
        cat = None if at.startswith("waste.") else cat  # waste factors serve category 5 and the end-of-life split in 12
        rows.append(_f(f"DESNZ_{at.upper().replace('.', '_')}", 1, name, "DEFRA", "DESNZ, edition to confirm", "GLOBAL", at, unit, "S3", cat, "DEFAULT",
                       date(2024, 4, 1), TODO_DESNZ, licence="Open Government Licence v3.0.", status=S.F_CHECK))
    eeio = [("spend.fabric", "Textile fabrics"), ("spend.yarn", "Yarn and fibres"), ("spend.elastic_trims", "Elastic, lace and trims"),
            ("spend.packaging", "Paper and plastic packaging"), ("spend.chemicals", "Dyes and chemicals"), ("spend.services", "Business services"),
            ("spend.capital_goods", "Machinery and construction"), ("spend.freight", "Freight services"), ("spend.travel", "Travel services")]
    for at, name in eeio:
        cat = {"spend.capital_goods": 2, "spend.freight": 4, "spend.travel": 6}.get(at, 1)
        rows.append(_f(f"EEIO_IN_{at.split('.')[1].upper()}", 1, f"{name}, spend-based (India EEIO)", "EEIO", "Exiobase-derived, edition to confirm",
                       "IN", at, "INR", "S3", cat, "DEFAULT", date(2023, 4, 1), TODO_EEIO, status=S.F_CHECK))
    return rows


RELEVANCE = {
    1: (S.RELEVANT, "Fabric, yarn, elastic, trims and packaging are the largest share of the footprint."),
    2: (S.RELEVANT, "Machines and buildings for new units are bought each year."),
    3: (S.RELEVANT, "Upstream emissions of diesel and grid electricity (well-to-tank, transmission and distribution losses)."),
    4: (S.RELEVANT, "Inbound freight of fabric, yarn and trims to the units, paid for by the company."),
    5: (S.RELEVANT, "Cutting waste, packaging waste and sludge sent off site."),
    6: (S.RELEVANT, "Flights and rail travel of staff."),
    7: (S.RELEVANT, "A large workforce commutes daily to the units."),
    8: (S.NOT_RELEVANT, "Leased warehouses and offices are under the company's operational control and already in Scope 1 and 2."),
    9: (S.RELEVANT, "Outbound distribution to distributors and stores."),
    10: (S.NOT_RELEVANT, "Garments are sold finished; customers do not process them further."),
    11: (S.NOT_RELEVANT, "Garments use no energy or fuel in use; consumer washing is optional under the GHG Protocol and is excluded."),
    12: (S.RELEVANT, "Garments sold are discarded at the end of their life."),
    13: (S.NOT_RELEVANT, "The company does not lease out assets it owns."),
    14: (S.UNDECIDED, None),
    15: (S.NOT_RELEVANT, "No equity investments or project finance beyond treasury deposits."),
}

MAPPINGS = [(1, "Fabric", "spend.fabric"), (1, "Yarn", "spend.yarn"), (1, "Elastic and trims", "spend.elastic_trims"), (1, "Trims", "spend.elastic_trims"),
            (1, "Packaging", "spend.packaging"), (1, "Dyes and chemicals", "spend.chemicals"), (1, "Services", "spend.services"),
            (2, "Machinery", "spend.capital_goods"), (4, "Road", "freight.road"), (4, "Rail", "freight.rail"), (4, "Sea", "freight.sea"),
            (4, "Air", "freight.air"), (9, "Road", "freight.road"), (9, "Rail", "freight.rail"), (6, "Flight", "travel.air"),
            (6, "Hotel", "travel.hotel"), (7, "Bus", "commute.bus"), (7, "Two-wheeler", "commute.two_wheeler"), (7, "Car", "commute.car")]
MATERIAL = {"FABRIC_MILL": "Fabric", "YARN": "Yarn", "ELASTIC_TRIMS": "Elastic and trims", "PACKAGING": "Packaging"}
SET_SPEND = {"FABRIC_MILL": 0.0095, "YARN": 0.0085, "PACKAGING": 0.006}  # the published set's spend factors, kg CO2e per rupee


async def _user(db: AsyncSession, t: Tenant, local: str) -> User | None:
    return (await db.execute(select(User).where(User.email == t.email(local)))).scalar_one_or_none()


async def _library(db: AsyncSession, t: Tenant, now: datetime) -> tuple[int, int]:
    have = {(c, v) for c, v in (await db.execute(select(S.EsgFactor.code, S.EsgFactor.version).where(S.EsgFactor.partition == t.partition))).all()}
    made = check = 0
    for r in library():
        if (r["code"], r["version"]) in have:
            continue
        approved = r["status"] == S.F_APPROVED
        db.add(S.EsgFactor(partition=t.partition, kind="PER_UNIT", verified=False, makerId=SEEDER, submittedAt=now if approved else None,
                           decidedAt=now if approved else None,
                           decisionNote="Checked against the cited source when the library was set up." if approved else None, **r))
        made += 1
        check += r["status"] == S.F_CHECK
    if made:
        await db.flush()
        await audit(db, t.partition, None, "FACTOR_SEED", "EsgFactor", None, {"created": made, "needsSourceCheck": check}, actor_label="Setup")
    return made, check


async def _relevance(db: AsyncSession, t: Tenant, lead: User, now: datetime) -> int:
    if (await db.execute(select(S.EsgScope3Relevance.id).where(S.EsgScope3Relevance.partition == t.partition))).first():
        return 0
    first = (await db.execute(select(M.EsgReportingPeriod.fy).where(M.EsgReportingPeriod.partition == t.partition)
                              .order_by(M.EsgReportingPeriod.fy))).scalars().first()
    for n, (rel, just) in RELEVANCE.items():
        if just and t.partition == "PAGE_DEMO":
            just = f"{just} To confirm with the company's business team."
        db.add(S.EsgScope3Relevance(partition=t.partition, fy=first, category=n, relevance=rel, justification=just, updatedById=lead.id, updatedAt=now))
    await db.flush()
    await audit(db, t.partition, lead, "S3_RELEVANCE", "EsgScope3Relevance", None, {"fy": first, "categories": 15}, reason="Initial screen")
    return 15


async def _mappings(db: AsyncSession, t: Tenant, admin: User) -> int:
    have = {(c, k.lower()) for c, k in (await db.execute(select(S.EsgScope3Mapping.category, S.EsgScope3Mapping.keyValue).where(
        S.EsgScope3Mapping.partition == t.partition))).all()}
    n = 0
    for cat, key, at in MAPPINGS:
        if (cat, key.lower()) not in have:
            db.add(S.EsgScope3Mapping(partition=t.partition, category=cat, keyValue=key, activityType=at, updatedById=admin.id))
            n += 1
    await db.flush()
    return n


async def _partners(db: AsyncSession, t: Tenant) -> list[M.ValueChainPartner]:
    return (await db.execute(select(M.ValueChainPartner).where(M.ValueChainPartner.partition == t.partition, M.ValueChainPartner.fyLabel == BATCH_FY,
                                                              M.ValueChainPartner.category.in_(list(MATERIAL))).order_by(M.ValueChainPartner.code))).scalars().all()


async def _batch(db: AsyncSession, t: Tenant, proc: User, lead: User, now: datetime) -> int:
    partners = await _partners(db, t)
    if not partners:
        return 0
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["category", "description", "supplier_code", "material_group", "quantity", "unit", "completeness"])
    for p in partners:
        w.writerow([1, f"Purchases from {p.name}", p.code, MATERIAL[p.category], f"{p.spendInr:.2f}", "INR", 1])
    content = buf.getvalue().encode()
    sha = hashlib.sha256(content).hexdigest()
    if (await db.execute(select(S.EsgScope3Batch.id).where(S.EsgScope3Batch.partition == t.partition, S.EsgScope3Batch.sha256 == sha))).first():
        return 0
    b = S.EsgScope3Batch(partition=t.partition, fy=BATCH_FY, name=f"Category 1 purchase register {BATCH_FY}", sourceType="manual",
                         sourceRef="purchase-register-FY2025-26.csv (generated demo file, not real data)", sha256=sha, status=S.B_APPROVED,
                         rowCount=len(partners), makerId=proc.id, checkerId=lead.id, decidedAt=now,
                         decisionNote="Totals agree with the ERP spend by material group for the year, within rounding.")
    db.add(b)
    await db.flush()
    for i, p in enumerate(partners, start=2):
        db.add(S.EsgScope3Line(partition=t.partition, batchId=b.id, fy=BATCH_FY, category=1, rowNo=i, description=f"Purchases from {p.name}",
                               partnerId=p.id, supplierName=p.name, materialGroup=MATERIAL[p.category], quantity=float(p.spendInr), unit="INR",
                               region="IN", completeness=1, rawJson={"supplier_code": p.code, "material_group": MATERIAL[p.category]}))
    await db.flush()
    await audit(db, t.partition, proc, "S3_BATCH_SUBMIT", "EsgScope3Batch", b.id, {"fy": BATCH_FY, "lines": len(partners), "sha256": sha})
    await audit(db, t.partition, lead, "S3_BATCH_APPROVE", "EsgScope3Batch", b.id, {"fy": BATCH_FY, "lines": len(partners)},
                before={"status": S.B_SUBMITTED}, after={"status": S.B_APPROVED}, reason=b.decisionNote)
    return len(partners)


async def _restate(db: AsyncSession, t: Tenant, lead: User) -> str | None:
    run = await latest_run(db, t.partition)
    if run is not None and run.engineVersion in S3_ENGINES and not await pending_changes(db, t.partition):
        return None
    fys = sorted({f for (f,) in (await db.execute(select(M.EsgReportingPeriod.fy).where(M.EsgReportingPeriod.partition == t.partition))).all()})
    reason = ("Scope 3 is now calculated line by line with the GHG Protocol method ladder (engine 2), and category 1 for "
              f"{BATCH_FY} by supplier from the purchase register.")
    run, _res, _ih, oh = await run_calculation(db, t.partition, fys, lead.id, kind="RESTATEMENT", title="Scope 3 by line item", reason=reason)
    await audit(db, t.partition, lead, "CALC_RESTATE", "EsgCalculationRun", run.id, {"fys": fys, "outputsHash": oh, "kind": "RESTATEMENT"},
                reason=reason)
    return run.id


async def _supplier_factors(db: AsyncSession, t: Tenant, admin: User, now: datetime) -> int:
    partners = [p for p in await _partners(db, t) if p.scope3EmissionsTco2e is None]
    n = 0
    for cat, kind, verified, keep in (("FABRIC_MILL", "PER_UNIT", True, 0.62), ("YARN", "ALLOCATION", False, 0.7), ("PACKAGING", "PER_UNIT", False, 0.6)):
        p = max((x for x in partners if x.category == cat), key=lambda x: (x.spendInr, x.code), default=None)
        if p is None:
            continue
        code = f"SUP_{p.code.replace('-', '_')}_C1"
        if (await db.execute(select(S.EsgFactor.id).where(S.EsgFactor.partition == t.partition, S.EsgFactor.code == code))).first():
            continue
        kg = round(SET_SPEND[cat] * keep, 6)
        common = dict(partition=t.partition, code=code, version=1, source="SUPPLIER", region="IN", activityType="*", activityUnit="INR", scope="S3",
                      scope3Category=1, level="SUPPLIER", partnerId=p.id, kind=kind, validFrom=date(2025, 4, 1), publishedDate=date(2026, 5, 15),
                      verified=verified, status=S.F_SUBMITTED, makerId=admin.id, submittedAt=now,
                      citation=(f"{p.name}: value-chain questionnaire response for {BATCH_FY}"
                                + (", verified by a third party" if verified else ", not verified") + ". Generated demo data, not a real disclosure."))
        if kind == "PER_UNIT":
            f = S.EsgFactor(name=f"{p.name}: emissions per rupee of purchases", sourceVersion=f"Questionnaire {BATCH_FY}", co2ePerUnit=kg, **common)
        else:
            share = 22.5
            facility = round(p.spendInr * kg / 1000 / (share / 100), 1)
            f = S.EsgFactor(name=f"{p.name}: facility total, the company's share of output", sourceVersion=f"Questionnaire {BATCH_FY}",
                            facilityTco2e=facility, sharePct=share, **common)
        db.add(f)
        await db.flush()
        from app.esg.routers.factors import preview

        f.impactJson = await preview(db, t.partition, admin.id, f)
        await audit(db, t.partition, admin, "FACTOR_SUBMIT", "EsgFactor", f.id, {"code": f.code, "version": 1, "impact": f.impactJson.get("summary")})
        n += 1
    return n


async def seed(db: AsyncSession, t: Tenant) -> str:
    now = datetime.now(timezone.utc)
    admin, lead, proc = await _user(db, t, "esg.admin"), await _user(db, t, "sustainability.lead"), await _user(db, t, "procurement.owner")
    if not (admin and lead and proc):
        return "skipped: demo users missing"
    made, check = await _library(db, t, now)
    rel = await _relevance(db, t, lead, now)
    maps = await _mappings(db, t, admin)
    lines = await _batch(db, t, proc, lead, now)
    await db.flush()
    run = await _restate(db, t, lead)
    sup = await _supplier_factors(db, t, admin, now)
    return (f"library +{made} ({check} need a source check), relevance +{rel}, mappings +{maps}, batch lines +{lines}, "
            f"restatement {'run' if run else 'not needed'}, supplier factors sent +{sup}")
