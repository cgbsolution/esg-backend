"""The demo SafeOps360 instance: its feed API, reached only with a signed request.

It stands for the real SafeOps360 so the portal can be shown and tested end to
end: incidents and hours worked live in its own tables (``MockSafeOps360*``),
SafeOps360 signs each site-month off with the figures it approved, and the
instance can be switched off to show what the portal does when SafeOps360 is
down. Nothing here is a real company's safety record.

``GET /api/v1/esg-feed/monthly?from=YYYY-MM&to=YYYY-MM`` returns, for every
site-month with hours or incidents, the figures the ESG portal files, the
incident references behind each count, and SafeOps360's sign-off if any.
``GET /api/v1/incidents/{ref}`` returns one incident (what a deep link opens).
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timezone

from fastapi import FastAPI, HTTPException, Request
from sqlalchemy import select

from app.core.db import new_session

from ..models_social import MockSafeOps360Hours, MockSafeOps360Incident, MockSafeOps360Instance, MockSafeOps360Signoff
from . import client as K

app = FastAPI(title="SafeOps360 (demo instance)", docs_url=None, redoc_url=None, openapi_url=None)

RECORDABLE = ("FATALITY", "LTI", "MTC", "RWC")
HOURS = {"EMP_PERM": "MANHOURS_EMP_PERM_H", "EMP_OTHER": "MANHOURS_EMP_OTHER_H", "WRK_PERM": "MANHOURS_WRK_PERM_H",
         "WRK_OTHER": "MANHOURS_WRK_OTHER_H"}


def figures(incidents: list, hours: dict[str, float]) -> tuple[dict[str, float], dict[str, list[str]]]:
    """A site-month's figures, and the incidents each count is made of."""
    refs: dict[str, list[str]] = defaultdict(list)

    def add(code: str, ref: str) -> None:
        refs[code].append(ref)

    for i in sorted(incidents, key=lambda x: x.ref):
        g = i.personGroup
        if i.category == "LTI":
            add(f"LTI_{g}_COUNT", i.ref)
            add("LTI_COUNT", i.ref)
        if i.category == "FATALITY":
            add(f"FATALITY_{g}_COUNT", i.ref)
            add("FATALITY_COUNT", i.ref)
        if i.highConsequence and i.category != "FATALITY":
            add(f"HCI_{g}_COUNT", i.ref)
        if i.category in RECORDABLE:
            add(f"RECORDABLE_{g}_COUNT", i.ref)
            add("RECORDABLE_COUNT", i.ref)
        if i.category == "NEAR_MISS":
            add("NEAR_MISS_COUNT", i.ref)
        else:
            add("SAFETY_INCIDENT_COUNT", i.ref)
    figs: dict[str, float] = {}
    for bucket, code in HOURS.items():
        figs[code] = float(hours.get(bucket, 0.0))
    figs["MANHOURS_H"] = float(sum(figs[c] for c in HOURS.values()))
    figs["HS_TRAINED_COUNT"] = float(hours.get("HS_TRAINED", 0.0))
    for g in ("EMP", "WRK"):
        for k in ("LTI", "FATALITY", "HCI", "RECORDABLE"):
            figs[f"{k}_{g}_COUNT"] = float(len(refs.get(f"{k}_{g}_COUNT", [])))
    for code in ("LTI_COUNT", "FATALITY_COUNT", "RECORDABLE_COUNT", "NEAR_MISS_COUNT", "SAFETY_INCIDENT_COUNT"):
        figs[code] = float(len(refs.get(code, [])))
    return figs, dict(refs)


def _month(s: str) -> date:
    y, m = s.split("-")[:2]
    return date(int(y), int(m), 1)


async def _authorised(request: Request) -> str:
    """The tenant a good request was signed for. Refuses anything else."""
    tenant, key = request.headers.get(K.H_TENANT), request.headers.get(K.H_KEY)
    if not tenant or not key:
        raise HTTPException(401, "Unsigned request")
    async with new_session() as s:
        inst = (await s.execute(select(MockSafeOps360Instance).where(MockSafeOps360Instance.partition == tenant))).scalar_one_or_none()
    if inst is None or inst.keyId != key:
        raise HTTPException(403, "Unknown tenant or key")
    qs = request.scope.get("query_string", b"").decode()
    path_query = request.url.path + (f"?{qs}" if qs else "")
    why = K.verify(K.secret_for(key, mock=True) or b"", request.method, path_query, request.headers, await request.body())
    if why:
        raise HTTPException(401, why)
    if not inst.available:
        raise HTTPException(503, "SafeOps360 is down for maintenance")
    return tenant


def incident_out(i: MockSafeOps360Incident) -> dict:
    return {"ref": i.ref, "site": i.siteCode, "date": i.occurredOn.isoformat(), "category": i.category, "group": i.personGroup,
            "employment": i.employment, "highConsequence": i.highConsequence, "title": i.title, "status": i.status, "version": i.version,
            "updatedAt": i.updatedAt.isoformat()}


