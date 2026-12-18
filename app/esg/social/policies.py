"""BRSR Section B (WS6): the policy and management process matrix, questions 1 to 12.

Questions 1 to 4, 10 and 11 are worked out from the policy register as it stood at the end of the
year. The rest are answers kept for each financial year beside the register: 5, 6 and 12 per principle
(``EsgPolicyPrinciple``), 7, 8 and 9 for the company (``EsgPolicyGovernance``).

Questions 5 and 6 can start from the company's objectives: ``suggestions`` turns the objectives that
belong to a principle into text a person checks, changes and saves. Only saved text is reported.
"""

from __future__ import annotations

import re

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import models as M
from ..access import fy_bounds
from ..formatting import num
from ..models_social import NOT_COVERED_REASONS, POLICY_ACTIVE, PRINCIPLES, EsgPolicy, EsgPolicyGovernance, EsgPolicyPrinciple

PRINCIPLE_TITLES = {
    "P1": "Ethics, transparency and accountability", "P2": "Sustainable and safe goods and services", "P3": "Well-being of employees",
    "P4": "Stakeholder engagement", "P5": "Human rights", "P6": "Protecting and restoring the environment",
    "P7": "Public and regulatory policy", "P8": "Inclusive growth", "P9": "Responsible consumer engagement",
}
REVIEWED_BY = {"DIRECTOR": "Director", "BOARD_COMMITTEE": "Committee of the Board", "OTHER_COMMITTEE": "Any other committee"}
FREQUENCY = {"ANNUALLY": "Annually", "HALF_YEARLY": "Half yearly", "QUARTERLY": "Quarterly", "OTHER": "Any other"}
NONE = "—"
NOT_APPLICABLE = "Not applicable"
# Each question in a few words, for narrow tables (the PDF); ``label`` keeps SEBI's wording.
SHORT_LABELS = {
    "1a": "Policy covers the principle and its core elements", "1b": "Policy approved by the Board", "1c": "Web link of the policies",
    "2": "Policy translated into procedures", "3": "Policies extend to value chain partners",
    "4": "Codes, certifications, labels and standards adopted", "5": "Commitments, goals and targets, with timelines",
    "6": "Performance against the commitments, goals and targets", "7": "Statement by the director responsible for the report",
    "8": "Highest authority for the policies", "9": "Committee of the Board / Director deciding on sustainability",
    "10a": "Review (a): performance and follow-up action - by whom, how often",
    "10b": "Review (b): statutory compliance - by whom, how often", "11": "Independent assessment by an external agency",
    "12": "Reasons where no policy covers the principle",
}

# The fields a person keeps for each principle and for the company.
PRINCIPLE_FIELDS = ("commitments", "performance", "notCoveredReasons", "notCoveredOther")
GOVERNANCE_FIELDS = ("directorStatement", "authorityName", "authorityDesignation", "authorityDin", "hasCommittee", "committeeDetails")


def year_end(fy: str):
    return fy_bounds(fy)[1].replace(day=31)


async def register(db: AsyncSession, partition: str, fy: str) -> tuple[list[EsgPolicy], dict[str, list[EsgPolicy]]]:
    """The policies in force at the end of ``fy``, and those covering each principle."""
    end = year_end(fy)
    rows = (await db.execute(select(EsgPolicy).where(EsgPolicy.partition == partition, EsgPolicy.status == POLICY_ACTIVE)
                             .order_by(EsgPolicy.name))).scalars().all()
    pol = [p for p in rows if p.boardApprovedOn is None or p.boardApprovedOn <= end]
    return pol, {x: [p for p in pol if x in (p.principles or [])] for x in PRINCIPLES}


async def stored(db: AsyncSession, partition: str, fy: str) -> tuple[dict[str, EsgPolicyPrinciple], EsgPolicyGovernance | None]:
    by_p = {a.principle: a for a in (await db.execute(select(EsgPolicyPrinciple).where(
        EsgPolicyPrinciple.partition == partition, EsgPolicyPrinciple.fy == fy))).scalars()}
    gov = (await db.execute(select(EsgPolicyGovernance).where(
        EsgPolicyGovernance.partition == partition, EsgPolicyGovernance.fy == fy))).scalar_one_or_none()
    return by_p, gov


