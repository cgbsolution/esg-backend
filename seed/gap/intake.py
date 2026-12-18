"""Reading bills (WS2A).

1. Each company gets an inbound address tag, ``bills+<tag>@`` (``settingsJson.inboundTag``).
2. Every site gets an electricity meter. Unit 08 carries the account printed on the
   synthetic BESCOM bills of the golden set; Unit 06 the gas and water accounts.
   Every other site carries the consumer number and meter printed on its own
   bills (``seed.esg_demo.documents.site_accounts``).
3. Unit 08's contributor has uploaded the April BESCOM bill (16 Apr to 15 May) and
   confirmed it. April is already approved, so only its 15 days of May are a draft,
   waiting for the next bill: the demo is to upload ``bescom-ht-2026-05.pdf`` from
   ``tests/fixtures/bills``, which completes May and starts June.

Safe to run again: meters are matched by account, the bill by its SHA-256.
"""

from __future__ import annotations

import hashlib

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.esg import models as M
from app.esg.access import EsgCtx, _perm_set
from app.esg.common import site_map
from app.esg.flags import load_flags
from app.esg.intake import service as S
from app.esg.models_intake import DOC_CONFIRMED, DOC_DRAFTED, EsgDocument, EsgSiteMeter
from app.models.user import User
from seed import clock
from seed.esg_demo import documents as D
from seed.gap.bills import BILLS, render
from seed.tenants import Tenant

DEMO_BILL = "bescom-ht-2026-04.pdf"
KNOWN = {  # site slot -> (kind, issuer, account, meter number, label)
    "S08": [("ELECTRICITY", "BESCOM", "HTB-58213", "BM7731042", "HT supply, main incomer"),
            ("OPEN_ACCESS", "SAMPLE SOLAR DEVELOPER", "OA-KA-55102", None, "Open-access solar")],
    "S06": [("GAS", "SAMPLE CITY GAS", "BP-7712045", None, "PNG, boiler house"),
            ("WATER", "SAMPLE CITY WATER BOARD", "WB-NDS-40917", None, "Municipal water")],
}


async def _meters(db: AsyncSession, t: Tenant) -> int:
    sites = await site_map(db, t.partition)
    by_code = {s["code"]: p for p, s in sites.items()}
    have = {(m.kind, m.accountNo) for m in (await db.execute(select(EsgSiteMeter).where(EsgSiteMeter.partition == t.partition))).scalars()}
    added = 0
    for s in t.sites:
        plant = by_code.get(t.code(s["code"]))
        if plant is None:
            continue
        acc, meter_no = D.site_accounts(t.code(s["code"]), s.get("type", ""), s.get("state", ""))
        rows = KNOWN.get(s["code"]) or [("ELECTRICITY", D.electricity_issuer(s.get("state", "")), acc["ELEC"], meter_no, "Main incomer")]
        for kind, issuer, acc, meter, label in rows:
            if (kind, acc) in have:
                continue
            db.add(EsgSiteMeter(partition=t.partition, plantId=plant, kind=kind, issuer=issuer, accountNo=acc, meterNo=meter, label=label, active=True))
            added += 1
    return added


async def _demo_bill(db: AsyncSession, t: Tenant) -> str:
    if clock.review_month() != clock.AUTHORED_REVIEW:
        return "April 2026 test bill not loaded (the seed's months are not the tests' months)"
    bill = next(b for b in BILLS if b.file == DEMO_BILL)
    content = render(bill)
    sha = hashlib.sha256(content).hexdigest()
    doc = (await db.execute(select(EsgDocument).where(EsgDocument.partition == t.partition, EsgDocument.sha256 == sha))).scalar_one_or_none()
    if doc is not None and doc.status == DOC_CONFIRMED:
        doc.draftsJson, _ = await S.apply_drafts(db, doc, S._targets(doc))  # drafts in the shape of this version
        await db.commit()
        return "April bill already confirmed"
    user = (await db.execute(select(User).where(User.email == t.email("contributor.s08")))).scalar_one_or_none()
    sites = await site_map(db, t.partition)
    plant = next((p for p, s in sites.items() if s["code"] == t.code("S08")), None)
    if user is None or plant is None:
        return "no Unit 08 contributor"
    if doc is None:
        doc = await S.ingest(db, partition=t.partition, user=user, content=content, filename=DEMO_BILL, mime="application/pdf",
                             channel="WEB", plant_id=plant)
        await db.commit()
        await S.start(S.payload_of(doc))
        await db.refresh(doc)
    if doc.status != DOC_DRAFTED:
        return f"April bill not read: {doc.errorCode} {doc.error}"
    setting = (await db.execute(select(M.EsgTenantSetting).where(M.EsgTenantSetting.partition == t.partition))).scalar_one()
    ctx = EsgCtx(user=user, partition=t.partition, setting=setting, site_ids=[plant], all_sites=False,
                 perms=await _perm_set(db, user.id), flags=await load_flags(db, t.partition))
    await S.confirm(db, ctx, doc, {}, [], None, [])
    months = ", ".join(f"{d['month'][:7]} {d['state']}" for d in await S.live_drafts(db, doc))
    return f"April bill read and confirmed ({months})"


async def seed(db: AsyncSession, t: Tenant) -> str:
    setting = (await db.execute(select(M.EsgTenantSetting).where(M.EsgTenantSetting.partition == t.partition))).scalar_one()
    tag = {"ktw": "ktw", "page-demo": "page"}.get(t.slug, t.slug)
    if (setting.settingsJson or {}).get("inboundTag") != tag:
        setting.settingsJson = {**(setting.settingsJson or {}), "inboundTag": tag}
    added = await _meters(db, t)
    await db.commit()
    return f"inbound bills+{tag}@, meters added {added}; {await _demo_bill(db, t)}"
