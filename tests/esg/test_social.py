"""Social and governance coverage (WS6): forms built from the BRSR catalogue, the
BRSR tables they feed, the social engine and the policy register.

The seed loads FY 2023-24 to 2025-26 as closed years and fills FY 2026-27 forms
in every state (approved, submitted, returned, draft). Every test is rolled back.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

from sqlalchemy import select

from app.esg import models as M
from app.esg.social import catalog as SC
from app.esg.social import forms as F
from app.esg.tenancy import tenant
from app.models.user import User

LEAD, HR, CO = "sustainability.lead@ktw.demo", "hr.owner@ktw.demo", "checker.co@ktw.demo"
CONTRIB = "contributor.s01@ktw.demo"
PAGE_LEAD, PAGE_ADMIN = "sustainability.lead@page.demo", "esg.admin@page.demo"
CLOSED, OPEN = "FY 2025-26", "FY 2026-27"
S = "/api/esg/social"


async def ok(r, code: int = 200):
    assert r.status_code == code, r.text
    return r.json()


async def user_id(api, email: str) -> str:
    async with api.maker() as s:
        return (await s.execute(select(User.id).where(User.email == email))).scalar_one()


async def audit_rows(api, entity_id: str, action: str) -> list[M.EsgAuditLog]:
    async with api.maker() as s:
        with tenant(s, "KAVERI"):
            return (await s.execute(select(M.EsgAuditLog).where(M.EsgAuditLog.entityId == entity_id, M.EsgAuditLog.action == action)
                                    .order_by(M.EsgAuditLog.createdAt))).scalars().all()


def close(a, b) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return abs(a - b) <= 1e-6 * max(1.0, abs(a), abs(b))


# ── the catalogue ───────────────────────────────────────────────────────────
def test_every_form_cell_maps_to_brsr_and_every_table_to_a_disclosure():
    from app.esg.frameworks import _D

    brsr = {code for (fw, code, *_r) in _D if fw == "BRSR"}
    for t in SC.TABLES:
        assert t.brsr in brsr, t.key
        assert re.fullmatch(r"(A\.IV\.\d+b?|C\.P\d\.[EL]\d+[ab]?)", t.brsr), t.brsr
        for c in F.entered(t):
            assert c.code in SC.INPUTS or c.code in SC.EXISTING, c.code
    # P3 and P5 are covered table by table, including the safety table SafeOps360 fills
    assert {t.brsr for t in SC.TABLES if t.principle == "P3"} >= {"C.P3.E1a", "C.P3.E1b", "C.P3.E2", "C.P3.E5", "C.P3.E6", "C.P3.E11", "C.P3.E13"}
    assert {t.brsr for t in SC.TABLES if t.principle == "P5"} >= {"C.P5.E2", "C.P5.E3a", "C.P5.E3b", "C.P5.E6", "C.P5.E7"}
    assert [t.key for t in SC.TABLES if t.feed] == ["P3E11"]


# ── forms ───────────────────────────────────────────────────────────────────
async def test_forms_of_a_closed_year_are_approved_and_locked(api):
    await api.login(HR)
    d = await ok(await api.get(f"{S}/forms", params={"fy": CLOSED}))
    assert d["periodStatus"] == M.PERIOD_LOCKED and d["month"] == "2026-03-01"
    st = {f["key"]: f["status"] for f in d["forms"]}
    assert st.pop("P3E11") == "FEED"
    assert set(st.values()) == {F.APPROVED}, {k: v for k, v in st.items() if v != F.APPROVED}
    f = await ok(await api.get(f"{S}/forms/A18A", params={"fy": CLOSED}))
    assert f["locked"] and not f["canEdit"] and not f["canReview"]
    assert all(e["state"] == F.APPROVED and e["origin"] == "legacy_import" or e["state"] == F.APPROVED for e in f["entries"].values())
    # every cell of the layout has a value worked out from the entries
    codes = [c["code"] for r in f["rows"] for c in r["cells"].values()]
    assert codes and all(f["cells"][c]["value"] is not None for c in codes)
    assert (await api.post(f"{S}/forms/A18A/draft", json={"fy": CLOSED, "values": {"HC_EMP_PERM_M": 1}})).status_code == 423


async def test_forms_speak_the_contributors_language(api):
    await api.login(HR)
    en = await ok(await api.get(f"{S}/forms", params={"fy": OPEN, "lang": "en"}))
    ta = await ok(await api.get(f"{S}/forms", params={"fy": OPEN, "lang": "ta"}))
    pairs = [(a["title"], b["title"]) for a, b in zip(en["forms"], ta["forms"])]
    assert all(re.search(r"[஀-௿]", b) for _, b in pairs), [b for _, b in pairs if not re.search(r"[஀-௿]", b)]
    hi = await ok(await api.get(f"{S}/forms/P3E6", params={"fy": OPEN, "lang": "hi"}))
    assert re.search(r"[ऀ-ॿ]", hi["title"]) and re.search(r"[ऀ-ॿ]", hi["rows"][0]["label"])


async def test_open_year_has_forms_in_every_state(api):
    await api.login(HR)
    d = await ok(await api.get(f"{S}/forms", params={"fy": OPEN}))
    st = {f["key"]: f["status"] for f in d["forms"]}
    assert st["P3E10"] == F.APPROVED and st["P3E6"] == F.SUBMITTED and st["P5E6"] == F.RETURNED and st["A19"] == F.DRAFT
    assert st["P3E9"] == F.EMPTY and d["periodStatus"] == M.PERIOD_OPEN


async def test_draft_submit_review_with_maker_checker_and_audit(api):
    # last year's approved figures, entered again for this year: nothing for the anomaly rules to flag
    await api.login(HR)
    last = await ok(await api.get(f"{S}/forms/P3E9", params={"fy": CLOSED}))
    vals = {c: e["value"] for c, e in last["entries"].items()}
    first = next(iter(vals))
    d = await ok(await api.post(f"{S}/forms/P3E9/draft", json={"fy": OPEN, "values": {first: vals[first]}}))
    assert d["status"] == F.DRAFT and d["counts"][F.DRAFT] == 1
    [a] = await audit_rows(api, f"P3E9:{OPEN}", "SOCIAL_FORM_DRAFT")
    assert a.beforeJson == {first: None} and a.afterJson == {first: vals[first]}
    # a draft is not an input: the form previews it, the year's figures do not include it
    f = await ok(await api.get(f"{S}/forms/P3E9", params={"fy": OPEN}))
    assert f["entries"][first]["draft"] == vals[first] and f["entries"][first]["recordId"] is None and f["canEdit"]

    d = await ok(await api.post(f"{S}/forms/P3E9/submit", json={"fy": OPEN, "values": vals, "comment": "From the HRMS review cycle"}))
    assert d["submitted"] == len(vals) and d["status"] == F.SUBMITTED
    f = await ok(await api.get(f"{S}/forms/P3E9", params={"fy": OPEN}))
    rec_ids = [e["recordId"] for e in f["entries"].values()]
    assert all(e["state"] == F.SUBMITTED and e["origin"] == "manual" for e in f["entries"].values())
    async with api.maker() as s:
        with tenant(s, "KAVERI"):
            r = await s.get(M.EsgActivityRecord, rec_ids[0])
            assert r.sourceType == "MANUAL" and r.sourceRef == "form:C.P3.E9" and r.periodMonth.isoformat() == "2027-03-01"
    # a value waiting for review is not changed under the reviewer
    assert (await api.post(f"{S}/forms/P3E9/draft", json={"fy": OPEN, "values": {first: vals[first] + 1}})).status_code == 409
    assert (await api.post(f"{S}/forms/P3E9/submit", json={"fy": OPEN, "values": {}})).status_code == 409
    # the maker does not review their own figures, even with the permission to review
    r = await api.post(f"{S}/forms/P3E9/review", json={"fy": OPEN, "action": "approve"})
    assert r.status_code == 403 and "maker" in r.text

    await api.login(CO)
    assert (await api.post(f"{S}/forms/P3E9/review", json={"fy": OPEN, "action": "return"})).status_code == 422
    d = await ok(await api.post(f"{S}/forms/P3E9/review", json={"fy": OPEN, "action": "approve", "comment": "Matches the HRMS export"}))
    assert d["approved"] == len(vals) and d["status"] == F.APPROVED
    checker = await user_id(api, CO)
    async with api.maker() as s:
        with tenant(s, "KAVERI"):
            for rid in rec_ids:
                r = await s.get(M.EsgActivityRecord, rid)
                assert r.status == M.REC_APPROVED and r.checkerId == checker and r.makerId == await user_id(api, HR)
    [a] = await audit_rows(api, rec_ids[0], "RECORD_APPROVE")
    assert a.beforeJson == {"status": M.REC_SUBMITTED} and a.afterJson == {"status": M.REC_APPROVED} and a.actorId == checker


async def test_returned_form_goes_back_with_the_reviewers_comment(api):
    await api.login(CO)
    d = await ok(await api.post(f"{S}/forms/P3E6/review", json={"fy": OPEN, "action": "return", "comment": "Add the contract workers' cases"}))
    assert d["returned"] > 0 and d["status"] == F.RETURNED
    await api.login(HR)
    f = await ok(await api.get(f"{S}/forms/P3E6", params={"fy": OPEN}))
    e = next(iter(f["entries"].values()))
    assert e["state"] == F.RETURNED and e["reviewComment"] == "Add the contract workers' cases" and e["draft"] == e["value"]
    [a] = await audit_rows(api, e["recordId"], "RECORD_RETURN")
    assert a.reason == "Add the contract workers' cases"
    # one figure corrected (a yes / no), the rest sent back as they were: every one is filed again as a new version
    code = next(iter(f["entries"]))
    d = await ok(await api.post(f"{S}/forms/P3E6/submit", json={"fy": OPEN, "values": {code: 1 - e["value"]}, "comment": "Corrected"}))
    assert d["status"] == F.SUBMITTED and d["submitted"] == len(f["entries"])
    f2 = await ok(await api.get(f"{S}/forms/P3E6", params={"fy": OPEN}))
    async with api.maker() as s:
        with tenant(s, "KAVERI"):
            r = await s.get(M.EsgActivityRecord, f2["entries"][code]["recordId"])
            assert r.supersedesId == e["recordId"] and r.value == 1 - e["value"] and r.status == M.REC_SUBMITTED
            old = await s.get(M.EsgActivityRecord, e["recordId"])
            assert old.status == M.REC_SUPERSEDED and not old.isCurrent


async def test_values_are_checked_before_they_are_kept(api):
    await api.login(HR)

    async def draft(key, values):
        return await api.post(f"{S}/forms/{key}/draft", json={"fy": OPEN, "values": values})

    r = await draft("P3E9", {"S_P3E9_EMP_M_REVIEWED": -3})
    assert r.status_code == 422 and "problems" in r.json()["detail"]
    assert (await draft("P3E9", {"S_P3E9_EMP_M_REVIEWED": 2.5})).status_code == 422  # people are counted whole
    assert (await draft("P3E9", {"NOT_A_CELL": 1})).status_code == 422
    assert (await draft("P3E10", {"S_P3E10_HSMS_YN": 2})).status_code == 422  # yes / no is 1 / 0
    assert (await draft("P3E11", {})).status_code == 409  # filled from SafeOps360, not on a form
    assert (await api.get(f"{S}/forms/NOPE", params={"fy": OPEN})).status_code == 404


async def test_a_plant_contributor_cannot_review_and_a_checker_cannot_enter(api):
    await api.login(CO)
    assert (await api.post(f"{S}/forms/P3E9/draft", json={"fy": OPEN, "values": {"S_P3E9_EMP_M_REVIEWED": 3}})).status_code == 403
    await api.login(CONTRIB)
    assert (await api.post(f"{S}/forms/P3E6/review", json={"fy": OPEN, "action": "approve"})).status_code == 403


async def test_another_company_sees_only_its_own_forms(api):
    await api.login(HR)
    mine = await ok(await api.get(f"{S}/forms/P3E6", params={"fy": OPEN}))
    await api.login(PAGE_LEAD)
    theirs = await ok(await api.get(f"{S}/forms/P3E6", params={"fy": OPEN}))
    a = {e["recordId"] for e in mine["entries"].values()} - {None}
    b = {e["recordId"] for e in theirs["entries"].values()} - {None}
    assert a and b and not a & b


async def test_social_is_behind_its_flag(api):
    from app.esg.flags import set_flag

    async with api.maker() as s:
        with tenant(s, "KAVERI"):
            await set_flag(s, "KAVERI", "ff_social", False, None)
            await s.commit()
    await api.login(LEAD)
    assert (await api.get(f"{S}/forms")).status_code == 404
    assert (await api.get(f"{S}/policies")).status_code == 404
    d = await ok(await api.get("/api/esg/brsr", params={"fy": CLOSED}))
    assert "policyMatrix" not in d and not any("table" in r for r in d["rows"])


# ── BRSR Section C, Principles 3 and 5 ──────────────────────────────────────
async def test_brsr_p3_and_p5_tables_are_the_ledgers_figures(api):
    await api.login(LEAD)
    d = await ok(await api.get("/api/esg/brsr", params={"fy": CLOSED}))
    async with api.maker() as s:
        with tenant(s, "KAVERI"):
            values, ids = await F.year_values(s, "KAVERI", CLOSED, approved_only=True)
    expected = SC.evaluate(values, ids)
    seen = 0
    for key in ("C.P3", "C.P5"):
        rows = [r for r in d["sections"][key] if "table" in r]
        assert rows, key
        for r in rows:
            figs = {f["resultCode"]: f for f in r["figures"]}
            for row in r["table"]["rows"]:
                for cell in row["cells"].values():
                    f = figs.get(cell["code"])
                    assert f is not None, (r["code"], cell["code"])  # every cell is a figure of the disclosure
                    got = (f["byFy"].get(CLOSED) or {}).get("value")
                    want = expected[cell["code"]][0] if cell["code"] in expected else values.get(cell["code"])
                    assert close(got, want), (r["code"], cell["code"], got, want)
                    seen += got is not None
    assert seen > 100
    assert {r["table"]["key"] for k in ("C.P3", "C.P5") for r in d["sections"][k] if "table" in r} >= {"P3E11", "P5E3B", "P5E6"}


async def test_brsr_table_follows_newly_approved_data_after_a_calculation(api):
    await api.login(LEAD)
    before = await ok(await api.get("/api/esg/brsr", params={"fy": OPEN}))

    def p3e6(d):
        row = next(r for r in d["sections"]["C.P3"] if r["code"] == "C.P3.E6")
        return {f["resultCode"]: (f["byFy"].get(OPEN) or {}).get("value") for f in row["figures"]}

    await api.login(HR)
    form = await ok(await api.get(f"{S}/forms/P3E6", params={"fy": OPEN}))
    submitted = {c: e["value"] for c, e in form["entries"].items()}
    assert all(v is not None for v in submitted.values())
    assert all(p3e6(before).get(c) is None for c in submitted)  # submitted, not approved: not in the report

    await api.login(CO)
    r = await api.post(f"{S}/forms/P3E6/review", json={"fy": OPEN, "action": "approve", "comment": "Checked"})
    if r.status_code == 422:  # a blocking flag on a figure: approved with a reason
        r = await api.post(f"{S}/forms/P3E6/review", json={"fy": OPEN, "action": "approve", "comment": "Checked",
                                                           "reasonCode": "VERIFIED_WITH_SITE", "justification": "Grievance channels confirmed with HR this year."})
    await ok(r)
    await api.login(LEAD)
    await ok(await api.post("/api/esg/calc/run", json={"fys": [OPEN], "title": "After the P3 grievance form"}))
    after = p3e6(await ok(await api.get("/api/esg/brsr", params={"fy": OPEN})))
    for c, v in submitted.items():
        assert close(after[c], v), (c, after[c], v)


async def test_brsr_pdf_has_the_social_tables(api):
    from app.esg.flags import set_flag

    import io

    from pypdf import PdfReader

    async def text() -> str:
        r = await api.get("/api/esg/brsr/export.pdf", params={"fy": CLOSED})
        assert r.status_code == 200 and r.content[:4] == b"%PDF"
        return " ".join(" ".join((p.extract_text() or "").split()) for p in PdfReader(io.BytesIO(r.content)).pages)

    await api.login(LEAD)
    on = await text()
    # the Section B matrix and the P3 / P5 tables, laid out as the BRSR lays them out
    assert "approved by the Board" in on and "Committee of the Board" in on
    assert "Lost Time Injury Frequency Rate" in on or "LTIFR" in on
    async with api.maker() as s:
        with tenant(s, "KAVERI"):
            await set_flag(s, "KAVERI", "ff_social", False, None)
            await s.commit()
    assert "approved by the Board" not in await text()


# ── the engine ──────────────────────────────────────────────────────────────
async def test_the_social_engine_adds_figures_and_changes_none_of_the_base(api):
    from app.esg import calc

    async with api.maker() as s:
        with tenant(s, "KAVERI"):
            inp = await calc.gather(s, "KAVERI", [CLOSED])
    assert inp.engine == 8  # Scope 3 by line item + social tables + BRSR Core breakdowns
    full = calc.compute_inputs(inp)
    inp.engine = 6  # the same without the social tables
    base = calc.compute_inputs(inp)
    key = lambda r: (r.code, r.plant, r.month, r.fy)  # noqa: E731
    b, f = {key(r): r.value for r in base}, {key(r): r.value for r in full}
    assert all(close(f[k], v) for k, v in b.items())
    added = {k[0] for k in set(f) - set(b)}
    assert {"S_P3E11_LTIFR_EMP", "S_P3E11_LTIFR_WRK", "S_A18A_TE_A", "S_P5E3B_PCT"} <= added or {"S_P3E11_LTIFR_EMP", "S_A18A_TE_A"} <= added


# ── policy register and the Section B matrix ────────────────────────────────
POLICY = {"name": "Occupational health and safety policy (test)", "principles": ["P3", "P8"], "boardApprovedOn": "2026-06-10",
          "lastReviewedOn": "2026-06-10", "nextReviewOn": "2027-06-10", "reviewedBy": "BOARD_COMMITTEE", "reviewFrequency": "ANNUALLY",
          "webLink": "https://example.invalid/policies/ohs", "translatedToProcedures": True, "extendsToValueChain": True,
          "standards": "ISO 45001 (test)", "independentAssessment": True, "assessor": "Test assurance agency"}


async def test_policy_register_create_edit_retire_with_audit(api):
    await api.login(LEAD)
    d = await ok(await api.get(f"{S}/policies"))
    assert len(d["policies"]) >= 9 and d["canEdit"]
    pid = (await ok(await api.post(f"{S}/policies", json={**POLICY, "reason": "Adopted by the board"})))["id"]
    [a] = await audit_rows(api, pid, "POLICY_CREATE")
    assert a.afterJson["standards"] == "ISO 45001 (test)" and a.reason == "Adopted by the board"

    d = await ok(await api.put(f"{S}/policies/{pid}", json={**POLICY, "reviewFrequency": "HALF_YEARLY", "reason": "Board asked for six-monthly"}))
    assert d == {"id": pid, "version": 2, "changed": True}
    [a] = await audit_rows(api, pid, "POLICY_UPDATE")
    assert a.beforeJson == {"reviewFrequency": "ANNUALLY", "version": 1} and a.afterJson == {"reviewFrequency": "HALF_YEARLY", "version": 2}
    assert (await ok(await api.put(f"{S}/policies/{pid}", json={**POLICY, "reviewFrequency": "HALF_YEARLY"})))["changed"] is False

    # the matrix of the year the board approved it shows it; the year before does not
    m = await ok(await api.get(f"{S}/policy-matrix", params={"fy": OPEN}))
    rows = {r["key"]: r for r in m["rows"]}
    assert pid in rows["4"]["cells"]["P3"]["policies"] and "ISO 45001 (test)" in rows["4"]["cells"]["P3"]["value"]
    assert rows["10b"]["cells"]["P8"]["value"].count("Half yearly") == 1 and "Test assurance agency" in rows["11"]["cells"]["P3"]["detail"]
    m0 = await ok(await api.get(f"{S}/policy-matrix", params={"fy": CLOSED}))
    assert pid not in m0["policies"]

    await ok(await api.post(f"{S}/policies/{pid}/retire", json={"reason": "Replaced by the group policy"}))
    assert (await api.put(f"{S}/policies/{pid}", json=POLICY)).status_code == 409
    assert pid not in (await ok(await api.get(f"{S}/policy-matrix", params={"fy": OPEN})))["policies"]
    assert pid not in {p["id"] for p in (await ok(await api.get(f"{S}/policies")))["policies"]}
    assert pid in {p["id"] for p in (await ok(await api.get(f"{S}/policies", params={"include_retired": True})))["policies"]}


async def test_policy_values_are_checked(api):
    await api.login(LEAD)

    async def post(**kw):
        return await api.post(f"{S}/policies", json={**POLICY, **kw})

    assert (await post(principles=["P10"])).status_code == 422
    assert (await post(principles=[])).status_code == 422
    assert (await post(assessor=None)).status_code == 422
    assert (await post(nextReviewOn="2026-01-01")).status_code == 422
    assert (await post(webLink="ftp://example.invalid/x")).status_code == 422
    assert (await post(reviewedBy="CEO")).status_code == 422
    assert (await post(ownerId=await user_id(api, PAGE_ADMIN))).status_code == 422  # a person of another company


async def test_form_preview_works_out_references_to_other_tables(api):
    """P3E9's "Total (A)" is Section A's headcount, itself a total: the form shows it and the share uses it."""
    await api.login(LEAD)
    f = await ok(await api.get(f"{S}/forms/P3E9", params={"fy": CLOSED}))
    total, reviewed = f["cells"]["S_A18A_TE_M"]["value"], f["cells"]["S_P3E9_EMP_M_REVIEWED"]["value"]
    assert total and total > 0 and reviewed is not None
    assert abs(f["cells"]["S_P3E9_EMP_M_REVIEWED_P"]["value"] - 100 * reviewed / total) < 1e-6


async def test_policy_document_and_owner_choices(api, monkeypatch, tmp_path):
    monkeypatch.setenv("ESG_EVIDENCE_DIR", str(tmp_path))
    await api.login(LEAD)
    d = await ok(await api.get(f"{S}/policies"))
    people = {p["id"] for p in d["people"]}
    assert await user_id(api, HR) in people and await user_id(api, PAGE_ADMIN) not in people  # only this company's people
    pdf = b"%PDF-1.4\n% a policy\n1 0 obj <<>> endobj\ntrailer <<>>\n%%EOF\n"
    up = await ok(await api.post(f"{S}/policies/document", files={"file": ("posh-policy.pdf", pdf, "application/pdf")}))
    assert up["reused"] is False and up["name"] == "posh-policy.pdf"
    assert (await ok(await api.post(f"{S}/policies/document", files={"file": ("copy.pdf", pdf, "application/pdf")})))["id"] == up["id"]
    assert (await api.post(f"{S}/policies/document", files={"file": ("p.txt", b"text", "text/plain")})).status_code == 415
    pid = (await ok(await api.post(f"{S}/policies", json={**POLICY, "evidenceId": up["id"]})))["id"]
    p = next(p for p in (await ok(await api.get(f"{S}/policies")))["policies"] if p["id"] == pid)
    assert p["document"] == {"id": up["id"], "name": "posh-policy.pdf"}
    assert (await api.get(f"/api/esg/evidence/{up['id']}/download")).status_code == 200
    await api.login(CO)
    assert (await ok(await api.get(f"{S}/policies")))["people"] == []
    assert (await api.post(f"{S}/policies/document", files={"file": ("x.pdf", pdf, "application/pdf")})).status_code == 403
    await api.login(PAGE_ADMIN)
    assert (await api.post(f"{S}/policies", json={**POLICY, "evidenceId": up["id"]})).status_code == 422  # another company's file


async def test_policy_register_is_kept_per_company_and_by_role(api):
    await api.login(LEAD)
    pid = (await ok(await api.post(f"{S}/policies", json=POLICY)))["id"]
    await api.login(CONTRIB)
    assert (await api.post(f"{S}/policies", json=POLICY)).status_code == 403
    assert pid in {p["id"] for p in (await ok(await api.get(f"{S}/policies")))["policies"]}
    await api.login(PAGE_ADMIN)
    assert pid not in {p["id"] for p in (await ok(await api.get(f"{S}/policies")))["policies"]}
    assert (await api.put(f"{S}/policies/{pid}", json=POLICY)).status_code == 404
    assert (await api.post(f"{S}/policies/{pid}/retire", json={"reason": "Not ours to retire"})).status_code == 404


async def test_brsr_section_b_matrix_is_built_from_the_register(api):
    await api.login(LEAD)
    d = await ok(await api.get("/api/esg/brsr", params={"fy": CLOSED}))
    m = d["policyMatrix"]
    assert m["source"] == "policy register" and m["principles"] == [f"P{i}" for i in range(1, 10)]
    assert [r["key"] for r in m["rows"]] == ["1a", "1b", "1c", "2", "3", "4", "5", "6", "7", "8", "9", "10a", "10b", "11", "12"]
    reg = (await ok(await api.get(f"{S}/policies")))["policies"]
    for x in m["principles"]:
        has = [p for p in reg if x in p["principles"] and (p["boardApprovedOn"] or "") <= "2026-03-31"]
        assert m["rows"][0]["cells"][x]["value"] == ("Yes" if has else "No"), x


# ── HRMS feeds the same figures, through the review queue ───────────────────
async def test_hrms_workbook_files_social_figures_for_review(api, monkeypatch, tmp_path):
    from app.esg import jobs
    from app.esg.connectors.library import hrms_measure

    monkeypatch.setenv("ESG_EVIDENCE_DIR", str(tmp_path))
    monkeypatch.setattr(jobs, "backoff", lambda attempt: 0)
    await api.login(HR)
    c = next(c for c in (await ok(await api.get("/api/esg/connectors")))["items"] if c["name"] == "HRMS workforce workbook")
    code = "S_P3E9_EMP_F_REVIEWED"
    before, _ = await F.year_values(api.db, "KAVERI", OPEN)
    before_approved, _ = await F.year_values(api.db, "KAVERI", OPEN, approved_only=True)
    content = f'Location,As of,Measure,Value\nKTW-CO,2026-06-30,"{hrms_measure(code)}",41\n'.encode()
    r = await ok(await api.post(f"/api/esg/connectors/{c['id']}/upload", files={"file": ("hrms-2026-06.csv", content, "text/csv")}))
    run = await ok(await api.get(f"/api/esg/connectors/{c['id']}/runs/{r['id']}"))
    # a year's figure is kept in March of the year and filed once the year is over
    assert run["rowsAccepted"] == 1 and run["templateVersion"] >= 1 and run["entries"] == {"held": 1}, run
    assert run["filed"][0]["period"] == OPEN and run["filed"][0]["month"] == "2027-03-01", run["filed"]
    from app.esg.connectors import service as CS
    from app.esg.models_connectors import EsgConnector

    connector = await api.db.get(EsgConnector, c["id"])
    with tenant(api.db, "KAVERI"):
        res = await CS.settle_one(api.db, connector, datetime(2027, 4, 2, 3, 0, tzinfo=timezone.utc))
        await api.db.commit()
    assert res["entries"] == {"submitted": 1}, res
    async with api.maker() as s:
        with tenant(s, "KAVERI"):
            rec = (await s.execute(select(M.EsgActivityRecord).where(
                M.EsgActivityRecord.partition == "KAVERI", M.EsgActivityRecord.metricCode == code, M.EsgActivityRecord.isCurrent.is_(True),
                M.EsgActivityRecord.origin == "hrms"))).scalar_one()
            assert rec.status == M.REC_SUBMITTED and rec.value == 41 and rec.periodMonth.isoformat() == "2027-03-01"
            # waiting for review: in the form's working figures, not in the report's
            seen, _ = await F.year_values(s, "KAVERI", OPEN)
            approved, _ = await F.year_values(s, "KAVERI", OPEN, approved_only=True)
    assert seen[code] == (before[code] or 0) + 41 and approved[code] == before_approved[code]
    f = await ok(await api.get(f"{S}/forms/P3E9", params={"fy": OPEN}))
    assert f["cells"][code]["value"] == seen[code]
    assert (f["entries"][code]["state"], f["entries"][code]["origin"]) == ("SUBMITTED", "hrms")  # on the form, for its reviewer