def reasons_text(codes: list[str] | None) -> str:
    return "; ".join(NOT_COVERED_REASONS[c] for c in NOT_COVERED_REASONS if c in (codes or []))


def authority_text(g: EsgPolicyGovernance | None) -> str:
    if g is None or not (g.authorityName or g.authorityDesignation):
        return NONE
    who = ", ".join(x for x in (g.authorityName, g.authorityDesignation) if x)
    return f"{who} (DIN {g.authorityDin})" if g.authorityDin else who


async def policy_matrix(db: AsyncSession, partition: str, fy: str) -> dict:
    """BRSR Section B, questions 1 to 12 in order, for ``fy``.

    A row answered per principle has ``scope`` "principle" and a cell for each; a row answered once
    for the company (7, 8, 9) has ``scope`` "company", a ``value`` and no cells. ``kind`` "yesno" rows
    answer Yes or No; "text" rows answer in words."""
    pol, by_p = await register(db, partition, fy)
    answers, gov = await stored(db, partition, fy)

    def yn(x: str, pred) -> dict:
        ps = by_p[x]
        return {"value": "Yes" if ps and any(pred(p) for p in ps) else "No", "policies": [p.id for p in ps if pred(p)]}

    def text(x: str, get) -> dict:
        vals = sorted({v for p in by_p[x] if (v := get(p))})
        return {"value": "; ".join(vals) if vals else NONE, "policies": [p.id for p in by_p[x] if get(p)]}

    def review(p: EsgPolicy) -> str | None:
        who, often = REVIEWED_BY.get(p.reviewedBy or ""), FREQUENCY.get(p.reviewFrequency or "")
        if not (who or often):
            return None
        return f"{who or 'Not stated'} ({often})" if often else who

    def kept(x: str, field: str) -> dict:
        a = answers.get(x)
        v = getattr(a, field) if a else None
        return {"value": v or NONE, "policies": []}

    def q12(x: str) -> dict:
        if by_p[x]:
            return {"value": NOT_APPLICABLE, "policies": []}
        a = answers.get(x)
        out = {"value": reasons_text(a.notCoveredReasons if a else None) or NONE, "policies": []}
        if a and a.notCoveredOther:
            out["detail"] = a.notCoveredOther
        return out

    def principle_row(key: str, label: str, kind: str, fn) -> dict:
        return {"key": key, "label": label, "short": SHORT_LABELS[key], "scope": "principle", "kind": kind, "cells": {x: fn(x) for x in PRINCIPLES}}

    def company_row(key: str, label: str, kind: str, value: str, detail: str | None = None) -> dict:
        return {"key": key, "label": label, "short": SHORT_LABELS[key], "scope": "company", "kind": kind, "value": value, "detail": detail,
                "cells": {}}

    committee = NONE if gov is None or gov.hasCommittee is None else ("Yes" if gov.hasCommittee else "No")
    rows = [
        principle_row("1a", "Whether your entity's policy / policies cover each principle and its core elements of the NGRBCs (Yes / No)", "yesno",
                      lambda x: yn(x, lambda p: True)),
        principle_row("1b", "Has the policy been approved by the Board? (Yes / No)", "yesno", lambda x: yn(x, lambda p: p.boardApprovedOn is not None)),
        principle_row("1c", "Web link of the policies, if available", "text", lambda x: text(x, lambda p: p.webLink)),
        principle_row("2", "Whether the entity has translated the policy into procedures (Yes / No)", "yesno",
                      lambda x: yn(x, lambda p: p.translatedToProcedures)),
        principle_row("3", "Do the enlisted policies extend to your value chain partners? (Yes / No)", "yesno",
                      lambda x: yn(x, lambda p: p.extendsToValueChain)),
        principle_row("4", "Name of the national and international codes / certifications / labels / standards adopted by your entity "
                           "and mapped to each principle", "text", lambda x: text(x, lambda p: p.standards)),
        principle_row("5", "Specific commitments, goals and targets set by the entity with defined timelines, if any", "text",
                      lambda x: kept(x, "commitments")),
        principle_row("6", "Performance of the entity against the specific commitments, goals and targets, with reasons where they "
                           "are not met", "text", lambda x: kept(x, "performance")),
        company_row("7", "Statement by the director responsible for the business responsibility report, highlighting ESG related "
                         "challenges, targets and achievements", "text", (gov.directorStatement if gov else None) or NONE),
        company_row("8", "Details of the highest authority responsible for implementation and oversight of the Business "
                         "Responsibility policy(ies)", "text", authority_text(gov)),
        company_row("9", "Does the entity have a specified Committee of the Board / Director responsible for decision making on "
                         "sustainability related issues? (Yes / No; details)", "yesno", committee,
                    gov.committeeDetails if gov and gov.hasCommittee else None),
        principle_row("10a", "Review of NGRBCs (a): performance against the above policies and follow-up action — undertaken by "
                             "Director / Committee of the Board / any other committee, and how often", "text",
                      lambda x: text(x, review)),
        principle_row("10b", "Review of NGRBCs (b): compliance with statutory requirements of relevance to the principles, and "
                             "rectification of any non-compliances — undertaken by, and how often", "text", lambda x: text(x, review)),
        principle_row("11", "Has the entity carried out independent assessment / evaluation of the working of its policies by an "
                            "external agency? (Yes / No; the agency)", "yesno",
                      lambda x: {**yn(x, lambda p: p.independentAssessment),
                                 "detail": "; ".join(sorted({p.assessor for p in by_p[x] if p.independentAssessment and p.assessor}))}),
        principle_row("12", "If no policy covers a principle (question 1a is No), the reasons", "text", q12),
    ]
    missing = [x for x in PRINCIPLES if not by_p[x]]
    return {"fy": fy, "principles": list(PRINCIPLES), "rows": rows, "policies": {p.id: p.name for p in pol},
            "missing": missing, "answered": answered(rows, missing, gov), "source": "policy register"}


