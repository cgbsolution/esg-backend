"""BRSR Section B: questions 1 to 12 with no gaps, the answers kept beside the policy register
(questions 5 to 9 and 12), their audit trail, and the seeded register and answers (no placeholder text).
Every test is rolled back.
"""

from __future__ import annotations

import json
import re

from sqlalchemy import select

from app.esg import models as M
from app.esg.tenancy import tenant

LEAD, CONTRIB, PAGE_LEAD = "sustainability.lead@ktw.demo", "contributor.s01@ktw.demo", "sustainability.lead@page.demo"
CLOSED, OPEN = "FY 2025-26", "FY 2026-27"
S = "/api/esg/social"
KEYS = ["1a", "1b", "1c", "2", "3", "4", "5", "6", "7", "8", "9", "10a", "10b", "11", "12"]
PRINCIPLES = [f"P{i}" for i in range(1, 10)]


async def ok(r, code: int = 200):
    assert r.status_code == code, r.text
    return r.json()


async def audit_rows(api, entity_id: str, action: str) -> list[M.EsgAuditLog]:
    async with api.maker() as s:
        with tenant(s, "KAVERI"):
            return (await s.execute(select(M.EsgAuditLog).where(M.EsgAuditLog.entityId == entity_id, M.EsgAuditLog.action == action)
                                    .order_by(M.EsgAuditLog.createdAt))).scalars().all()


def rows_of(m: dict) -> dict[str, dict]:
    return {r["key"]: r for r in m["rows"]}


async def test_matrix_answers_questions_1_to_12_in_order(api):
    await api.login(LEAD)
    for m in (await ok(await api.get(f"{S}/policy-matrix", params={"fy": CLOSED})),
              (await ok(await api.get("/api/esg/brsr", params={"fy": CLOSED})))["policyMatrix"]):
        assert [r["key"] for r in m["rows"]] == KEYS
        assert sorted({int(re.match(r"\d+", k).group()) for k in KEYS}) == list(range(1, 13))  # no question is skipped
        for r in m["rows"]:
            if r["key"] in ("7", "8", "9"):
                assert r["scope"] == "company" and r["cells"] == {} and isinstance(r["value"], str)
            else:
                assert r["scope"] == "principle" and list(r["cells"]) == PRINCIPLES, r["key"]
                assert all(c["value"] for c in r["cells"].values())
        assert set(m["answered"]) == set(KEYS)
        rows = rows_of(m)
        # every principle has a policy, so question 12 does not apply to any of them
        assert {c["value"] for c in rows["12"]["cells"].values()} == {"Not applicable"} or m["missing"]


async def test_principle_answers_are_kept_versioned_and_audited(api):
    await api.login(LEAD)
    body = {"fy": OPEN, "commitments": "  Cut Scope 1 and 2 emissions 42% by FY 2029-30 from FY 2023-24.  ",
            "performance": "Year in progress.", "reason": "Agreed with the CFO"}
    d = await ok(await api.put(f"{S}/policy-answers/principles/P6", json=body))
    assert d["version"] == 1 and d["changed"]
    [a] = await audit_rows(api, d["id"], "POLICY_ANSWER_CREATE")
    assert a.afterJson == {"commitments": "Cut Scope 1 and 2 emissions 42% by FY 2029-30 from FY 2023-24.", "performance": "Year in progress.",
                           "version": 1}
    assert a.reason == "Agreed with the CFO" and a.detailJson["principle"] == "P6"

    rows = rows_of(await ok(await api.get(f"{S}/policy-matrix", params={"fy": OPEN})))
    assert rows["5"]["cells"]["P6"]["value"] == "Cut Scope 1 and 2 emissions 42% by FY 2029-30 from FY 2023-24."
    assert rows["6"]["cells"]["P6"]["value"] == "Year in progress."

    d2 = await ok(await api.put(f"{S}/policy-answers/principles/P6", json={**body, "performance": "Six months in: 8% below the base year."}))
    assert d2 == {"id": d["id"], "version": 2, "changed": True}
    [a] = await audit_rows(api, d["id"], "POLICY_ANSWER_UPDATE")
    assert a.beforeJson == {"performance": "Year in progress.", "version": 1}
    assert a.afterJson == {"performance": "Six months in: 8% below the base year.", "version": 2}
    same = await ok(await api.put(f"{S}/policy-answers/principles/P6", json={**body, "performance": "Six months in: 8% below the base year."}))
    assert same["changed"] is False and same["version"] == 2

    got = await ok(await api.get(f"{S}/policy-answers", params={"fy": OPEN}))
    p6 = next(p for p in got["principles"] if p["principle"] == "P6")
    assert p6["covered"] and p6["version"] == 2 and p6["updatedBy"] and got["canEdit"]
    # another year keeps its own answers
    other = next(p for p in (await ok(await api.get(f"{S}/policy-answers", params={"fy": CLOSED})))["principles"] if p["principle"] == "P6")
    assert other["commitments"] != p6["commitments"]


