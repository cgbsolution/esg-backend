"""Questionnaire definitions and the rules that read them. Pure: no database.

A definition is JSON so that a company can publish a new version without a
release. Shape::

    {"title": str, "intro": str?,
     "sections": [{"code": str, "title": str, "questions": [Question, ...]}]}

    Question = {
      "code": "S1S2_TCO2E",           # stable across versions; answers are matched by it
      "kind": "number" | "percent" | "yesno" | "text" | "choice" | "file",
      "text": str, "help": str?,
      "unit": "tCO2e",                # canonical unit (number); answers are stored in it
      "units": ["tCO2e", "kgCO2e"],   # what the supplier may type in (number)
      "options": [str, ...],          # choice
      "required": bool,
      "evidence": "none" | "optional" | "required" | "if_yes" | "if_no",
      "detail": "none" | "optional" | "if_no" | "if_yes",   # yes/no: free text that explains the answer
      "showIf": {"q": "HAS_ETP", "eq": "yes"} | {"q": "X", "gt": 0} | null,
      "min": 0, "max": 100,           # plausible bounds, checked on submit
      "auditAreas": ["Wastewater"],   # a Yes contradicts an NC found in these areas of the site audit
      "brsr": "Value chain, Core: Scope 1+2",  # where the answer is used (shown to reviewers)
      "attribute": "GHG",             # which of the nine BRSR Core attributes it belongs to (None: supports others)
      "derived": {"add": [...], "subtract": [...], "per": "REVENUE_CR", "scale": 100}
                                      # worked out from earlier answers, never typed: (Σadd − Σsubtract) ÷ per × scale
    }
"""

from __future__ import annotations

import copy
import hashlib
import json

KINDS = ("number", "percent", "yesno", "text", "choice", "file")
EVIDENCE = ("none", "optional", "required", "if_yes", "if_no")
DETAIL = ("none", "optional", "if_yes", "if_no")
SEP = " — "  # between Yes/No and the supplier's explanation, as answers were always stored

# What a supplier may type, per canonical unit: multiply by the factor to get the canonical value.
UNITS: dict[str, dict[str, float]] = {
    "tCO2e": {"tCO2e": 1.0, "kgCO2e": 0.001},
    "GJ": {"GJ": 1.0, "MWh": 3.6, "kWh": 0.0036},
    "kL": {"kL": 1.0, "m³": 1.0, "ML": 1000.0, "L": 0.001},
    "t": {"t": 1.0, "kg": 0.001},
    "₹ crore": {"₹ crore": 1.0, "₹ lakh": 0.01},
}

CODE = "BRSR_CORE_LITE_APPAREL"

# SEBI's BRSR Core (July 2023): the nine attributes a listed company discloses for its value chain.
ATTRIBUTES: list[tuple[str, str]] = [
    ("GHG", "GHG footprint"),
    ("WATER", "Water footprint"),
    ("ENERGY", "Energy footprint"),
    ("CIRCULARITY", "Embracing circularity"),
    ("WELLBEING", "Employee wellbeing and safety"),
    ("GENDER", "Gender diversity"),
    ("INCLUSIVE", "Inclusive development"),
    ("FAIRNESS", "Fairness with customers and suppliers"),
    ("OPENNESS", "Openness of business"),
]
ATTRIBUTE_TITLE = dict(ATTRIBUTES)
# Versions written before questions named their attribute: where their questions belong.
ATTRIBUTE_OF = {"S1S2_TCO2E": "GHG", "S1S2_VERIFIED": "GHG", "ENERGY_GJ": "ENERGY", "RENEWABLE_PCT": "ENERGY", "WATER_KL": "WATER",
                "WATER_STRESS": "WATER", "HAS_ETP": "WATER", "WASTEWATER_COMPLIANT": "WATER", "WASTE_T": "CIRCULARITY",
                "LTIFR": "WELLBEING", "WOMEN_PCT": "GENDER"}


def _q(code, kind, text, help_="", **kw) -> dict:
    q = {"code": code, "kind": kind, "text": text, "help": help_, "required": False, "evidence": "none", "detail": "none",
         "showIf": None, "auditAreas": []}
    q.update(kw)
    return q


