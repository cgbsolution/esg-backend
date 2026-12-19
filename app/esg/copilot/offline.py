"""The Copilot without a network (provider "mock"): it picks tools by the words of the question
and writes its answer only from what they returned, citing each figure. It covers the suggested
questions and simple look-ups; anything else gets a plain "I can't answer that here"."""

from __future__ import annotations

import re

from ..ai.client import offline
from ..formatting import num

SITE = re.compile(r"\b([A-Z]{2,6}-[A-Z]{0,3}\d{1,3})\b")
MONTH = re.compile(r"(?i)\b(january|february|march|april|may|june|july|august|september|october|november|december)\b(?:\s+(\d{4}))?")
FY = re.compile(r"(?i)\bFY\s?\d{4}\s?[-–]\s?\d{2,4}\b")


def n(v, dp: int = 3) -> str:
    """Indian grouping, at most ``dp`` decimals, as the tools returned the figure."""
    return num(v, dp) if v is not None else "—"


def c(ref: str | None) -> str:
    return f" [{ref}]" if ref else ""


def many(k: int, one: str, more: str, ref: str | None) -> str:
    return f"{n(k, 0)} {one if k == 1 else more}{c(ref)}"


def _period(q: str) -> str | None:
    m = FY.search(q)
    if m:
        return m.group(0)
    m = MONTH.search(q)
    if m:
        return f"{m.group(1)} {m.group(2)}" if m.group(2) else m.group(1)
    return None


async def _why_scope2(q: str, call) -> str:
    site = (SITE.search(q) or [None])[0] if SITE.search(q) else None
    period = _period(q)
    kpi = "scope 2 market" if "market" in q.lower() else "scope 2"
    m = await call("get_metric", {"metric": kpi, "site": site, "period": period})
    if m.get("error"):
        return m["error"]
    cur, prev = m["current"], m.get("previous")
    where = m["site"] if site else "the company"
    lines = [f"{cur['label'].split(',')[0]} at {where} was {n(cur['value'])} {cur['unit']}{c(cur['cite'])} in {m['period']}."]
    if prev and prev.get("value") is not None:
        verb = "up" if (prev.get("change") or 0) > 0 else "down"
        lines[0] = lines[0][:-1] + (f", {verb} {n(abs(prev['change']))} {cur['unit']}{c(prev.get('changeCite'))} "
                                    f"({n(abs(prev.get('changePct') or 0), 1)}%{c(prev.get('changePctCite'))}) from "
                                    f"{n(prev['value'])} {cur['unit']}{c(prev['cite'])} the month before.")
    d = await call("get_decomposition", {"kpi": kpi, "period": period, "site": site})
    if not d.get("error"):
        dr, ef = d["drivers"], d["effects"]
        parts = sorted(ef.items(), key=lambda kv: -abs(kv[1]["value"]))
        lead = parts[0][0]
        lines.append(
            f"Most of the change comes from {dr[lead]['label'].lower()}: its effect is {n(ef[lead]['value'])} tCO2e{c(ef[lead]['cite'])}.")
        e, s, f = dr["electricity"], dr["share"], dr["factor"]
        lines.append(
            f"Electricity used went from {n(e['before'], 1)} kWh{c(e['beforeCite'])} to {n(e['after'], 1)} kWh{c(e['afterCite'])}; "
            f"the share counted in Scope 2 from {n(s['before'], 2)}%{c(s['beforeCite'])} to {n(s['after'], 2)}%{c(s['afterCite'])}; "
            f"the grid factor from {n(f['before'], 4)}{c(f['beforeCite'])} to {n(f['after'], 4)} kgCO2e/kWh{c(f['afterCite'])}.")
        other = [k for k, _ in parts[1:]]
        lines.append("The other effects: " + "; ".join(f"{dr[k]['label'].lower()} {n(ef[k]['value'])} tCO2e{c(ef[k]['cite'])}" for k in other) + ".")
    lin = await call("get_lineage", {"result_id": cur["resultId"]})
    if not lin.get("error"):
        recs = lin["records"]
        run = lin["run"]
        lines.append(f"The {m['period']} figure comes from calculation run {run['outputsHash'][:12]}{c(run['cite'])} and "
                     f"{'one record' if len(recs) == 1 else 'these records'}: "
                     + "; ".join(f"{r['metric']} {n(r['value'], 1)} {r['unit']}{c(r['cite'])}" for r in recs[:4]) + ".")
    return " ".join(lines[:1]) + ("\n\n" + "\n".join(f"- {x}" for x in lines[1:]) if len(lines) > 1 else "")


