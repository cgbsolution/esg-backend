"""Supplier portal (WS7) without a database: questionnaire definitions, conditional
questions, units, what blocks a submission, translations, the checks on answers,
the data-quality score, when reminders go, the emails and the stop-reminders link."""

from __future__ import annotations

import copy
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from app.esg.suppliers import auth
from app.esg.suppliers import checks as C
from app.esg.suppliers import service as S
from app.esg.suppliers import templates as T
from app.esg.suppliers.glossary import DRAFTS
from app.esg.suppliers.translate import offline_translate


# ── definitions ─────────────────────────────────────────────────────────────
def test_built_in_versions_are_valid():
    assert T.validate(T.V1) == [] and T.validate(T.V2) == []
    v1 = {q["code"] for q in T.questions(T.V1)}
    assert v1 == {"S1S2_TCO2E", "ENERGY_GJ", "RENEWABLE_PCT", "WATER_KL", "WASTE_T", "WASTEWATER_COMPLIANT", "MRSL_CONFORMANCE", "LTIFR",
                  "WOMEN_PCT"}, "version 1 must keep the codes answered before the portal"
    assert v1 <= {q["code"] for q in T.questions(T.V2)}


@pytest.mark.parametrize("break_it, says", [
    (lambda d: d["sections"][0]["questions"].append(copy.deepcopy(d["sections"][0]["questions"][0])), "twice"),
    (lambda d: d["sections"][0]["questions"][0].update(kind="slider"), "kind"),
    (lambda d: d["sections"][2]["questions"][1].update(showIf={"q": "NOPE", "eq": "yes"}), "NOPE"),
    (lambda d: d["sections"][0]["questions"][0].update(evidence="always"), "evidence"),
    (lambda d: d["sections"][0]["questions"][0].update(units=["tCO2e", "lbCO2e"]), "lbCO2e"),
    (lambda d: d["sections"][3]["questions"][5].update(options=[]), "option"),
])
def test_validate_names_the_problem(break_it, says):
    d = copy.deepcopy(T.V2)
    break_it(d)
    errs = T.validate(d)
    assert errs and any(says.lower() in e.lower() for e in errs), errs


def test_question_shown_only_when_it_applies():
    ww = T.by_code(T.V2)["WASTEWATER_COMPLIANT"]
    assert T.visible(ww, {"HAS_ETP": {"answer": "Yes"}})
    assert not T.visible(ww, {"HAS_ETP": {"answer": "No"}})
    assert not T.visible(ww, {})
    # a hidden required question does not block submission
    probs = T.problems(T.V2, {"HAS_ETP": {"answer": "No"}}, set())
    assert "WASTEWATER_COMPLIANT" not in {p["questionCode"] for p in probs}


def test_units_convert_to_the_question_unit():
    q = T.by_code(T.V2)
    assert T.to_canonical(q["S1S2_TCO2E"], 1_234_500, "kgCO2e") == pytest.approx(1234.5)
    assert T.to_canonical(q["ENERGY_GJ"], 100, "MWh") == pytest.approx(360)
    assert T.to_canonical(q["WATER_KL"], 2, "ML") == pytest.approx(2000)
    assert T.to_canonical(q["WASTE_T"], 500, "kg") == pytest.approx(0.5)
    assert T.to_canonical(q["WATER_KL"], 50, None) == 50
    with pytest.raises(T.DefinitionError):
        T.to_canonical(q["S1S2_TCO2E"], 1, "kWh")


def test_what_blocks_submission():
    ans = {"S1S2_TCO2E": {"numericValue": 10.0}, "S1S2_VERIFIED": {"answer": "Yes"}, "RENEWABLE_PCT": {"numericValue": 140.0},
           "HAS_ETP": {"answer": "Yes"}, "WASTEWATER_COMPLIANT": {"answer": "No"}}
    kinds = {(p["questionCode"], p["problem"]) for p in T.problems(T.V2, ans, set())}
    assert ("S1S2_TCO2E", "evidence") in kinds  # evidence required
    assert ("S1S2_VERIFIED", "evidence") in kinds  # a Yes needs the statement
    assert ("RENEWABLE_PCT", "range") in kinds
    assert ("WASTEWATER_COMPLIANT", "detail") in kinds  # a No needs an explanation
    assert ("WATER_KL", "missing") in kinds
    ans["WASTEWATER_COMPLIANT"] = {"answer": f"No{T.SEP}one COD exceedance, corrective action under way"}
    assert ("WASTEWATER_COMPLIANT", "detail") not in {(p["questionCode"], p["problem"]) for p in T.problems(T.V2, ans, set())}


