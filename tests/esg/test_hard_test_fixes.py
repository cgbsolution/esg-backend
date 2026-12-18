"""The findings of the hard test, each held by a test, in-process and rolled back.

Seeded as of 2026-06-18 (``ESG_SEED_AS_OF``): April 2026 is in review, May is being entered.
In April, Unit 01's grid electricity was typed in MWh (blocked), Unit 05's has no bill, and Unit 06
has no manhours. The reporting year is FY 2025-26.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import xml.etree.ElementTree as ET
from types import SimpleNamespace
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from app.esg import models as M
from app.esg.dq import missing_evidence
from app.esg.flags import set_flag
from app.models.plant import Plant
from seed.esg_demo import documents as D

PARTITION, FY, PRIOR = "KAVERI", "FY 2025-26", "FY 2024-25"
LEAD, CFO, ADMIN = "sustainability.lead@ktw.demo", "cfo@ktw.demo", "esg.admin@ktw.demo"
CHECKER_S01, CONTRIB_S01, CONTRIB_S08 = "checker.s01@ktw.demo", "contributor.s01@ktw.demo", "contributor.s08@ktw.demo"
APRIL, MAY = "2026-04", date(2026, 5, 1)


@pytest.fixture(autouse=True)
def _files(monkeypatch, tmp_path):
    monkeypatch.setenv("ESG_EVIDENCE_DIR", str(tmp_path))


async def _plant(api, code: str) -> str:
    return (await api.db.execute(select(Plant.id).where(Plant.code == code))).scalar_one()


async def _site(api, month: str, code: str) -> dict:
    r = await api.get("/api/esg/close-readiness", params={"month": month})
    assert r.status_code == 200, r.text
    return next(s for s in r.json()["sites"] if s["siteCode"] == code)


# ── the close ──────────────────────────────────────────────────────────────
async def test_a_returned_blocked_value_still_blocks_the_site(api):
    """Returning a blocked value sends it back to the plant; it is not resolved, so the site is not clean."""
    await set_flag(api.db, PARTITION, "ff_anomaly", True, None)
    await api.db.flush()
    await api.login(LEAD)
    before = await _site(api, APRIL, "KTW-S01")
    assert before["anomalyBlocks"] >= 1 and before["state"] == "BLOCKED"

    await api.login(CHECKER_S01)
    r = await api.get("/api/esg/review", params={"month": APRIL})
    item = next(i for i in r.json()["items"] if i["siteCode"] == "KTW-S01" and i["metricCode"] == "ELEC_GRID_KWH")
    assert item["worst"] == "BLOCK"
    r = await api.post(f"/api/esg/review/{item['id']}/return", json={"comment": "Looks like MWh typed as kWh. Re-enter from the bill."})
    assert r.status_code == 200, r.text

    await api.login(LEAD)
    after = await _site(api, APRIL, "KTW-S01")
    assert after["returned"] == before["returned"] + 1
    assert after["anomalyBlocks"] == before["anomalyBlocks"] and after["blockers"] == before["blockers"]
    assert after["state"] == "BLOCKED"


async def test_a_billed_value_without_its_bill_is_a_blocker_and_stops_the_lock(api, monkeypatch):
    missing = await missing_evidence(api.db, PARTITION, [date(2026, 4, 1)])
    s05 = await _plant(api, "KTW-S05")
    assert any(r.plantId == s05 and r.metricCode == "ELEC_GRID_KWH" for r in missing)
    await api.login(LEAD)
    site = await _site(api, APRIL, "KTW-S05")
    assert site["evidenceMissing"] >= 1 and site["blockers"] >= site["evidenceMissing"] and site["state"] == "BLOCKED"

    # with the data-quality blockers out of the way, the missing bill alone still stops the lock
    await api.db.execute(M.EsgDataQualityIssue.__table__.update().where(
        M.EsgDataQualityIssue.partition == PARTITION, M.EsgDataQualityIssue.periodMonth == date(2026, 4, 1)).values(status=M.DQ_RESOLVED))
    from app.esg.routers import core

    async def no_rescan(*_a, **_k):
        return {}
    monkeypatch.setattr(core, "run_dq", no_rescan)
    await api.login(ADMIN)
    r = await api.post(f"/api/esg/periods/{APRIL}/lock")
    assert r.status_code == 409, r.text
    det = r.json()["detail"]
    assert "cannot be locked" in det["message"] and "bill" in det["message"] and det["recordIds"]
    assert det["evidenceMissing"] == len(det["recordIds"]) >= 1 and det["dataQuality"] == 0
    assert det["blockers"] == det["dataQuality"] + det["flagged"] + det["evidenceMissing"]


async def test_a_site_missing_its_manhours_is_not_complete(api):
    await api.login(LEAD)
    s06 = await _site(api, APRIL, "KTW-S06")
    assert s06["missingFeeds"] and any("hour" in m.lower() for m in s06["missingFeeds"])
    assert s06["approved"] < s06["tasks"] and s06["completenessPct"] < 100 and s06["state"] != "CLEAN"


async def test_overdue_is_past_the_due_date_and_still_with_the_plant(api):
    await api.login(CONTRIB_S01)
    r = await api.get("/api/esg/tasks")
    assert r.status_code == 200
    items = r.json()["items"]
    today = datetime.now(timezone(timedelta(hours=5, minutes=30))).date().isoformat()
    assert items
    for t in items:
        assert t["overdue"] == (t["status"] in ("OPEN", "RETURNED") and t["dueDate"] < today), t
    # every month's data is due on the 20th of the month after
    for t in items:
        m = date.fromisoformat(t["periodMonth"])
        nxt = date(m.year + (m.month == 12), m.month % 12 + 1, 20)
        assert t["dueDate"] == nxt.isoformat()


# ── reading a bill ─────────────────────────────────────────────────────────
async def _upload(api, name: str, content: bytes, **form):
    return await api.post("/api/esg/intake/documents", files={"file": (name, content, "application/pdf")}, data=form)


async def test_the_same_bill_in_another_file_is_blocked(api):
    """A re-downloaded copy (different bytes) of a bill already read: same account and bill number."""
    from pathlib import Path
    fix = Path(__file__).resolve().parents[1] / "fixtures" / "bills" / "bescom-ht-2026-04.pdf"
    await api.login(CONTRIB_S08)
    r = await _upload(api, "bill-copy.pdf", fix.read_bytes() + b"\n% downloaded again\n")
    assert r.status_code == 200, r.text
    d = (await api.get(f"/api/esg/intake/documents/{r.json()['id']}")).json()
    dup = next(c for c in d["checks"] if c["code"] == "DUPLICATE_BILL")
    assert dup["level"] == "block" and "cannot be counted twice" in dup["message"]


async def test_a_bill_far_from_the_sites_history_warns_at_upload(api):
    """A May bill at 57% of the site's April: the contributor is warned while it can still be fixed."""
    from seed import tenants
    t = tenants.load("ktw")
    open_may = {pid for (pid,) in (await api.db.execute(select(M.EsgDataTask.plantId).where(
        M.EsgDataTask.partition == PARTITION, M.EsgDataTask.metricCode == "ELEC_GRID_KWH",
        M.EsgDataTask.periodMonth == MAY, M.EsgDataTask.status == M.TASK_OPEN))).all()}
    site = None
    for s in t.sites:
        # Unit 01: its April is the MWh-as-kWh entry; Units 06 and 08 carry the test bills' accounts (seed.gap.intake)
        if s["type"] != "MANUFACTURING" or s["code"] in ("S01", "S06", "S08"):
            continue
        pid = (await api.db.execute(select(Plant.id).where(Plant.code == t.code(s["code"])))).scalar_one_or_none()
        if pid in open_may:
            site = (s, pid)
            break
    assert site, "a site whose May grid electricity is still to be entered"
    s, pid = site
    april = (await api.db.execute(select(M.EsgActivityRecord.normalisedValue).where(
        M.EsgActivityRecord.plantId == pid, M.EsgActivityRecord.metricCode == "ELEC_GRID_KWH",
        M.EsgActivityRecord.periodMonth == date(2026, 4, 1), M.EsgActivityRecord.isCurrent.is_(True)))).scalar_one()
    acc, meter = D.site_accounts(t.code(s["code"]), s["type"], s["state"])
    doc = D.electricity(s["state"], t.companyName, s["name"], acc["ELEC"], meter, MAY, round(april * 0.57), 9100)
    await api.login(f"contributor.{s['code'].lower()}@ktw.demo")
    r = await _upload(api, doc.name, doc.content, plantId=pid)
    assert r.status_code == 200, r.text
    d = (await api.get(f"/api/esg/intake/documents/{r.json()['id']}")).json()
    assert d["status"] == "DRAFTED", d
    codes = {c["code"]: c for c in d["checks"]}
    assert codes["METER_KNOWN"]["level"] == "ok"
    assert codes["HISTORY"]["level"] == "warn" and "43% below last month" in codes["HISTORY"]["message"], d["checks"]
    assert "DUPLICATE_BILL" not in codes