async def _spend_based(q: str, call) -> str:
    s = await call("get_supplier_status", {"id": "all"})
    if s.get("error"):
        return s["error"]
    if not s["spendBased"]:
        return f"Every partner of {s['fy']} has a supplier figure or factor{c(s['spendBasedCite'])}."
    head = (f"In {s['fy']}, {s['spendBased']}{c(s['spendBasedCite'])} of {s['partners']}{c(s['partnersCite'])} value-chain partners "
            "are still on spend-based factors: they have neither an approved supplier-specific factor nor an accepted supplier total.")
    items = "\n".join(f"- {r['code']} {r['name']} ({r['category'].replace('_', ' ').lower()})" for r in s["items"][:15])
    more = "" if len(s["items"]) <= 15 else "\n- and others: see Scope 3."
    return f"{head}\n\n{items}{more}\n\nA supplier campaign asks them for their own figures."


async def _blocking_close(q: str, call) -> str:
    m = MONTH.search(q)
    month = (f"{m.group(1)} {m.group(2)}" if m.group(2) else m.group(1)) if m else None
    out = await call("list_anomalies", {"filters": {"month": month, "site": None, "severity": "BLOCK"}})
    if out.get("error"):
        return out["error"]
    cl = out.get("close")
    if not cl:
        return "Name the month to look at, as in: What is blocking the close of the month now in review?"
    if cl["periodStatus"] in ("LOCKED", "RESTATED"):
        return f"{cl['month']} is already locked; nothing is blocking it."
    lines = [f"{cl['month']} has {many(cl['openBlockers'], 'open blocker', 'open blockers', cl['blockersCite'])}. "
             f"Of its entries, {n(cl['completenessPct'], 0)}% are approved{c(cl['completenessCite'])}."]
    if cl["sites"]:
        lines.append("Sites still holding it up:\n" + "\n".join(
            f"- {s['site']}: {many(s['blockers'], 'blocker', 'blockers', s['cite'])}, "
            f"{many(s['openEntries'], 'entry', 'entries', None)} not yet approved{c(s['openCite'])}"
            for s in cl["sites"][:8]))
    an = out.get("anomalies") or {}
    if an.get("items"):
        lines.append("Blocking flags on entries:\n" + "\n".join(
            f"- {a['site']}, {a['metricName']}: {a['explanation']}" + (f" Entered: {n(a['observed'], 2)}{c(a['cite'])}." if a.get("cite") else "")
            for a in an["items"][:6]))
    lines.append("Clear them in the Review queue; the month can be locked once nothing blocks it and every entry is approved.")
    return "\n\n".join(lines)


