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
      "brsr": "Value chain, Core: Scope 1+2"   # where the answer is used (shown to reviewers)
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
}

CODE = "BRSR_CORE_LITE_APPAREL"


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

BUILT_IN = {(CODE, 1): V1, (CODE, 2): V2}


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
            order.append(c)
    return errs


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