# ── the board ──────────────────────────────────────────────────────────────
async def _paper(api) -> dict:
    await set_flag(api.db, PARTITION, "ff_board_v2", True, None)
    await api.db.flush()
    await api.login(CFO)
    r = await api.get("/api/esg/board/paper", params={"fy": FY})
    assert r.status_code == 200, r.text
    return r.json()


async def test_year_on_year_is_worked_out_from_full_values(api):
    """The board and the overview give the same change for LTIFR: from the unrounded values, not the 2-decimal ones."""
    p = await _paper(api)
    t = next(x for x in p["tiles"] if x["kind"] == "LTIFR")
    full = {}
    for k in ("current", "prior"):
        full[k] = (await api.db.execute(select(M.EsgCalcResult.value).where(M.EsgCalcResult.id == t[k]["resultId"]))).scalar_one()
    assert t["current"]["value"] == round(full["current"], 2)
    assert t["yoyPct"] == pytest.approx((full["current"] - full["prior"]) * 100 / full["prior"], abs=0.051)


async def test_the_renewable_objective_is_scored_on_the_share_the_tile_shows(api):
    p = await _paper(api)
    t = next(x for x in p["tiles"] if x["kind"] == "RE_ELECTRICITY")
    assert "scoresShown" not in t
    if t["target"] is None:
        pytest.skip("no renewable electricity objective in this seed")
    assert t["target"]["metricCode"] == "ELEC_RENEWABLE_PCT"
    o = t["target"]
    shown = t["current"]["value"]
    span = o["targetValue"] - o["baselineValue"]
    assert o["progressPct"] == pytest.approx((shown - o["baselineValue"]) * 100 / span, abs=1.0)