async def test_governance_answers_are_kept_and_audited(api):
    await api.login(LEAD)
    body = {"fy": OPEN, "directorStatement": "A year of steady progress on water and safety.", "authorityName": "Anita Rao",
            "authorityDesignation": "Whole-time Director", "authorityDin": "01234567", "hasCommittee": True,
            "committeeDetails": "Sustainability Committee of the Board, meets every quarter.", "reason": "Board meeting"}
    d = await ok(await api.put(f"{S}/policy-answers/governance", json=body))
    m = await ok(await api.get(f"{S}/policy-matrix", params={"fy": OPEN}))
    rows = rows_of(m)
    assert rows["7"]["value"] == "A year of steady progress on water and safety."
    assert rows["8"]["value"] == "Anita Rao, Whole-time Director (DIN 01234567)"
    assert rows["9"]["value"] == "Yes" and rows["9"]["detail"] == "Sustainability Committee of the Board, meets every quarter."
    assert m["answered"]["7"] and m["answered"]["8"] and m["answered"]["9"]

    d2 = await ok(await api.put(f"{S}/policy-answers/governance", json={**body, "hasCommittee": False, "reason": "Committee dissolved"}))
    assert d2["version"] == d["version"] + 1
    [a] = await audit_rows(api, d["id"], "POLICY_GOVERNANCE_UPDATE")
    assert a.beforeJson["hasCommittee"] is True and a.afterJson["hasCommittee"] is False and a.afterJson["committeeDetails"] is None
    assert a.reason == "Committee dissolved"
    assert rows_of(await ok(await api.get(f"{S}/policy-matrix", params={"fy": OPEN})))["9"]["value"] == "No"

    assert (await api.put(f"{S}/policy-answers/governance", json={**body, "authorityDin": "1234"})).status_code == 422
    assert (await api.put(f"{S}/policy-answers/governance", json={**body, "committeeDetails": " "})).status_code == 422
    assert (await api.put(f"{S}/policy-answers/governance", json={**body, "fy": "2026"})).status_code == 422


async def test_reasons_when_no_policy_covers_a_principle(api):
    await api.login(LEAD)
    reg = await ok(await api.get(f"{S}/policies"))
    for p in reg["policies"]:
        if p["principles"] == ["P7"]:
            await ok(await api.post(f"{S}/policies/{p['id']}/retire", json={"reason": "Replaced by the group policy"}))
    rows = rows_of(await ok(await api.get(f"{S}/policy-matrix", params={"fy": OPEN})))
    assert rows["1a"]["cells"]["P7"]["value"] == "No" and rows["12"]["cells"]["P7"]["value"] == "—"

    url = f"{S}/policy-answers/principles/P7"
    assert (await api.put(url, json={"fy": OPEN, "notCoveredReasons": ["LATER"]})).status_code == 422
    assert (await api.put(url, json={"fy": OPEN, "notCoveredReasons": ["OTHER"]})).status_code == 422  # say what it is
    assert (await api.put(url, json={"fy": OPEN, "notCoveredOther": "No reason ticked"})).status_code == 422
    d = await ok(await api.put(url, json={"fy": OPEN, "notCoveredReasons": ["OTHER", "PLANNED_NEXT_FY"],
                                          "notCoveredOther": "The group policy is being adapted for India."}))
    m = await ok(await api.get(f"{S}/policy-matrix", params={"fy": OPEN}))
    cell = rows_of(m)["12"]["cells"]["P7"]
    assert cell["value"] == "(d) Planned for the next financial year; (e) Any other reason"
    assert cell["detail"] == "The group policy is being adapted for India." and m["answered"]["12"]
    [a] = await audit_rows(api, d["id"], "POLICY_ANSWER_CREATE")
    assert a.afterJson["notCoveredReasons"] == ["PLANNED_NEXT_FY", "OTHER"]
    # a principle a policy covers has no reasons to give
    r = await api.put(f"{S}/policy-answers/principles/P3", json={"fy": OPEN, "notCoveredReasons": ["NOT_MATERIAL"]})
    assert r.status_code == 422 and "does not apply" in r.text
    assert (await api.put(f"{S}/policy-answers/principles/P10", json={"fy": OPEN})).status_code == 404