# Version 1 is the questionnaire suppliers answered before the portal, unchanged, so
# their answers still read the same.
V1 = {
    "title": "BRSR Core value-chain questionnaire",
    "sections": [
        {"code": "ENV", "title": "Environment (BRSR Core-lite)", "questions": [
            _q("S1S2_TCO2E", "number", "Scope 1 + Scope 2 GHG emissions of the facilities that supply us, for the last financial year",
               "Location-based Scope 2. Attach your GHG inventory or verification statement if you have one.",
               unit="tCO2e", units=["tCO2e"], required=True, evidence="optional", min=0, brsr="Value chain, Core: Scope 1 + 2"),
            _q("ENERGY_GJ", "number", "Total energy consumed by those facilities", "Electricity, fuels and steam, converted to GJ.",
               unit="GJ", units=["GJ"], min=0),
            _q("RENEWABLE_PCT", "percent", "Share of electricity from renewable sources", "Rooftop solar, green PPA or green tariff.",
               unit="%", required=True, min=0, max=100, brsr="Value chain, Core: renewable share"),
            _q("WATER_KL", "number", "Total water withdrawal", "All sources: borewell, municipal, tanker, rainwater.",
               unit="kL", units=["kL"], required=True, min=0, brsr="Value chain, Core: water"),
            _q("WASTE_T", "number", "Total waste generated", "Hazardous and non-hazardous, in tonnes.", unit="t", units=["t"], min=0),
        ]},
        {"code": "CHEM", "title": "Apparel chemistry", "questions": [
            _q("WASTEWATER_COMPLIANT", "yesno", "Were all treated wastewater samples within your consent / ZDHC-style limits during the year?",
               "Attach your latest wastewater test report. If any sample exceeded a limit, answer No and explain.",
               required=True, evidence="optional", detail="optional", auditAreas=["Wastewater"]),
            _q("MRSL_CONFORMANCE", "yesno", "Do all chemical formulations used in our products conform to the current MRSL?",
               "Attach your MRSL conformance declaration or chemical inventory screening result.",
               required=True, evidence="optional", detail="optional", auditAreas=["Chemical storage", "Chemical management"]),
        ]},
        {"code": "SOC", "title": "Social", "questions": [
            _q("LTIFR", "number", "Lost-time injury frequency rate (LTIFR), employees and workers",
               "Lost-time injuries × 1,000,000 ÷ hours worked.", unit="per million hours worked", units=["per million hours worked"],
               required=True, min=0, max=100, brsr="Value chain, Core: LTIFR"),
            _q("WOMEN_PCT", "percent", "Women as a share of the total workforce", "Employees and workers, permanent and contract.",
               unit="%", required=True, min=0, max=100, brsr="Value chain, Core: gender diversity"),
        ]},
    ],
}