def answered(rows: list[dict], missing: list[str], gov: EsgPolicyGovernance | None) -> dict[str, bool]:
    """Whether each question has its answer: what coverage counts. Questions 1 to 4, 10 and 11 always
    have one (the register's); 5 and 6 need text for every principle a policy covers; 12 needs a reason
    for every principle none covers."""
    out: dict[str, bool] = {}
    for r in rows:
        k = r["key"]
        if k in ("5", "6"):
            out[k] = all(r["cells"][x]["value"] != NONE for x in r["cells"] if x not in missing)
        elif k == "12":
            out[k] = all(r["cells"][x]["value"] != NONE for x in missing)
        elif k == "9":
            out[k] = gov is not None and gov.hasCommittee is not None and (not gov.hasCommittee or bool(gov.committeeDetails))
        elif r["scope"] == "company":
            out[k] = r["value"] != NONE
        else:
            out[k] = True
    return out


# ── suggestions for questions 5 and 6, from the company's objectives ─────────
# A mission belongs to the principle of its first objective with a known measure, else to its pillar's.
METRIC_PRINCIPLE = {
    "DAYS_PAYABLE": "P1", "LTIFR": "P3", "FATALITIES": "P3", "WELLBEING_SPEND_PCT_REV": "P3",
    "WOMEN_PCT": "P5", "WAGES_FEMALE_PCT": "P5", "POSH_COMPLAINTS": "P5",
    "MSME_SOURCING_PCT": "P8", "INDIA_SOURCING_PCT": "P8", "WAGES_SMALL_TOWN_PCT": "P8",
}
PILLAR_PRINCIPLE = {"ENV": "P6"}
STATUS_WORDS = {"GREEN": "on track", "AMBER": "at risk", "RED": "off track"}


UNIT_WORDS = {"per mn h": "per million hours worked"}


def amount(v: float, unit: str) -> str:
    a = abs(v)
    s = num(v, 0 if a >= 1000 else 1 if a >= 100 else 2)
    return f"{s}%" if unit == "%" else f"{s} {UNIT_WORDS.get(unit, unit)}"


def _order(code: str) -> list:
    return [int(p) if p.isdigit() else p for p in re.split(r"[.]", code)]