def test_translation_falls_back_to_english_when_the_english_changed():
    tr = {"q.WATER_KL.text": ("ಒಟ್ಟು ನೀರು ಪಡೆಯುವಿಕೆ", "MACHINE_DRAFT", T.source_hash("Total water withdrawal")),
          "q.LTIFR.text": ("old", "REVIEWED", T.source_hash("something the question used to say")),
          "q.SOCIAL_AUDIT.o4": ("ಇತರೆ", "REVIEWED", T.source_hash("Other"))}
    d, how = T.localise(T.V2, tr)
    q = T.by_code(d)
    assert q["WATER_KL"]["text"] == "ಒಟ್ಟು ನೀರು ಪಡೆಯುವಿಕೆ" and how["q.WATER_KL.text"] == "machine"
    assert q["LTIFR"]["text"] == T.by_code(T.V2)["LTIFR"]["text"] and how["q.LTIFR.text"] == "english"
    assert q["SOCIAL_AUDIT"]["optionLabels"][4] == "ಇತರೆ" and q["SOCIAL_AUDIT"]["options"][4] == "Other"
    assert T.by_code(T.V2)["WATER_KL"]["text"] == "Total water withdrawal", "the stored definition is not changed"


def test_offline_drafts_cover_every_built_in_string():
    keys = T.text_keys(T.V2)
    for loc in ("hi", "kn", "ta"):
        got = {i["key"] for i in offline_translate({"locale": loc, "items": keys})["items"]}
        assert got == set(keys), set(keys) - got
    assert all(set(v) == {"hi", "kn", "ta"} for v in DRAFTS.values())


# ── checks ──────────────────────────────────────────────────────────────────
def ctx(**kw) -> C.Context:
    return C.Context(defn=T.V2, **kw)


def rules(found) -> set[tuple[str, str]]:
    return {(f.code, f.rule) for f in found}


def test_kg_entered_as_tonnes_is_caught_with_a_suggestion():
    found = C.evaluate({"S1S2_TCO2E": C.Answer("S1S2_TCO2E", 1_250_000.0)},
                       ctx(last_year={"S1S2_TCO2E": C.Answer("S1S2_TCO2E", 1300.0)}))
    f = next(f for f in found if f.rule == "ORDER_OF_MAGNITUDE")
    assert f.severity == C.BLOCK and f.suggestion["value"] == pytest.approx(1250) and "kg" in f.suggestion["why"]
    assert "12,50,000" in f.explanation, "Indian grouping"


def test_zero_after_history_negative_and_bounds():
    last = {"WATER_KL": C.Answer("WATER_KL", 50000.0)}
    assert ("WATER_KL", "ZERO_WHERE_HISTORY") in rules(C.evaluate({"WATER_KL": C.Answer("WATER_KL", 0.0)}, ctx(last_year=last)))
    assert ("WATER_KL", "NEGATIVE") in rules(C.evaluate({"WATER_KL": C.Answer("WATER_KL", -5.0)}, ctx()))
    assert ("WOMEN_PCT", "PHYSICAL_BOUND") in rules(C.evaluate({"WOMEN_PCT": C.Answer("WOMEN_PCT", 120.0)}, ctx()))


def test_year_on_year_threshold_comes_from_the_company_setting():
    a = {"WATER_KL": C.Answer("WATER_KL", 70000.0)}
    last = {"WATER_KL": C.Answer("WATER_KL", 50000.0)}  # +40 %
    assert ("WATER_KL", "YOY_CHANGE") in rules(C.evaluate(a, ctx(last_year=last)))
    assert ("WATER_KL", "YOY_CHANGE") not in rules(C.evaluate(a, ctx(last_year=last, thresholds={"YOY_CHANGE": 50.0})))


def test_peer_outlier_needs_enough_peers():
    peers = {"WATER_KL": [40000.0, 52000.0, 61000.0, 47000.0, 55000.0]}
    a = {"WATER_KL": C.Answer("WATER_KL", 9_000_000.0)}
    assert ("WATER_KL", "PEER_OUTLIER") in rules(C.evaluate(a, ctx(peers=peers)))
    assert ("WATER_KL", "PEER_OUTLIER") not in rules(C.evaluate(a, ctx(peers={"WATER_KL": peers["WATER_KL"][:4]})))