# Version 2: units the supplier may choose, the share of output that lets us allocate
# their total, chemicals and wastewater asked only of wet processors, labour practices,
# and evidence that is required where the answer needs it.
V2 = {
    "title": "BRSR Core value-chain questionnaire (apparel)",
    "intro": "Answers cover the facilities that make what you supply to us, for the financial year shown. "
             "Your answers are reviewed before we use them.",
    "sections": [
        {"code": "ENV", "title": "Energy and emissions", "questions": [
            _q("S1S2_TCO2E", "number", "Scope 1 + Scope 2 GHG emissions of the facilities that supply us",
               "Location-based Scope 2, for the financial year. Attach your GHG inventory or verification statement.",
               unit="tCO2e", units=["tCO2e", "kgCO2e"], required=True, evidence="required", min=0, brsr="Value chain, Core: Scope 1 + 2"),
            _q("S1S2_VERIFIED", "yesno", "Has a third party verified this emissions figure?",
               "For example under ISO 14064-3. Attach the verification statement.", required=True, evidence="if_yes"),
            _q("SHARE_OUTPUT_PCT", "percent", "Share of those facilities' output that you supplied to us",
               "By value or by volume, for the same year. We use it to count only the part of your emissions that relates to us.",
               unit="%", required=False, min=0, max=100),
            _q("ENERGY_GJ", "number", "Total energy consumed by those facilities", "Electricity, fuels and steam.",
               unit="GJ", units=["GJ", "MWh", "kWh"], min=0),
            _q("RENEWABLE_PCT", "percent", "Share of electricity from renewable sources", "Rooftop solar, green PPA or green tariff.",
               unit="%", required=True, min=0, max=100, brsr="Value chain, Core: renewable share"),
        ]},
        {"code": "WATER", "title": "Water and waste", "questions": [
            _q("WATER_KL", "number", "Total water withdrawal", "All sources: borewell, municipal, tanker, rainwater.",
               unit="kL", units=["kL", "m³", "ML"], required=True, min=0, brsr="Value chain, Core: water"),
            _q("WATER_STRESS", "yesno", "Is any of these facilities in an area of high water stress?",
               "Use the WRI Aqueduct tool or your state's groundwater category.", required=False, detail="optional"),
            _q("WASTE_T", "number", "Total waste generated", "Hazardous and non-hazardous.", unit="t", units=["t", "kg"], min=0),
        ]},
        {"code": "CHEM", "title": "Chemicals and wastewater", "questions": [
            _q("HAS_ETP", "yesno", "Do these facilities discharge process wastewater from dyeing, washing or printing?",
               "Answer No if you only cut and sew.", required=True),
            _q("WASTEWATER_COMPLIANT", "yesno", "Were all treated wastewater samples within your consent and ZDHC limits during the year?",
               "Attach your latest wastewater test report. If any sample exceeded a limit, answer No and explain.",
               required=True, evidence="if_yes", detail="if_no", showIf={"q": "HAS_ETP", "eq": "yes"}, auditAreas=["Wastewater"]),
            _q("MRSL_CONFORMANCE", "yesno", "Do all chemical formulations used in our products conform to the current ZDHC MRSL?",
               "Attach your MRSL conformance declaration or the screening result of your chemical inventory.",
               required=True, evidence="if_yes", detail="if_no", auditAreas=["Chemical storage", "Chemical management"]),
            _q("CHEM_INVENTORY", "file", "Your current chemical inventory", "A spreadsheet or PDF listing products, suppliers and CAS numbers.",
               evidence="optional"),
        ]},
        {"code": "LAB", "title": "Labour practices", "questions": [
            _q("LTIFR", "number", "Lost-time injury frequency rate (LTIFR), employees and workers",
               "Lost-time injuries × 1,000,000 ÷ hours worked.", unit="per million hours worked", units=["per million hours worked"],
               required=True, min=0, max=100, brsr="Value chain, Core: LTIFR"),
            _q("WOMEN_PCT", "percent", "Women as a share of the total workforce", "Employees and workers, permanent and contract.",
               unit="%", required=True, min=0, max=100, brsr="Value chain, Core: gender diversity"),
            _q("MIN_WAGE_ALL", "yesno", "Are all workers, including contract workers, paid at least the applicable minimum wage?",
               "If No, say how many and what you are doing about it.", required=True, detail="if_no"),
            _q("CHILD_FORCED_POLICY", "yesno", "Do you have a written policy against child and forced labour that workers know about?",
               "Attach the policy.", required=True, evidence="if_yes", detail="if_no"),
            _q("GRIEVANCE", "yesno", "Can workers raise grievances without fear of retaliation?", "For example a committee, a helpline or a box.",
               required=True, detail="optional"),
            _q("SOCIAL_AUDIT", "choice", "Most recent social compliance audit or certification", "",
               options=["SA8000", "WRAP", "SMETA", "amfori BSCI", "Other", "None"], required=False, evidence="optional"),
        ]},
    ],
}

_BY_VALUE = "By value."
_EMPLOYEES = "Employees and workers, permanent and contract."
_RELATED = "By value. Related parties as defined in the Companies Act, 2013."


def _derived(code, kind, text, help_, unit, rule, attribute, **kw) -> dict:
    """A figure the portal works out from earlier answers; the supplier never types it."""
    if kind == "number":
        kw["units"] = [unit]
    return _q(code, kind, text, help_, unit=unit, derived=rule, attribute=attribute, min=0, **kw)


def _intensity(code, text, help_, unit, of, attribute) -> dict:
    return _derived(code, "number", text, help_, unit, {"add": [of], "per": "REVENUE_CR"}, attribute)