async def _p6_energy(q: str, call) -> str:
    found = await call("search_disclosures", {"text": "P6 energy"})
    # approved data: the latest year whose months are all locked, unless the question names one
    first = await call("get_metric", {"metric": "ENERGY_TOTAL_GJ", "site": None, "period": _period(q) or "locked"})
    if first.get("error") or first["current"]["value"] is None:
        return "No issued energy figure was found for a locked year, so there is nothing approved to draft from."
    got = {"ENERGY_TOTAL_GJ": first}
    for code in ("ENERGY_RENEWABLE_GJ", "ENERGY_RENEWABLE_PCT", "ENERGY_INTENSITY_REV"):
        r = await call("get_metric", {"metric": code, "site": None, "period": first["fy"]})
        if not r.get("error") and r["current"]["value"] is not None:
            got[code] = r
    e = got["ENERGY_TOTAL_GJ"]
    fy = e["fy"]
    t = [f"Draft for the reporting team to check — BRSR Principle 6, energy ({fy}).",
         f"In {fy} the company used {n(e['current']['value'], 1)} GJ of energy{c(e['current']['cite'])}."]
    prev = e.get("previous")
    if prev and prev.get("value") is not None:
        t[-1] = t[-1][:-1] + (f", against {n(prev['value'], 1)} GJ{c(prev['cite'])} the year before "
                              f"({'+' if prev['change'] > 0 else '−'}{n(abs(prev['changePct']), 1)}%{c(prev.get('changePctCite'))}).")
    if "ENERGY_RENEWABLE_GJ" in got:
        r = got["ENERGY_RENEWABLE_GJ"]["current"]
        pct = got.get("ENERGY_RENEWABLE_PCT", {}).get("current")
        t.append(f"Renewable sources — rooftop solar and power bought under PPAs — supplied {n(r['value'], 1)} GJ{c(r['cite'])}"
                 + (f", {n(pct['value'], 1)}%{c(pct['cite'])} of the total." if pct else "."))
    if "ENERGY_INTENSITY_REV" in got:
        i = got["ENERGY_INTENSITY_REV"]["current"]
        t.append(f"Energy intensity was {n(i['value'], 2)} GJ per ₹ crore of turnover{c(i['cite'])}.")
    ds = [d for d in found.get("disclosures", []) if d["framework"] == "BRSR" and "energy" in d["title"].lower()][:3]
    if ds:
        t.append("This answers " + ", ".join(f"{d['code']} ({d['title']})" for d in ds) + ".")
    return "\n\n".join(t)


async def _lookup(q: str, call) -> str:
    site = SITE.search(q).group(1) if SITE.search(q) else None
    words = q.lower()
    for key in ("scope 1", "scope 2", "scope 3", "energy", "water", "waste", "renewable", "ltifr", "revenue"):
        if key in words:
            m = await call("get_metric", {"metric": key, "site": site, "period": _period(q)})
            if m.get("error"):
                return m["error"]
            cur = m["current"]
            if cur["value"] is None:
                return f"{cur['label']} has no figure: {cur.get('note') or 'it could not be computed'}."
            s = f"{cur['label']}: {n(cur['value'])} {cur['unit']}{c(cur['cite'])}."
            prev = m.get("previous")
            if prev and prev.get("value") is not None:
                s += f" The period before: {n(prev['value'])} {cur['unit']}{c(prev['cite'])}."
            return s
    if "mission" in words:
        mm = re.search(r"\bM\d+\b", q)
        out = await call("get_mission_status", {"id": mm.group(0) if mm else "all"})
        if out.get("error"):
            return out["error"]
        return "\n".join(f"- {x['code']} {x['name']}: {x['rag'].replace('_', ' ').lower()}"
                         + (f", {n(x['progressPct'], 1)}%{c(x['progressCite'])} of the way" if x.get("progressCite") else "")
                         for x in out["missions"])
    return ("Offline, I can answer questions like the suggested ones: a figure for a site and month, why Scope 2 moved, what "
            "blocks a month's close, which suppliers are on spend-based factors, mission progress, or a draft energy narrative.")


@offline("copilot.answer")
async def answer(ctx: dict) -> dict:
    q, call = ctx["question"], ctx["call"]
    low = q.lower()
    if "scope 2" in low and any(w in low for w in ("why", "rise", "rose", "increase", "went up", "fall", "fell", "drop")):
        text = await _why_scope2(q, call)
    elif "spend" in low and "supplier" in low:
        text = await _spend_based(q, call)
    elif "close" in low and any(w in low for w in ("block", "holding", "stop")):
        text = await _blocking_close(q, call)
    elif "narrative" in low or ("draft" in low and ("p6" in low or "energy" in low)):
        text = await _p6_energy(q, call)
    else:
        text = await _lookup(q, call)
    return {"text": text}