# ── BRSR ───────────────────────────────────────────────────────────────────
async def test_ppp_intensities_say_which_rate_they_used(api):
    await api.login(LEAD)
    r = await api.get("/api/esg/brsr/core", params={"fy": FY})
    assert r.status_code == 200, r.text
    d = r.json()
    if d["engineVersion"] is None or d["engineVersion"] < 5:
        pytest.skip("the year's run predates the BRSR Core breakdowns")
    assert d["ppp"]["value"] == pytest.approx(20.02) and "IMF" in d["ppp"]["citation"]
    figs = [f for a in d["attributes"] for f in a["figures"] if f["resultCode"].endswith("_PPP") and f["computable"]]
    assert figs and all("20.02" in f["basis"] for f in figs)


# ── restatement, lock and close agree ─────────────────────────────────────
async def test_a_restated_value_keeps_its_bill(api):
    """The restated value is backed by the same bill: no "bill missing" blocker on a locked month after a restatement."""
    s16, jan = await _plant(api, "KTW-S16"), date(2026, 1, 1)
    cur = (M.EsgActivityRecord.partition == PARTITION, M.EsgActivityRecord.plantId == s16, M.EsgActivityRecord.metricCode == "ELEC_GRID_KWH",
           M.EsgActivityRecord.periodMonth == jan, M.EsgActivityRecord.isCurrent.is_(True))
    old = (await api.db.execute(select(M.EsgActivityRecord).where(*cur))).scalar_one()
    bills = set((await api.db.execute(select(M.EsgEvidenceLink.evidenceId).where(M.EsgEvidenceLink.recordId == old.id))).scalars())
    assert bills
    admin = (await (await api.login(ADMIN)).get("/api/esg/me")).json()["user"]["id"]
    await api.login(LEAD)
    r = await api.post("/api/esg/restatements", json={"recordId": old.id, "newValue": old.value + 1, "newUnit": old.unit,
                                                      "reason": "Meter reading corrected after the site audit.", "approverId": admin})
    assert r.status_code == 200, r.text
    await api.login(ADMIN)
    r = await api.post(f"/api/esg/restatements/{r.json()['id']}/approve", json={})
    assert r.status_code == 200, r.text
    new_id = (await api.db.execute(select(M.EsgActivityRecord.id).where(*cur))).scalar_one()
    assert new_id != old.id
    assert set((await api.db.execute(select(M.EsgEvidenceLink.evidenceId).where(M.EsgEvidenceLink.recordId == new_id))).scalars()) == bills
    assert not [x for x in await missing_evidence(api.db, PARTITION, [jan]) if x.plantId == s16]