# Version 3: every one of the nine BRSR Core attributes SEBI expects for the value chain,
# with intensities and shares worked out from the figures the supplier gives us.
V3 = {
    "title": V2["title"],
    "intro": V2["intro"],
    "sections": [
        {"code": "ORG", "title": "Your business", "questions": [
            _q("REVENUE_CR", "number", "Revenue from operations for the year",
               "Of the business that runs these facilities. We use it to work out intensity figures.",
               unit="₹ crore", units=["₹ crore", "₹ lakh"], required=True, min=0, attribute=None),
            dict(V2["sections"][0]["questions"][2], attribute=None),   # SHARE_OUTPUT_PCT
        ]},
        {"code": "GHG", "title": "GHG footprint", "questions": [
            _q("SCOPE1_TCO2E", "number", "Scope 1 GHG emissions of the facilities that supply us",
               "Direct emissions: fuels burnt on site, your own vehicles and refrigerant leaks.",
               unit="tCO2e", units=["tCO2e", "kgCO2e"], required=True, evidence="optional", min=0,
               brsr="Value chain, Core: Scope 1", attribute="GHG"),
            _q("SCOPE2_TCO2E", "number", "Scope 2 GHG emissions of the facilities that supply us",
               "Location-based: the electricity and steam you buy. Attach your GHG inventory if you have one.",
               unit="tCO2e", units=["tCO2e", "kgCO2e"], required=True, evidence="optional", min=0,
               brsr="Value chain, Core: Scope 2", attribute="GHG"),
            _derived("S1S2_TCO2E", "number", "Scope 1 + Scope 2 GHG emissions of the facilities that supply us", "",
                     "tCO2e", {"add": ["SCOPE1_TCO2E", "SCOPE2_TCO2E"]}, "GHG", brsr="Value chain, Core: Scope 1 + 2"),
            _intensity("GHG_INTENSITY", "GHG emissions intensity", "Scope 1 + Scope 2 emissions per ₹ crore of revenue.",
                       "tCO2e per ₹ crore", "S1S2_TCO2E", "GHG"),
            dict(V2["sections"][0]["questions"][1], attribute="GHG"),  # S1S2_VERIFIED
        ]},
        {"code": "WATER_FP", "title": "Water footprint", "questions": [
            dict(V2["sections"][1]["questions"][0], attribute="WATER"),  # WATER_KL
            _q("WATER_DISCHARGE_KL", "number", "Total water discharged",
               "Treated or untreated, to sewers, surface water, groundwater or other parties.",
               unit="kL", units=["kL", "m³", "ML"], required=True, min=0, attribute="WATER"),
            _derived("WATER_CONSUMPTION_KL", "number", "Water consumption", "Withdrawal minus discharge.", "kL",
                     {"add": ["WATER_KL"], "subtract": ["WATER_DISCHARGE_KL"]}, "WATER", brsr="Value chain, Core: water"),
            _intensity("WATER_INTENSITY", "Water consumption intensity", "Water consumed per ₹ crore of revenue.",
                       "kL per ₹ crore", "WATER_CONSUMPTION_KL", "WATER"),
            dict(V2["sections"][1]["questions"][1], attribute="WATER"),  # WATER_STRESS
        ]},
        {"code": "ENERGY", "title": "Energy footprint", "questions": [
            dict(V2["sections"][0]["questions"][3], required=True, brsr="Value chain, Core: energy", attribute="ENERGY"),  # ENERGY_GJ
            _q("RENEWABLE_ENERGY_GJ", "number", "Energy from renewable sources",
               "Rooftop solar, green PPA, green tariff and biomass.", unit="GJ", units=["GJ", "MWh", "kWh"],
               required=True, min=0, attribute="ENERGY"),
            _derived("RENEWABLE_ENERGY_PCT", "percent", "Share of energy from renewable sources", "", "%",
                     {"add": ["RENEWABLE_ENERGY_GJ"], "per": "ENERGY_GJ", "scale": 100}, "ENERGY", max=100,
                     brsr="Value chain, Core: renewable share of energy"),
            dict(V2["sections"][0]["questions"][4], attribute="ENERGY"),  # RENEWABLE_PCT, of electricity: earlier years compare with it
            _intensity("ENERGY_INTENSITY", "Energy intensity", "Energy consumed per ₹ crore of revenue.",
                       "GJ per ₹ crore", "ENERGY_GJ", "ENERGY"),
        ]},
        {"code": "CIRCULARITY", "title": "Embracing circularity", "questions": [
            dict(V2["sections"][1]["questions"][2], required=True, attribute="CIRCULARITY"),  # WASTE_T
            _q("WASTE_RECOVERED_T", "number", "Waste recovered", "Recycled, re-used or recovered in other ways.",
               unit="t", units=["t", "kg"], required=True, min=0, attribute="CIRCULARITY"),
            _q("WASTE_DISPOSED_T", "number", "Waste disposed of", "Burnt, sent to landfill or disposed of in other ways.",
               unit="t", units=["t", "kg"], required=True, min=0, attribute="CIRCULARITY"),
            _intensity("WASTE_INTENSITY", "Waste intensity", "Waste generated per ₹ crore of revenue.",
                       "t per ₹ crore", "WASTE_T", "CIRCULARITY"),
        ]},
        {"code": "WELLBEING", "title": "Employee wellbeing and safety", "questions": [
            _q("WELLBEING_SPEND_PCT", "percent", "Spending on employee wellbeing, as a share of revenue",
               "Health and accident insurance, maternity and paternity benefits, day care and similar.",
               unit="%", required=True, min=0, max=100, attribute="WELLBEING"),
            dict(V2["sections"][3]["questions"][0], attribute="WELLBEING"),  # LTIFR
            _q("FATALITIES", "number", "Work-related deaths during the year", _EMPLOYEES, unit="people", units=["people"],
               required=True, min=0, attribute="WELLBEING"),
            _q("PERM_DISABILITY", "number", "Work-related injuries that caused permanent disability", _EMPLOYEES,
               unit="people", units=["people"], required=True, min=0, attribute="WELLBEING"),
        ]},
        {"code": "GENDER", "title": "Gender diversity", "questions": [
            _q("FEMALE_WAGES_PCT", "percent", "Wages paid to women, as a share of total wages",
               "Gross wages of female employees and workers.", unit="%", required=True, min=0, max=100,
               brsr="Value chain, Core: gender diversity", attribute="GENDER"),
            _q("POSH_COMPLAINTS", "number", "Sexual harassment complaints received", "Under the POSH Act, during the year.",
               unit="complaints", units=["complaints"], required=True, min=0, attribute="GENDER"),
            dict(V2["sections"][3]["questions"][1], attribute="GENDER"),  # WOMEN_PCT
        ]},
        {"code": "INCLUSIVE", "title": "Inclusive development", "questions": [
            _q("MSME_INPUT_PCT", "percent", "Inputs bought from MSMEs and small producers, as a share of all inputs", _BY_VALUE,
               unit="%", required=True, min=0, max=100, attribute="INCLUSIVE"),
            _q("INDIA_INPUT_PCT", "percent", "Inputs bought from within India, as a share of all inputs", _BY_VALUE,
               unit="%", required=True, min=0, max=100, attribute="INCLUSIVE"),
            _q("SMALL_TOWN_WAGES_PCT", "percent", "Wages paid in villages and smaller towns, as a share of total wages",
               "Rural, semi-urban and urban locations; leave out metro cities.", unit="%", required=True, min=0, max=100,
               attribute="INCLUSIVE"),
        ]},
        {"code": "FAIRNESS", "title": "Fairness with customers and suppliers", "questions": [
            _q("DATA_BREACHES", "number", "Data breaches and cyber security incidents", "During the year.",
               unit="incidents", units=["incidents"], required=True, min=0, attribute="FAIRNESS"),
            _q("CUSTOMER_DATA_BREACHES", "number", "How many of these involved customers' personal data?", "",
               unit="incidents", units=["incidents"], required=True, min=0, showIf={"q": "DATA_BREACHES", "gt": 0},
               attribute="FAIRNESS"),
            _q("CUSTOMER_COMPLAINTS", "number", "Complaints received from customers", "During the year, on any subject.",
               unit="complaints", units=["complaints"], required=True, min=0, attribute="FAIRNESS"),
            _q("PAYABLE_DAYS", "number", "Average number of days you take to pay your suppliers",
               "Accounts payable ÷ cost of goods bought × 365.", unit="days", units=["days"], min=0, max=365,
               attribute="FAIRNESS"),
        ]},
        {"code": "OPENNESS", "title": "Openness of business", "questions": [
            _q("PURCHASES_TRADING_PCT", "percent", "Purchases from trading houses, as a share of all purchases", _BY_VALUE,
               unit="%", required=True, min=0, max=100, attribute="OPENNESS"),
            _q("SALES_DEALERS_PCT", "percent", "Sales to dealers and distributors, as a share of all sales", _BY_VALUE,
               unit="%", required=True, min=0, max=100, attribute="OPENNESS"),
            _q("RPT_PURCHASES_PCT", "percent", "Purchases from related parties, as a share of all purchases", _RELATED,
               unit="%", required=True, min=0, max=100, attribute="OPENNESS"),
            _q("RPT_SALES_PCT", "percent", "Sales to related parties, as a share of all sales", _RELATED,
               unit="%", required=True, min=0, max=100, attribute="OPENNESS"),
        ]},
        {"code": "CHEM", "title": V2["sections"][2]["title"], "questions": [
            dict(V2["sections"][2]["questions"][0], attribute="WATER"),  # HAS_ETP
            dict(V2["sections"][2]["questions"][1], attribute="WATER"),  # WASTEWATER_COMPLIANT
            dict(V2["sections"][2]["questions"][2], attribute=None),     # MRSL_CONFORMANCE
            dict(V2["sections"][2]["questions"][3], attribute=None),     # CHEM_INVENTORY
        ]},
        {"code": "LAB", "title": V2["sections"][3]["title"],
         "questions": [dict(q, attribute=None) for q in V2["sections"][3]["questions"][2:]]},
    ],
}

