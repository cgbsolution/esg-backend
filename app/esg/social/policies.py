"""The BRSR Section B policy and management process matrix, built from the policy register (WS6)."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..access import fy_bounds
from ..models_social import POLICY_ACTIVE, PRINCIPLES, EsgPolicy


async def policy_matrix(db: AsyncSession, partition: str, fy: str) -> dict:
    """BRSR Section B, "Policy and management processes", built from the register as it stood at the end of ``fy``."""
    end = fy_bounds(fy)[1].replace(day=31)
    rows = (await db.execute(select(EsgPolicy).where(EsgPolicy.partition == partition, EsgPolicy.status == POLICY_ACTIVE)
                             .order_by(EsgPolicy.name))).scalars().all()
    pol = [p for p in rows if p.boardApprovedOn is None or p.boardApprovedOn <= end]
    by_p = {x: [p for p in pol if x in (p.principles or [])] for x in PRINCIPLES}

    def yn(x: str, pred) -> dict:
        ps = by_p[x]
        return {"value": "Yes" if ps and any(pred(p) for p in ps) else "No", "policies": [p.id for p in ps if pred(p)]}

    def text(x: str, get) -> dict:
        vals = sorted({v for p in by_p[x] if (v := get(p))})
        return {"value": "; ".join(vals) if vals else "—", "policies": [p.id for p in by_p[x] if get(p)]}

    rev = {"DIRECTOR": "Director", "BOARD_COMMITTEE": "Committee of the Board", "OTHER_COMMITTEE": "Any other committee"}
    freq = {"ANNUALLY": "Annually", "HALF_YEARLY": "Half yearly", "QUARTERLY": "Quarterly", "OTHER": "Any other"}
    spec = [
        ("1a", "Whether your entity's policy / policies cover each principle and its core elements of the NGRBCs (Yes / No)",
         lambda x: yn(x, lambda p: True)),
        ("1b", "Has the policy been approved by the Board? (Yes / No)", lambda x: yn(x, lambda p: p.boardApprovedOn is not None)),
        ("1c", "Web link of the policies, if available", lambda x: text(x, lambda p: p.webLink)),
        ("2", "Whether the entity has translated the policy into procedures (Yes / No)", lambda x: yn(x, lambda p: p.translatedToProcedures)),
        ("3", "Do the enlisted policies extend to your value chain partners? (Yes / No)", lambda x: yn(x, lambda p: p.extendsToValueChain)),
        ("4", "Name of the national and international codes / certifications / labels / standards adopted", lambda x: text(x, lambda p: p.standards)),
        ("10a", "Review of NGRBCs: performance against the policies and follow-up action — undertaken by",
         lambda x: text(x, lambda p: rev.get(p.reviewedBy or ""))),
        ("10b", "Review of NGRBCs: frequency", lambda x: text(x, lambda p: freq.get(p.reviewFrequency or ""))),
        ("11", "Has the entity carried out independent assessment / evaluation of the working of its policies by an external agency? "
               "(Yes / No; the agency)",
         lambda x: {**yn(x, lambda p: p.independentAssessment),
                    "detail": "; ".join(sorted({p.assessor for p in by_p[x] if p.independentAssessment and p.assessor}))}),
    ]
    out_rows = [{"key": k, "label": label, "cells": {x: fn(x) for x in PRINCIPLES}} for k, label, fn in spec]
    missing = [x for x in PRINCIPLES if not by_p[x]]
    return {"fy": fy, "principles": list(PRINCIPLES), "rows": out_rows, "policies": {p.id: p.name for p in pol},
            "missing": missing, "source": "policy register"}