async def test_the_lock_refusal_counts_what_close_readiness_shows(api):
    """Close readiness and the refusal to lock give the same numbers, part by part."""
    await set_flag(api.db, PARTITION, "ff_anomaly", True, None)
    await api.db.flush()
    await api.login(LEAD)
    assert (await api.post("/api/esg/dq/run", json={"months": [APRIL]})).status_code == 200
    cr = (await api.get("/api/esg/close-readiness", params={"month": APRIL})).json()
    assert not cr["canLock"]
    await api.login(ADMIN)
    r = await api.post(f"/api/esg/periods/{APRIL}/lock")
    assert r.status_code == 409, r.text
    det = r.json()["detail"]
    assert (det["dataQuality"], det["flagged"], det["evidenceMissing"]) == (cr["dataQualityBlockers"], cr["anomalyBlocks"], cr["evidenceMissing"])
    assert det["blockers"] == cr["openBlockers"] == det["dataQuality"] + det["flagged"] + det["evidenceMissing"]
    assert f"{det['blockers']} blockers are open" in det["message"]


# ── XBRL: the company loads the taxonomy's element map ─────────────────────
async def test_the_company_loads_the_element_map_and_the_export_uses_it(api, monkeypatch):
    for k in ("ESG_BRSR_TAXONOMY_ELEMENT_MAP", "ESG_BRSR_TAXONOMY_ENTRY", "ESG_BRSR_TAXONOMY_NS", "ESG_BRSR_TAXONOMY_PREFIX", "ESG_BRSR_TAXONOMY_VERSION"):
        monkeypatch.delenv(k, raising=False)
    await api.login(ADMIN)
    t = await api.get("/api/esg/brsr/xbrl/element-template.csv", params={"fy": FY})
    assert t.status_code == 200, t.text
    rows = list(csv.reader(io.StringIO(t.text)))
    assert rows[0] == ["resultCode", "element", "figure", "unit", "disclosures"] and len(rows) > 20
    codes = [x[0] for x in rows[1:]]

    def no_server_names(d):
        return not any("ESG_" in (c.get("detail") or "") for c in d["checks"])

    before = (await api.get("/api/esg/brsr/filing-readiness", params={"fy": FY})).json()
    assert no_server_names(before) and next(c for c in before["checks"] if c["key"] == "map")["ok"] is False

    ns, base = "http://example.org/xbrl/brsr/2026", {"namespace": "http://example.org/xbrl/brsr/2026", "prefix": "in-brsr"}
    r = await api.put("/api/esg/settings/xbrl-map", json={**base, "elements": {"NOT_A_FIGURE": "Foo"}})
    assert r.status_code == 422 and r.json()["detail"]["unknownCodes"] == ["NOT_A_FIGURE"]
    r = await api.put("/api/esg/settings/xbrl-map", json={**base, "elements": {codes[0]: "1 bad name"}})
    assert r.status_code == 422 and r.json()["detail"]["badNames"] == ["1 bad name"]

    elements = {c: f"Figure{i}" for i, c in enumerate(codes)}
    r = await api.put("/api/esg/settings/xbrl-map", json={**base, "taxonomyVersion": "BRSR 2026", "elements": elements})
    assert r.status_code == 200, r.text
    assert (await api.patch("/api/esg/settings", json={"xbrlEntryPoint": "http://example.org/xbrl/brsr/2026/entry.xsd"})).status_code == 200
    after = (await api.get("/api/esg/brsr/filing-readiness", params={"fy": FY})).json()
    assert no_server_names(after) and after["official"] and after["mapSource"] == "company"
    assert next(c for c in after["checks"] if c["key"] == "map")["ok"] is True

    x = await api.get("/api/esg/brsr/export.xbrl", params={"fy": FY})
    assert x.status_code == 200, x.text
    facts = [el for el in ET.fromstring(x.content) if el.get("contextRef")]
    assert facts and all(el.tag.startswith(f"{{{ns}}}Figure") for el in facts)
    assert b"esg-brsr-demo" not in x.content and x.headers["X-Xbrl-Taxonomy-Version"] == "BRSR 2026"

    assert (await api.delete("/api/esg/settings/xbrl-map")).status_code == 200
    cleared = (await api.get("/api/esg/brsr/filing-readiness", params={"fy": FY})).json()
    assert cleared["mapSource"] is None and next(c for c in cleared["checks"] if c["key"] == "map")["ok"] is False
    acts = set((await api.db.execute(select(M.EsgAuditLog.action).where(
        M.EsgAuditLog.partition == PARTITION, M.EsgAuditLog.action.in_(["XBRL_MAP_LOAD", "XBRL_MAP_CLEAR"])))).scalars())
    assert acts == {"XBRL_MAP_LOAD", "XBRL_MAP_CLEAR"}