BUILT_IN = {(CODE, 1): V1, (CODE, 2): V2, (CODE, 3): V3}
LATEST = 3  # what a new campaign asks unless the company chooses another version


class DefinitionError(ValueError):
    pass


def questions(defn: dict) -> list[dict]:
    return [q for s in defn.get("sections", []) for q in s.get("questions", [])]


def by_code(defn: dict) -> dict[str, dict]:
    return {q["code"]: q for q in questions(defn)}


def validate(defn: dict) -> list[str]:
    """Problems with a definition a person wrote, in words. Empty when it can be published."""
    errs: list[str] = []
    if not isinstance(defn, dict) or not str(defn.get("title", "")).strip():
        return ["The questionnaire needs a title."]
    secs = defn.get("sections")
    if not isinstance(secs, list) or not secs:
        return ["The questionnaire needs at least one section."]
    seen: set[str] = set()
    order: list[str] = []
    for s in secs:
        if not str(s.get("code", "")).strip() or not str(s.get("title", "")).strip():
            errs.append("Every section needs a code and a title.")
        for q in s.get("questions") or []:
            c = str(q.get("code", "")).strip()
            if not c or not c.replace("_", "").isalnum() or c.upper() != c:
                errs.append(f"Question code '{c}' must be capital letters, digits and underscores.")
                continue
            if c in seen:
                errs.append(f"Question {c} appears twice.")
            seen.add(c)
            if q.get("kind") not in KINDS:
                errs.append(f"{c}: kind must be one of {', '.join(KINDS)}.")
            if not str(q.get("text", "")).strip():
                errs.append(f"{c}: the question has no text.")
            if q.get("evidence", "none") not in EVIDENCE:
                errs.append(f"{c}: evidence must be one of {', '.join(EVIDENCE)}.")
            if q.get("detail", "none") not in DETAIL:
                errs.append(f"{c}: detail must be one of {', '.join(DETAIL)}.")
            if q.get("kind") == "number":
                u = q.get("unit")
                if not u:
                    errs.append(f"{c}: a number needs a unit.")
                for x in q.get("units") or [u]:
                    if x != u and x not in UNITS.get(u, {}):
                        errs.append(f"{c}: {x} cannot be converted to {u}.")
            if q.get("kind") == "choice" and not q.get("options"):
                errs.append(f"{c}: a choice needs options.")
            if q.get("evidence") in ("if_yes", "if_no") and q.get("kind") != "yesno":
                errs.append(f"{c}: evidence '{q.get('evidence')}' only fits a yes/no question.")
            cond = q.get("showIf")
            if cond:
                if cond.get("q") not in order:
                    errs.append(f"{c}: it depends on {cond.get('q')}, which is not a question asked before it.")
            if q.get("attribute") is not None and q.get("attribute") not in ATTRIBUTE_TITLE:
                errs.append(f"{c}: attribute must be one of {', '.join(ATTRIBUTE_TITLE)}.")
            rule = q.get("derived")
            if rule:
                if q.get("kind") not in ("number", "percent"):
                    errs.append(f"{c}: only a number or a percentage can be worked out from other answers.")
                if q.get("required"):
                    errs.append(f"{c}: a figure worked out from other answers cannot be required.")
                refs = [*(rule.get("add") or []), *(rule.get("subtract") or []), *([rule["per"]] if rule.get("per") else [])]
                if not rule.get("add"):
                    errs.append(f"{c}: say which answers it adds up.")
                for r in refs:
                    if r not in order:
                        errs.append(f"{c}: it is worked out from {r}, which is not a question asked before it.")
            order.append(c)
    return errs