async def test_suggestions_come_from_the_objectives_and_are_not_reported_until_saved(api):
    await api.login(LEAD)
    async with api.maker() as s:
        with tenant(s, "KAVERI"):
            env = (await s.execute(select(M.EsgObjective.name).join(M.EsgMission, M.EsgMission.id == M.EsgObjective.missionId).where(
                M.EsgObjective.partition == "KAVERI", M.EsgMission.pillar == "ENV", M.EsgObjective.metricCode.is_not(None)))).scalars().all()
    got = await ok(await api.get(f"{S}/policy-answers", params={"fy": CLOSED}))
    p6 = next(p for p in got["principles"] if p["principle"] == "P6")
    if env:
        assert all(n in p6["suggested"]["commitments"] for n in env)
        assert re.search(r"\((on track|at risk|off track)\)", p6["suggested"]["performance"] or "")
    assert [r["code"] for r in got["reasons"]] == ["NOT_MATERIAL", "NOT_READY", "NO_RESOURCES", "PLANNED_NEXT_FY", "OTHER"]
    # an empty answer is not written, and a suggestion alone is never in the matrix
    assert (await ok(await api.put(f"{S}/policy-answers/principles/P4", json={"fy": OPEN})))["changed"] is False
    rows = rows_of(await ok(await api.get(f"{S}/policy-matrix", params={"fy": OPEN})))
    assert rows["5"]["cells"]["P4"]["value"] == "—"


async def test_answers_are_kept_per_company_and_by_role(api):
    await api.login(LEAD)
    await ok(await api.put(f"{S}/policy-answers/principles/P1", json={"fy": OPEN, "commitments": "Train everyone every year."}))
    await api.login(CONTRIB)
    assert (await api.put(f"{S}/policy-answers/principles/P1", json={"fy": OPEN, "commitments": "x"})).status_code == 403
    assert (await api.put(f"{S}/policy-answers/governance", json={"fy": OPEN, "authorityName": "x"})).status_code == 403
    assert not (await ok(await api.get(f"{S}/policy-answers", params={"fy": OPEN})))["canEdit"]
    await api.login(PAGE_LEAD)
    theirs = await ok(await api.get(f"{S}/policy-answers", params={"fy": OPEN}))
    assert next(p for p in theirs["principles"] if p["principle"] == "P1")["commitments"] != "Train everyone every year."


async def test_seeded_register_and_answers_have_no_placeholders(api):
    """The seed names the agencies, loads questions 5 to 9 for the reporting year and question 12 for the year
    before it, and leaves nothing that reads as a placeholder."""
    from seed import clock, tenants
    from seed.gap import social as seed_social

    t = tenants.load("ktw")
    async with api.maker() as s:
        with tenant(s, t.partition):
            admin = await seed_social._user(s, t, "esg.admin")
            lead = await seed_social._user(s, t, "sustainability.lead")
            await seed_social._policies(s, t, admin)
            await seed_social._policy_answers(s, t, lead)
            await s.commit()
            again = await seed_social._policy_answers(s, t, lead)  # safe to run again: nothing new
    assert again == 0
    await api.login(LEAD)
    reporting = clock.last_complete_fy()
    m = await ok(await api.get(f"{S}/policy-matrix", params={"fy": reporting}))
    answers = await ok(await api.get(f"{S}/policy-answers", params={"fy": reporting}))
    reg = await ok(await api.get(f"{S}/policies"))
    text = json.dumps([m, answers, reg])
    assert not re.search(r"TODO|placeholder|lorem|\{by\}", text, re.I), re.findall(r".{40}(?:TODO|placeholder|\{by\}).{40}", text, re.I)
    assert all(m["answered"][k] for k in ("5", "6", "7", "8", "9")), m["answered"]
    rows = rows_of(m)
    assert rows["11"]["cells"]["P6"]["value"] == "Yes" and rows["11"]["cells"]["P6"]["detail"]
    assert len(rows["7"]["value"]) > 300 and rows["8"]["value"].endswith(")")
    before = clock.fy_of_start_year(clock.fy_start(clock.as_of()).year - 2)
    prior = await ok(await api.get(f"{S}/policy-matrix", params={"fy": before}))
    if "P7" in prior["missing"]:
        assert rows_of(prior)["12"]["cells"]["P7"]["value"] == "(d) Planned for the next financial year"