def test_audit_contradiction_and_duplicate_evidence():
    ncs = [{"area": "Wastewater", "result": "NC", "note": "COD above the consent limit."}]
    a = {"HAS_ETP": C.Answer("HAS_ETP", text="Yes"), "WASTEWATER_COMPLIANT": C.Answer("WASTEWATER_COMPLIANT", text="Yes", evidence_sha="abc")}
    found = C.evaluate(a, ctx(audit_ncs=ncs, audit_ref="SA-102", audit_date="03-Nov-2025", shared_evidence={"abc": "a site entry"}))
    assert {("WASTEWATER_COMPLIANT", "AUDIT_CONTRADICTION"), ("WASTEWATER_COMPLIANT", "DUPLICATE_EVIDENCE")} <= rules(found)
    assert "SA-102" in next(f for f in found if f.rule == "AUDIT_CONTRADICTION").explanation
    # a No agrees with the audit
    a["WASTEWATER_COMPLIANT"] = C.Answer("WASTEWATER_COMPLIANT", text=f"No{T.SEP}COD exceedance")
    assert ("WASTEWATER_COMPLIANT", "AUDIT_CONTRADICTION") not in rules(C.evaluate(a, ctx(audit_ncs=ncs)))
    assert C.worst(found) == C.BLOCK


def test_data_quality_score():
    full = {q["code"]: {"numericValue": 1.0, "answer": "Yes" if q["kind"] == "yesno" else ("SA8000" if q["kind"] == "choice" else None),
                        "evidenceId": "e"} for q in T.questions(T.V1)}
    best = C.dqi(T.V1, full, accepted=True, verified=True, evidence_share=1.0)
    assert best["score"] == 1.0 and best["completenessPct"] == 100.0
    worst = C.dqi(T.V1, {}, accepted=False, verified=False, evidence_share=0.0)
    assert worst["parts"]["completeness"] == 5 and worst["parts"]["reliability"] == 4 and worst["score"] > best["score"]


# ── reminders ───────────────────────────────────────────────────────────────
def test_reminder_days_and_weekly_overdue():
    cam = SimpleNamespace(reminderDaysJson=[14, 7, 2], overdueEveryDays=7)
    due = date(2027, 1, 31)
    last, sent = due - timedelta(days=20), {}  # invited 20 days before; the job runs every day
    for d in range(-19, 30):
        v = S.reminder_due(cam, due, due + timedelta(days=d), last)
        if v:
            sent[d], last = v, due + timedelta(days=d)
    assert [d for d, v in sent.items() if v[0] == "reminder"] == [-14, -7, -2]
    assert [d for d, v in sent.items() if v[0] == "overdue"] == [1, 8, 15, 22, 29]
    assert 0 not in sent, "nothing on the due date itself"
    assert S.reminder_due(SimpleNamespace(reminderDaysJson=[5], overdueEveryDays=3), due, due + timedelta(days=4),
                          due - timedelta(days=5)) == ("overdue", 4)


# ── emails ──────────────────────────────────────────────────────────────────
def test_emails_in_each_language_carry_the_stop_link():
    for loc in ("en", "hi", "kn", "ta"):
        subject, body = S.render("reminder", loc, company="KTW", partner="P Ltd", fy="FY 2025-26", due="31-Jul-2026", days=7,
                                 link="https://x/l", optout="https://x/stop")
        assert "KTW" in subject and "https://x/l" in body and "https://x/stop" in body
    assert S.render("invite", "xx", company="C", partner="P", fy="F", due="D", link="L", optout="O")[0].startswith("C asks")
    _, body = S.render("sign_in", "kn", company="KTW", link="https://x/l")
    assert "https://x/l" in body and "{" not in body


def test_stop_link_signature(monkeypatch):
    sig = auth.optout_sig("contact-1")
    assert auth.optout_ok("contact-1", sig)
    assert not auth.optout_ok("contact-2", sig) and not auth.optout_ok("contact-1", "") and not auth.optout_ok("contact-1", sig[:-1] + "A")
    assert auth.mask_mobile("+919000000001") == "•" * 9 + "0001"