# ── BRSR Core attributes ────────────────────────────────────────────────────
def attribute_of(q: dict) -> str | None:
    """The BRSR Core attribute a question informs; None for questions that support others."""
    if "attribute" in q:
        return q["attribute"]
    return ATTRIBUTE_OF.get(q.get("code", ""))


def is_derived(q: dict) -> bool:
    return bool(q.get("derived"))


def attribute_coverage(defn: dict, answers: dict[str, dict] | None = None) -> dict:
    """Which of the nine attributes a definition asks about and, given answers, which have any.
    {"total": 9, "asked": n, "answered": m | None, "items": [{code, title, asked, questions, answered}]}"""
    qs = questions(defn)
    items = []
    for code, title in ATTRIBUTES:
        mine = [q for q in qs if attribute_of(q) == code]
        item = {"code": code, "title": title, "asked": bool(mine), "questions": len([q for q in mine if not is_derived(q)])}
        if answers is not None:
            item["answered"] = any(is_answered(q, answers.get(q["code"])) for q in mine if not is_derived(q))
        items.append(item)
    return {"total": len(ATTRIBUTES), "asked": sum(1 for i in items if i["asked"]),
            "answered": sum(1 for i in items if i.get("answered")) if answers is not None else None, "items": items}


def derive(defn: dict, numbers: dict[str, float | None]) -> dict[str, float | None]:
    """Every worked-out figure, from canonical numbers by code (later rules may use earlier
    results). None where an input is missing or the divisor is zero."""
    have = dict(numbers)
    out: dict[str, float | None] = {}
    for q in questions(defn):
        rule = q.get("derived")
        if not rule:
            continue
        add, sub, per = rule.get("add") or [], rule.get("subtract") or [], rule.get("per")
        vals = [have.get(c) for c in (*add, *sub)]
        v: float | None = None
        if vals and all(x is not None for x in vals):
            v = sum(float(have[c]) for c in add) - sum(float(have[c]) for c in sub)
            if per:
                d = have.get(per)
                v = v / float(d) if d else None
            if v is not None:
                v = round(v * float(rule.get("scale") or 1), 6)
        out[q["code"]] = have[q["code"]] = v
    return out