# ── the seed's own actions sit on its as-of day ────────────────────────────
async def test_the_seeds_own_actions_are_dated_on_its_as_of_day_and_the_audit_chain_holds(api, monkeypatch):
    from app.esg.access import audit
    from app.models.user import User
    from seed import clock
    from seed.gap import timeline

    monkeypatch.setenv("ESG_SEED_AS_OF", "2026-06-18")
    lead = (await api.db.execute(select(User).where(User.email == LEAD))).scalar_one()
    await audit(api.db, PARTITION, lead, "PYTEST_SEED_ACTION", "EsgTenantSetting", None,
                {"n": 1, "at": datetime.now(clock.UTC).isoformat(), "due": "2031-01-01T00:00:00+00:00"})
    await api.db.flush()
    await timeline.seed(api.db, SimpleNamespace(partition=PARTITION))

    a = M.EsgAuditLog.__table__.c
    cutoff = clock.at(clock.as_of(), 23, 59)
    at, detail = (await api.db.execute(select(a.createdAt, a.detailJson).where(a.action == "PYTEST_SEED_ACTION"))).one()
    assert at.astimezone(clock.IST).date() == date(2026, 6, 18)
    # a time kept inside JSON moves with it; one that lies ahead stays
    assert datetime.fromisoformat(detail["at"]).astimezone(clock.IST).date() == date(2026, 6, 18)
    assert detail["due"] == "2031-01-01T00:00:00+00:00"
    assert not (await api.db.execute(select(func.count()).select_from(M.EsgAuditLog.__table__).where(
        a.partition == PARTITION, a.createdAt > cutoff))).scalar()
    for model in (M.EsgCalculationRun, M.EsgRestatement):
        c = model.__table__.c
        assert not (await api.db.execute(select(func.count()).select_from(model.__table__).where(c.partition == PARTITION, c.createdAt > cutoff))).scalar()

    prev = None
    for r in (await api.db.execute(select(M.EsgAuditLog.__table__).where(a.partition == PARTITION).order_by(a.createdAt, a.id))).mappings():
        body = {"p": prev, "a": r["action"], "e": r["entity"], "i": r["entityId"], "u": r["actorId"] or r["actorLabel"],
                "d": r["detailJson"], "t": r["createdAt"].isoformat()}
        body |= {k: v for k, v in (("r", r["actorRole"]), ("b", r["beforeJson"]), ("n", r["afterJson"]), ("w", r["reason"])) if v is not None}
        assert r["prevHash"] == prev and r["hash"] == hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()
        prev = r["hash"]