async def feed(tenant: str, d_from: date, d_to: date) -> dict:
    async with new_session() as s:
        incs = (await s.execute(select(MockSafeOps360Incident).where(
            MockSafeOps360Incident.partition == tenant, MockSafeOps360Incident.occurredOn >= d_from,
            MockSafeOps360Incident.occurredOn < date(d_to.year + (d_to.month == 12), d_to.month % 12 + 1, 1)))).scalars().all()
        hrs = (await s.execute(select(MockSafeOps360Hours).where(
            MockSafeOps360Hours.partition == tenant, MockSafeOps360Hours.periodMonth >= d_from,
            MockSafeOps360Hours.periodMonth <= d_to))).scalars().all()
        offs = (await s.execute(select(MockSafeOps360Signoff).where(
            MockSafeOps360Signoff.partition == tenant, MockSafeOps360Signoff.periodMonth >= d_from,
            MockSafeOps360Signoff.periodMonth <= d_to))).scalars().all()
    by_sm_inc: dict[tuple[date, str], list] = defaultdict(list)
    for i in incs:
        by_sm_inc[(i.occurredOn.replace(day=1), i.siteCode)].append(i)
    by_sm_hrs: dict[tuple[date, str], dict[str, float]] = defaultdict(dict)
    for h in hrs:
        by_sm_hrs[(h.periodMonth, h.siteCode)][h.bucket] = h.value
    signed = {(o.periodMonth, o.siteCode): o for o in offs}
    months: dict[date, list] = defaultdict(list)
    for key in sorted(set(by_sm_inc) | set(by_sm_hrs)):
        m, site = key
        figs, refs = figures(by_sm_inc.get(key, []), by_sm_hrs.get(key, {}))
        o = signed.get(key)
        months[m].append({"siteCode": site, "figures": figs, "incidents": refs,
                          "incidentDetail": {i.ref: incident_out(i) for i in by_sm_inc.get(key, [])},
                          "approved": {"at": o.approvedAt.isoformat(), "by": o.approvedBy, "figures": o.figuresJson} if o else None})
    return {"tenant": tenant, "generatedAt": datetime.now(timezone.utc).isoformat(),
            "months": [{"month": f"{m:%Y-%m}", "sites": months[m]} for m in sorted(months)]}


@app.get("/api/v1/esg-feed/monthly")
async def monthly(request: Request) -> dict:
    tenant = await _authorised(request)
    try:
        d_from, d_to = _month(request.query_params["from"]), _month(request.query_params["to"])
    except (KeyError, ValueError) as e:
        raise HTTPException(422, "from and to are YYYY-MM") from e
    if d_to < d_from or (d_to.year - d_from.year) * 12 + d_to.month - d_from.month > 36:
        raise HTTPException(422, "At most 36 months, from before to")
    return await feed(tenant, d_from, d_to)


@app.get("/api/v1/incidents/{ref}")
async def incident(ref: str, request: Request) -> dict:
    tenant = await _authorised(request)
    async with new_session() as s:
        i = (await s.execute(select(MockSafeOps360Incident).where(MockSafeOps360Incident.partition == tenant,
                                                                  MockSafeOps360Incident.ref == ref))).scalar_one_or_none()
    if i is None:
        raise HTTPException(404, "No such incident")
    return incident_out(i)


async def sign_off(s, tenant: str, site_code: str, month: date, by: str, now: datetime) -> MockSafeOps360Signoff:
    """SafeOps360 approves a site-month as it stands now (the demo controls and the seed use it)."""
    incs = (await s.execute(select(MockSafeOps360Incident).where(
        MockSafeOps360Incident.partition == tenant, MockSafeOps360Incident.siteCode == site_code,
        MockSafeOps360Incident.occurredOn >= month,
        MockSafeOps360Incident.occurredOn < date(month.year + (month.month == 12), month.month % 12 + 1, 1)))).scalars().all()
    hrs = {h.bucket: h.value for h in (await s.execute(select(MockSafeOps360Hours).where(
        MockSafeOps360Hours.partition == tenant, MockSafeOps360Hours.siteCode == site_code, MockSafeOps360Hours.periodMonth == month))).scalars()}
    figs, _ = figures(incs, hrs)
    o = (await s.execute(select(MockSafeOps360Signoff).where(MockSafeOps360Signoff.partition == tenant, MockSafeOps360Signoff.siteCode == site_code,
                                                             MockSafeOps360Signoff.periodMonth == month))).scalar_one_or_none()
    if o is None:
        o = MockSafeOps360Signoff(partition=tenant, siteCode=site_code, periodMonth=month, approvedAt=now, approvedBy=by, figuresJson=figs)
        s.add(o)
    else:
        o.approvedAt, o.approvedBy, o.figuresJson = now, by, figs
    return o