def answered_yes(answer: str | None) -> bool | None:
    """True for Yes, False for No, None when unanswered or neither."""
    if not answer:
        return None
    a = answer.strip().lower()
    if a.startswith("yes"):
        return True
    if a.startswith("no"):
        return False
    return None


def visible(q: dict, answers: dict[str, dict]) -> bool:
    """Whether a question applies, given the answers so far (code -> {answer, numericValue})."""
    cond = q.get("showIf")
    if not cond:
        return True
    a = answers.get(cond["q"]) or {}
    if "eq" in cond:
        want = str(cond["eq"]).lower()
        if want in ("yes", "no"):
            return answered_yes(a.get("answer")) is (want == "yes")
        return (a.get("answer") or "").strip().lower() == want
    v = a.get("numericValue")
    if v is None:
        return False
    if "gt" in cond:
        return v > cond["gt"]
    if "lt" in cond:
        return v < cond["lt"]
    return True


def needs_evidence(q: dict, answer: str | None) -> bool:
    rule = q.get("evidence", "none")
    if rule == "required":
        return True
    yes = answered_yes(answer)
    return (rule == "if_yes" and yes is True) or (rule == "if_no" and yes is False)


def needs_detail(q: dict, answer: str | None) -> bool:
    rule, yes = q.get("detail", "none"), answered_yes(answer)
    return (rule == "if_yes" and yes is True) or (rule == "if_no" and yes is False)


def detail_of(answer: str | None) -> str:
    if not answer or SEP not in answer:
        return ""
    return answer.split(SEP, 1)[1].strip()


def to_canonical(q: dict, value: float, unit: str | None) -> float:
    """The value in the question's own unit. Raises DefinitionError for a unit it cannot take."""
    canon = q.get("unit")
    if q["kind"] != "number" or not unit or unit == canon:
        return float(value)
    f = UNITS.get(canon, {}).get(unit)
    if f is None or unit not in (q.get("units") or [canon]):
        raise DefinitionError(f"{unit} is not a unit this question accepts")
    return round(float(value) * f, 9)