async def suggestions(db: AsyncSession, partition: str, fy: str) -> dict[str, dict]:
    """For each principle with measured objectives: draft text for question 5 (the commitments) and
    question 6 (performance in the last complete year up to ``fy``), and the objectives behind plan."""
    from ..progress import ProgressBook

    missions = (await db.execute(select(M.EsgMission).where(M.EsgMission.partition == partition)
                                 .order_by(M.EsgMission.sortOrder, M.EsgMission.code))).scalars().all()
    objs = (await db.execute(select(M.EsgObjective).where(M.EsgObjective.partition == partition))).scalars().all()
    by_mission: dict[str, list[M.EsgObjective]] = {}
    for o in sorted(objs, key=lambda o: _order(o.code)):
        by_mission.setdefault(o.missionId, []).append(o)
    groups: dict[str, list[M.EsgObjective]] = {}
    for ms in missions:
        mine = by_mission.get(ms.id, [])
        p = next((METRIC_PRINCIPLE[o.metricCode] for o in mine if o.metricCode in METRIC_PRINCIPLE), PILLAR_PRINCIPLE.get(ms.pillar))
        if p:
            groups.setdefault(p, []).extend(o for o in mine if o.metricCode)
    targets = (await db.execute(select(M.EsgTarget).where(M.EsgTarget.partition == partition).order_by(M.EsgTarget.code))).scalars().all()
    book = ProgressBook(db, partition, as_of=fy)
    await book.load([o for g in groups.values() for o in g])

    out: dict[str, dict] = {}
    for p in PRINCIPLES:
        items = groups.get(p, [])
        commit, perf, behind = [], [], []
        for o in items:
            b, t = amount(o.baselineValue, o.unit), amount(o.targetValue, o.unit)
            if o.direction == "DECREASE" and o.baselineValue > 0:
                commit.append(f"{o.name}: {round((o.baselineValue - o.targetValue) / o.baselineValue * 100)}% lower by {o.targetYear}, "
                              f"from {b} in {o.baselineYear} to {t}")
            else:
                commit.append(f"{o.name}: from {b} in {o.baselineYear} to {t} by {o.targetYear}")
            s = book.summary(o)
            act = s["latestActual"]
            if act and s["rag"] in STATUS_WORDS:
                perf.append(f"{o.name}: {amount(act['value'], o.unit)} in {act['fy']}, against {b} in {o.baselineYear} and a target "
                            f"of {t} by {o.targetYear} ({STATUS_WORDS[s['rag']]})")
                if s["rag"] != "GREEN":
                    behind.append(o.metricCode)
        if p == "P6":
            commit += [f"Net zero for {t.scopeCoverage.replace('S1+S2', 'Scope 1 and 2').replace('+', ' and ')} emissions by {t.netZeroYear}"
                       for t in targets if t.netZeroYear]
        if commit or perf:
            out[p] = {"commitments": "; ".join(commit) + "." if commit else None,
                      "performance": "; ".join(perf) + "." if perf else None, "behind": behind}
    return out


async def answers(db: AsyncSession, partition: str, fy: str, *, suggest: bool = True) -> dict:
    """What a person edits for ``fy``: the kept answers by principle (with whether a policy covers it and
    the suggested text) and the company's governance answers."""
    _pol, by_p = await register(db, partition, fy)
    kept, gov = await stored(db, partition, fy)
    sug = await suggestions(db, partition, fy) if suggest else {}
    principles = []
    for x in PRINCIPLES:
        a = kept.get(x)
        principles.append({
            "principle": x, "title": PRINCIPLE_TITLES[x], "covered": bool(by_p[x]), "policies": [p.name for p in by_p[x]],
            **{f: getattr(a, f) if a else ([] if f == "notCoveredReasons" else None) for f in PRINCIPLE_FIELDS},
            "version": a.version if a else 0, "updatedAt": a.updatedAt.isoformat() if a and a.updatedAt else None,
            "updatedById": a.updatedById if a else None,
            "suggested": {k: (sug.get(x) or {}).get(k) for k in ("commitments", "performance")},
        })
    g = {f: getattr(gov, f) if gov else None for f in GOVERNANCE_FIELDS}
    g |= {"version": gov.version if gov else 0, "updatedAt": gov.updatedAt.isoformat() if gov and gov.updatedAt else None,
          "updatedById": gov.updatedById if gov else None}
    return {"fy": fy, "principles": principles, "governance": g,
            "reasons": [{"code": k, "label": v} for k, v in NOT_COVERED_REASONS.items()]}