def is_answered(q: dict, a: dict | None) -> bool:
    if not a:
        return False
    if q["kind"] in ("number", "percent"):
        return a.get("numericValue") is not None
    if q["kind"] == "file":
        return bool(a.get("evidenceId"))
    return bool((a.get("answer") or "").strip())


def problems(defn: dict, answers: dict[str, dict], evidence_ids: set[str]) -> list[dict]:
    """What stops a submission: missing required answers, explanations or evidence, and values
    outside their bounds. ``answers`` holds canonical values. Each problem names its question."""
    out: list[dict] = []
    for q in questions(defn):
        if not visible(q, answers):
            continue
        a = answers.get(q["code"])
        if not is_answered(q, a):
            if q.get("required"):
                out.append({"questionCode": q["code"], "problem": "missing"})
            continue
        v = a.get("numericValue")
        if q["kind"] in ("number", "percent") and v is not None:
            lo, hi = q.get("min"), q.get("max")
            if (lo is not None and v < lo) or (hi is not None and v > hi):
                out.append({"questionCode": q["code"], "problem": "range", "min": lo, "max": hi})
        if q["kind"] == "yesno" and answered_yes(a.get("answer")) is None:
            out.append({"questionCode": q["code"], "problem": "choose"})
        if q["kind"] == "yesno" and needs_detail(q, a.get("answer")) and not detail_of(a.get("answer")):
            out.append({"questionCode": q["code"], "problem": "detail"})
        if q["kind"] == "choice" and a.get("answer") not in (q.get("options") or []):
            out.append({"questionCode": q["code"], "problem": "choose"})
        if needs_evidence(q, a.get("answer")) and not (a.get("evidenceId") and a["evidenceId"] in evidence_ids):
            out.append({"questionCode": q["code"], "problem": "evidence"})
    return out


def completeness(defn: dict, answers: dict[str, dict]) -> tuple[int, int]:
    """(answered, asked) over required questions that apply."""
    asked = [q for q in questions(defn) if q.get("required") and visible(q, answers)]
    return sum(1 for q in asked if is_answered(q, answers.get(q["code"]))), len(asked)


# ── translations ────────────────────────────────────────────────────────────
def text_keys(defn: dict) -> dict[str, str]:
    """Every string a supplier reads, by translation key, in English."""
    out = {"title": defn.get("title", "")}
    if defn.get("intro"):
        out["intro"] = defn["intro"]
    for s in defn.get("sections", []):
        out[f"s.{s['code']}"] = s["title"]
        for q in s.get("questions", []):
            out[f"q.{q['code']}.text"] = q["text"]
            if q.get("help"):
                out[f"q.{q['code']}.help"] = q["help"]
            for i, o in enumerate(q.get("options") or []):
                out[f"q.{q['code']}.o{i}"] = o
    return out


def source_hash(english: str) -> str:
    return hashlib.sha256(english.encode()).hexdigest()[:16]


def localise(defn: dict, tr: dict[str, tuple[str, str, str]]) -> tuple[dict, dict]:
    """The definition in another language. ``tr`` maps key -> (text, status, sourceHash).
    A translation of different English, or none, falls back to English.
    Returns (definition, {key: "machine" | "reviewed" | "english"})."""
    d, how = copy.deepcopy(defn), {}

    def pick(key: str, english: str) -> str:
        t = tr.get(key)
        if t and t[2] == source_hash(english):
            how[key] = "reviewed" if t[1] == "REVIEWED" else "machine"
            return t[0]
        how[key] = "english"
        return english

    d["title"] = pick("title", d.get("title", ""))
    if d.get("intro"):
        d["intro"] = pick("intro", d["intro"])
    for s in d.get("sections", []):
        s["title"] = pick(f"s.{s['code']}", s["title"])
        for q in s.get("questions", []):
            q["text"] = pick(f"q.{q['code']}.text", q["text"])
            if q.get("help"):
                q["help"] = pick(f"q.{q['code']}.help", q["help"])
            if q.get("options"):
                # The stored answer stays the English option; labels are what the supplier reads.
                q["optionLabels"] = [pick(f"q.{q['code']}.o{i}", o) for i, o in enumerate(q["options"])]
    return d, how


def fingerprint(defn: dict) -> str:
    return hashlib.sha256(json.dumps(defn, sort_keys=True).encode()).hexdigest()[:16]
