"""The Copilot's tools (WS8C). Each one only reads, sees only what the person asking may see, and
registers every figure it returns as a fact with a citation (see facts.py).

* Issued figures come from the latest FINAL or RESTATEMENT run of their year, named by the run's
  outputs hash; each links to its lineage page.
* An assessor (ESG.ASSURE without ESG.READ) sees locked months only, and only figures and
  disclosures: no anomalies, missions or suppliers.
* Sites a person may not see are refused, not skipped silently.
"""

from __future__ import annotations

import calendar
import re
from datetime import date

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import models as M
from ..access import EsgCtx
from ..ai.client import Tool
from ..ai.prompts import nullable, obj
from ..analytics.lmdi import decompose
from ..catalog import METRIC_BY_CODE, RESULTS
from ..common import site_map
from ..frameworks import runs_for_fys
from ..models_quality import AN_OPEN, EsgEntryAnomaly
from ..quality.service import BLOCK, BLOCKING_STATES
from .facts import Facts

MONTH_NAMES = {name.lower(): i for i, name in enumerate(calendar.month_name) if name}
MONTH_NAMES.update({name.lower(): i for i, name in enumerate(calendar.month_abbr) if name})
ALIASES = [
    (("scope 2", "market"), "GHG_S2_MB_TCO2E"), (("scope 2", "location"), "GHG_S2_LB_TCO2E"), (("scope 1+2",), "GHG_S12_LB_TCO2E"),
    (("scope 1 and 2",), "GHG_S12_LB_TCO2E"), (("scope 2",), "GHG_S2_LB_TCO2E"), (("scope 1",), "GHG_S1_TCO2E"),
    (("scope 3",), "GHG_S3_TOTAL"), (("renewable", "share"), "ENERGY_RENEWABLE_PCT"), (("renewable",), "ENERGY_RENEWABLE_GJ"),
    (("energy", "intensity"), "ENERGY_INTENSITY_REV"), (("energy",), "ENERGY_TOTAL_GJ"), (("emission", "intensity"), "GHG_INTENSITY_REV"),
    (("water",), "WATER_CONSUMPTION_KL"), (("waste",), "WASTE_TOTAL_T"), (("ltifr",), "LTIFR"), (("revenue",), "REVENUE_INR"),
]
S2 = {"GHG_S2_LB_TCO2E": ("ELEC_GRID_KWH", "ELEC_PPA_KWH"), "GHG_S2_MB_TCO2E": ("ELEC_GRID_KWH",)}
ELEC = ("ELEC_GRID_KWH", "ELEC_PPA_KWH", "ELEC_SOLAR_KWH")


def fy_of(d: date, start_month: int = 4) -> str:
    y = d.year if d.month >= start_month else d.year - 1
    return f"FY {y}-{str(y + 1)[2:]}"


def mlabel(d: date) -> str:
    return f"{calendar.month_name[d.month]} {d.year}"


def _prev_month(d: date) -> date:
    return date(d.year - 1, 12, 1) if d.month == 1 else date(d.year, d.month - 1, 1)


def _prev_fy(fy: str) -> str:
    y = int(fy.split()[1][:4]) - 1
    return f"FY {y}-{str(y + 1)[2:]}"


class Toolbox:
    def __init__(self, db: AsyncSession, ctx: EsgCtx, facts: Facts):
        self.db, self.ctx, self.facts = db, ctx, facts
        self.assessor = ctx.has("ESG.ASSURE") and not ctx.has("ESG.READ")
        self._sites: dict | None = None
        self._periods: list[M.EsgReportingPeriod] | None = None

    # ── lookups ─────────────────────────────────────────────────────────────
    async def sites(self) -> dict:
        if self._sites is None:
            self._sites = await site_map(self.db, self.ctx.partition)
        return self._sites

    async def periods(self) -> list[M.EsgReportingPeriod]:
        if self._periods is None:
            self._periods = list((await self.db.execute(select(M.EsgReportingPeriod).where(
                M.EsgReportingPeriod.partition == self.ctx.partition).order_by(M.EsgReportingPeriod.periodMonth))).scalars())
        return self._periods

    async def locked(self, fy: str, month: date | None) -> bool:
        ps = await self.periods()
        done = (M.PERIOD_LOCKED, M.PERIOD_RESTATED)
        if month is not None:
            return any(p.periodMonth == month and p.status in done for p in ps)
        mine = [p for p in ps if p.fy == fy]
        return len(mine) == 12 and all(p.status in done for p in mine)

    async def site(self, s: str | None) -> tuple[str | None, str | None, str | None]:
        """(plantId, code, error). Nothing, 'company' or 'all' means the whole company."""
        if not s or s.strip().lower() in ("company", "all", "entity", "total", "group"):
            return None, None, None
        key = s.strip().lower()
        for pid, x in (await self.sites()).items():
            if key in (x["code"].lower(), x["name"].lower()) or key == x["code"].lower().split("-")[-1]:
                if not self.ctx.can_see_site(pid):
                    return None, None, f"You cannot see site {x['code']}."
                return pid, x["code"], None
        return None, None, f"There is no site called {s}."

    @staticmethod
    def metric(m: str | None) -> str | None:
        if not m:
            return None
        if m.upper() in RESULTS:
            return m.upper()
        low = m.lower()
        for words, code in ALIASES:
            if all(w in low for w in words):
                return code
        for code, spec in RESULTS.items():
            if low in spec[0].lower():
                return code
        return None

    async def period(self, p: str | None, code: str, plant: str | None) -> tuple[str, date | None, str | None]:
        """(fy, month or None, error). Accepts FY 2025-26, 2025-04, April 2025, April (the latest April with figures)."""
        s = (p or "").strip()
        if not s or s.lower() in ("latest", "last year", "this year", "locked", "approved"):
            # the latest year whose months are all locked, then the latest complete year, then any
            ps = await self.periods()
            fys = sorted({x.fy for x in ps})
            done = [f for f in fys if await self.locked(f, None)]
            full = [f for f in fys if sum(1 for x in ps if x.fy == f) == 12]
            order = list(reversed(done)) + [f for f in reversed(full) if f not in done] + [f for f in reversed(fys) if f not in full]
            for fy in order:
                r, _ = await self.result(code, plant, None, fy)
                if r is not None and r.computable is not False and (not self.assessor or await self.locked(fy, None)):
                    return fy, None, None
            return "", None, "No issued figure was found."
        m = re.match(r"(?i)^FY\s?(\d{4})\s?[-–]\s?(\d{2,4})$", s)
        if m:
            return f"FY {m.group(1)}-{m.group(2)[-2:]}", None, None
        m = re.match(r"^(\d{4})-(\d{2})", s)
        if m:
            d = date(int(m.group(1)), int(m.group(2)), 1)
            return fy_of(d, self.ctx.setting.fyStartMonth or 4), d, None
        m = re.match(r"(?i)^([a-z]+)\.?\s*(\d{4})?$", s)
        if m and m.group(1).lower() in MONTH_NAMES:
            n = MONTH_NAMES[m.group(1).lower()]
            if m.group(2):
                d = date(int(m.group(2)), n, 1)
                return fy_of(d, self.ctx.setting.fyStartMonth or 4), d, None
            for per in reversed(await self.periods()):
                if per.periodMonth.month != n:
                    continue
                r, _ = await self.result(code, plant, per.periodMonth, per.fy)
                if r is not None and r.computable is not False and (r.inputRecordIds or []) and \
                        (not self.assessor or await self.locked(per.fy, per.periodMonth)):
                    return per.fy, per.periodMonth, None
            return "", None, f"No issued {calendar.month_name[n]} figure was found."
        return "", None, f"I could not read the period '{p}'. Use FY 2025-26, 2025-04 or April 2025."

    async def result(self, code: str, plant: str | None, month: date | None, fy: str) -> tuple[M.EsgCalcResult | None, M.EsgCalculationRun | None]:
        rid = (await runs_for_fys(self.db, self.ctx.partition, [fy])).get(fy)
        if rid is None:
            return None, None
        R = M.EsgCalcResult
        q = select(R).where(R.runId == rid, R.fy == fy, R.resultCode == code,
                            R.plantId.is_(None) if plant is None else R.plantId == plant,
                            R.periodMonth.is_(None) if month is None else R.periodMonth == month)
        row = (await self.db.execute(q)).scalars().first()
        return row, (await self.db.get(M.EsgCalculationRun, rid) if row is not None else None)

    def label(self, code: str, site_code: str | None, month: date | None, fy: str) -> str:
        return f"{RESULTS.get(code, (code,))[0]}, {site_code or 'company'}, {mlabel(month) if month else fy}"

    def cite_result(self, r: M.EsgCalcResult, run: M.EsgCalculationRun, label: str) -> dict:
        value = r.value if r.computable is not False else None
        ref = self.facts.add(label, value, r.unit, f"/lineage/{r.id}", "result", resultId=r.id, runId=run.id,
                             runHash=run.outputsHash, runKind=run.kind) if value is not None else None
        return {"label": label, "value": value, "unit": r.unit, "cite": ref, "resultId": r.id,
                "computable": r.computable is not False, "note": r.note}

    # ── tools ───────────────────────────────────────────────────────────────
    async def get_metric(self, a: dict) -> dict:
        code = self.metric(a.get("metric"))
        if code is None:
            return {"error": f"Unknown metric '{a.get('metric')}'. Use a result code such as GHG_S2_LB_TCO2E or words like 'scope 2'."}
        plant, scode, err = await self.site(a.get("site"))
        if err:
            return {"error": err}
        fy, month, err = await self.period(a.get("period"), code, plant)
        if err:
            return {"error": err}
        if self.assessor and not await self.locked(fy, month):
            return {"error": "Only locked periods are open to assessors."}
        r, run = await self.result(code, plant, month, fy)
        if r is None:
            return {"error": f"No issued figure for {self.label(code, scode, month, fy)}."}
        out = {"metric": code, "site": scode or "company", "period": mlabel(month) if month else fy, "fy": fy,
               "current": self.cite_result(r, run, self.label(code, scode, month, fy)),
               "run": {"id": run.id, "kind": run.kind, "outputsHash": run.outputsHash,
                       "cite": self.facts.add(f"Calculation run of {fy} ({run.kind.lower()})", run.outputsHash, None, "/calculations", "run",
                                              runId=run.id)}}
        compare = [("previous", _prev_month(month), fy_of(_prev_month(month), self.ctx.setting.fyStartMonth or 4))] if month else \
                  [("previous", None, _prev_fy(fy))]
        if month:
            ly = date(month.year - 1, month.month, 1)
            compare.append(("sameMonthLastYear", ly, fy_of(ly, self.ctx.setting.fyStartMonth or 4)))
        cur = out["current"]["value"]
        for key, m2, fy2 in compare:
            if self.assessor and not await self.locked(fy2, m2):
                continue
            r2, run2 = await self.result(code, plant, m2, fy2)
            if r2 is None:
                continue
            c = self.cite_result(r2, run2, self.label(code, scode, m2, fy2))
            if cur is not None and c["value"] is not None:
                diff = round(cur - c["value"], 6)
                c["change"] = diff
                c["changeCite"] = self.facts.add(f"Change from {mlabel(m2) if m2 else fy2}", diff, r.unit, f"/lineage/{r.id}", "derived")
                if c["value"]:
                    pct = round(diff * 100 / abs(c["value"]), 1)
                    c["changePct"] = pct
                    c["changePctCite"] = self.facts.add(f"Change from {mlabel(m2) if m2 else fy2}, per cent", pct, "%", f"/lineage/{r.id}", "derived")
            out[key] = c
        return out

    async def get_lineage(self, a: dict) -> dict:
        rid = (a.get("result_id") or "").strip()
        r = await self.db.get(M.EsgCalcResult, rid) if rid else None
        run = await self.db.get(M.EsgCalculationRun, r.runId) if r else None
        if r is None or run is None or run.partition != self.ctx.partition or (r.plantId and not self.ctx.can_see_site(r.plantId)):
            return {"error": "No such result."}
        if self.assessor and not await self.locked(r.fy, r.periodMonth):
            return {"error": "Only locked periods are open to assessors."}
        sites = await self.sites()
        scode = sites.get(r.plantId, {}).get("code") if r.plantId else None
        out = {"result": self.cite_result(r, run, self.label(r.resultCode, scode, r.periodMonth, r.fy)), "formula": r.formula,
               "run": {"id": run.id, "kind": run.kind, "createdAt": run.createdAt.isoformat(), "outputsHash": run.outputsHash,
                       "inputsHash": run.inputsHash,
                       "cite": self.facts.add(f"Calculation run of {r.fy} ({run.kind.lower()})", run.outputsHash, None, "/calculations", "run",
                                              runId=run.id)}}
        ids = list(r.inputRecordIds or [])
        A = M.EsgActivityRecord
        recs = (await self.db.execute(select(A).where(A.partition == self.ctx.partition, A.id.in_(ids[:200] or ["-"]))
                                      .order_by(A.periodMonth, A.metricCode))).scalars().all()
        out["recordCount"] = len(ids)
        self.facts.note(len(ids))
        out["records"] = []
        for x in recs[:25]:
            site = sites.get(x.plantId, {}).get("code")
            lab = f"{x.metricCode}, {site}, {mlabel(x.periodMonth)}"
            out["records"].append({"id": x.id, "metric": x.metricCode, "site": site, "month": x.periodMonth.isoformat(),
                                   "value": x.normalisedValue, "unit": x.normalisedUnit, "status": x.status, "source": x.sourceType,
                                   "cite": self.facts.add(lab, x.normalisedValue, x.normalisedUnit, f"/records/{x.id}", "record", recordId=x.id)})
        F = M.EmissionFactor
        out["factors"] = []
        for f in (await self.db.execute(select(F).where(F.id.in_(list(r.factorIds or []) or ["-"])))).scalars():
            out["factors"].append({"code": f.factorCode, "value": f.value, "unit": f.unit, "source": f.citation,
                                   "cite": self.facts.add(f"Factor {f.factorCode}", f.value, f.unit, "/factors", "factor", factorId=f.id)})
        return out

    async def get_decomposition(self, a: dict) -> dict:
        """Scope 2 split into electricity used, the share bought from the grid, and the grid factor."""
        code = self.metric(a.get("kpi")) or "GHG_S2_LB_TCO2E"
        if code not in S2:
            return {"error": "Decomposition is available for Scope 2 (location- or market-based) so far.", "supported": False}
        plant, scode, err = await self.site(a.get("site"))
        if err:
            return {"error": err}
        fy, month, err = await self.period(a.get("period"), code, plant)
        if err:
            return {"error": err}
        start = self.ctx.setting.fyStartMonth or 4
        before = (_prev_month(month), fy_of(_prev_month(month), start)) if month else (None, _prev_fy(fy))
        sides = []
        for m, f in (before, (month, fy)):
            if self.assessor and not await self.locked(f, m):
                return {"error": "Only locked periods are open to assessors."}
            r, run = await self.result(code, plant, m, f)
            ren, _ = await self.result("ENERGY_RENEWABLE_GJ", plant, m, f)
            if r is None or r.value is None or r.computable is False:
                return {"error": f"No issued figure for {self.label(code, scode, m, f)}."}
            ids = set(r.inputRecordIds or []) | set((ren.inputRecordIds or []) if ren else [])
            A = M.EsgActivityRecord
            kwh = {c: 0.0 for c in ELEC}
            for c, v in (await self.db.execute(select(A.metricCode, A.normalisedValue).where(
                    A.partition == self.ctx.partition, A.id.in_(ids or ["-"]), A.metricCode.in_(ELEC)))).all():
                kwh[c] += v
            sides.append({"m": m, "fy": f, "r": r, "run": run, "kwh": kwh})
        b, c = sides
        drivers = []
        for s in sides:
            total = sum(s["kwh"].values())
            counted = sum(s["kwh"][k] for k in S2[code])
            if total <= 0 or counted <= 0:
                return {"error": "No electricity was recorded in one of the two periods, so the change cannot be split."}
            drivers.append({"electricity": total, "share": counted / total, "factor": s["r"].value / counted})
        d = decompose([(drivers[0], drivers[1])])
        when = lambda s: mlabel(s["m"]) if s["m"] else s["fy"]  # noqa: E731
        cur_href = f"/lineage/{c['r'].id}"
        out = {"kpi": code, "site": scode or "company", "from": when(b), "to": when(c),
               "before": self.cite_result(b["r"], b["run"], self.label(code, scode, b["m"], b["fy"])),
               "after": self.cite_result(c["r"], c["run"], self.label(code, scode, c["m"], c["fy"])),
               "method": "LMDI-I: change = electricity effect + grid-share effect + factor effect; the effects add up to the change.",
               "change": {"value": d["change"], "cite": self.facts.add(f"Change from {when(b)} to {when(c)}", d["change"], "tCO2e", cur_href, "derived")},
               "drivers": {}, "effects": {}}
        names = {"electricity": ("Electricity used", "kWh"), "share": ("Share counted in this scope (grid" + (" + PPA" if code == "GHG_S2_LB_TCO2E" else "")
                                                                         + ")", "%"), "factor": ("Grid factor in effect", "kgCO2e/kWh")}
        for k, (lab, unit) in names.items():
            conv = (lambda v: round(v * 100, 2)) if k == "share" else (lambda v: round(v * 1000, 4)) if k == "factor" else (lambda v: round(v, 1))
            v0, v1 = conv(drivers[0][k]), conv(drivers[1][k])
            out["drivers"][k] = {"label": lab, "unit": unit,
                                 "before": v0, "beforeCite": self.facts.add(f"{lab}, {when(b)}", v0, unit, f"/lineage/{b['r'].id}", "derived"),
                                 "after": v1, "afterCite": self.facts.add(f"{lab}, {when(c)}", v1, unit, cur_href, "derived")}
            e = d["effects"][k]
            out["effects"][k] = {"value": e, "unit": "tCO2e", "cite": self.facts.add(f"{lab} effect", e, "tCO2e", cur_href, "derived")}
        return out

    async def list_anomalies(self, a: dict) -> dict:
        if self.assessor:
            return {"error": "Data-quality flags are not open to assessors."}
        f = a.get("filters") or {}
        plant, scode, err = await self.site(f.get("site"))
        if err:
            return {"error": err}
        month = None
        if f.get("month"):
            _, month, err = await self._month_for_close(f["month"])
            if err:
                return {"error": err}
        out: dict = {}
        if month is not None:
            from ..routers.core import close_readiness  # the same figures the Close readiness page shows
            cr = await close_readiness(month=month.isoformat(), ctx=self.ctx, db=self.db)
            href = f"/close?month={month.isoformat()[:7]}"
            for s in cr["sites"]:
                s["openEntries"] = s["open"] + s["returned"] + s["submitted"]
            out["close"] = {
                "month": mlabel(month), "periodStatus": cr["periodStatus"], "canLock": cr["canLock"],
                "completenessPct": cr["completenessPct"], "completenessCite": self.facts.add(f"Entries approved, {mlabel(month)}", cr["completenessPct"], "%", href, "count"),
                "openBlockers": cr["openBlockers"], "blockersCite": self.facts.add(f"Open blockers, {mlabel(month)}", cr["openBlockers"], None, href, "count"),
                "openWarnings": cr["openWarnings"],
                "sites": [{"site": s["siteCode"], "blockers": s["blockers"], "openEntries": s["openEntries"],
                           "cite": self.facts.add(f"{s['siteCode']}, {mlabel(month)}: blockers", s["blockers"], None, href, "count"),
                           "openCite": self.facts.add(f"{s['siteCode']}, {mlabel(month)}: entries not yet approved", s["openEntries"], None, href, "count")}
                          for s in cr["sites"] if s["blockers"] or s["openEntries"]][:20],
            }
            self.facts.note(cr["openWarnings"])
        if not self.ctx.flags.get("ff_anomaly"):
            out["anomalies"] = {"note": "Anomaly checks are switched off for this company."}
            return out
        X = EsgEntryAnomaly
        # Flags on the values that count now: one on a value since corrected, or approved with a reason, blocks nothing
        # (the same rule as the Close readiness page).
        R = M.EsgActivityRecord
        q = select(X).join(R, R.id == X.recordId).where(X.partition == self.ctx.partition, X.status == AN_OPEN, R.isCurrent.is_(True),
                                                        or_(X.severity != BLOCK, R.status.in_(BLOCKING_STATES)))
        if plant:
            q = q.where(X.plantId == plant)
        if month:
            q = q.where(X.periodMonth == month)
        if (f.get("severity") or "").upper() in ("BLOCK", "WARN"):
            q = q.where(X.severity == f["severity"].upper())
        rows = [x for x in (await self.db.execute(q.order_by(X.severity, X.periodMonth.desc()))).scalars() if self.ctx.can_see_site(x.plantId)]
        sites = await self.sites()
        items = []
        for x in rows[:15]:
            site = sites.get(x.plantId, {}).get("code")
            metric = METRIC_BY_CODE.get(x.metricCode, {})
            name = metric.get("name", x.metricCode)
            items.append({"id": x.id, "rule": x.ruleCode, "severity": x.severity, "site": site, "month": mlabel(x.periodMonth),
                          "metric": x.metricCode, "metricName": name, "explanation": x.explanation, "observed": x.observed,
                          "cite": self.facts.add(f"{name}, {site}, {mlabel(x.periodMonth)} (flagged)", x.observed, metric.get("unit"),
                                                 f"/records/{x.recordId}", "record", recordId=x.recordId) if x.observed is not None else None,
                          "expected": [x.expectedLow, x.expectedHigh]})
            self.facts.note(x.expectedLow, x.expectedHigh)
        out["anomalies"] = {"count": len(rows), "blocking": sum(1 for x in rows if x.severity == "BLOCK"),
                            "countCite": self.facts.add("Open flagged values", len(rows), None, "/quality", "count"),
                            "items": items}
        self.facts.note(out["anomalies"]["blocking"])
        return out

    async def _month_for_close(self, s: str) -> tuple[str, date | None, str | None]:
        """A month for the close: the latest one of that name that is not locked yet, else the latest one."""
        m = re.match(r"(?i)^([a-z]+)\.?\s*(\d{4})?$", s.strip())
        if m and m.group(1).lower() in MONTH_NAMES and not m.group(2):
            n = MONTH_NAMES[m.group(1).lower()]
            ps = [p for p in await self.periods() if p.periodMonth.month == n]
            if not ps:
                return "", None, f"There is no {calendar.month_name[n]} period."
            open_ = [p for p in ps if p.status in (M.PERIOD_OPEN, M.PERIOD_IN_REVIEW)]
            p = (open_ or ps)[-1]
            return p.fy, p.periodMonth, None
        return await self.period(s, "GHG_S1_TCO2E", None)

    async def get_mission_status(self, a: dict) -> dict:
        if self.assessor:
            return {"error": "Missions are not open to assessors."}
        from ..progress import mission_progress
        _, missions = await mission_progress(self.db, self.ctx.partition)
        key = (a.get("id") or "").strip().lower()
        chosen = [m for m in missions if not key or key == "all" or key in (m["id"].lower(), m["code"].lower(), m["name"].lower())]
        if not chosen:
            return {"error": f"No mission '{a.get('id')}'.", "missions": [m["code"] for m in missions]}
        out = []
        for m in chosen[:12]:
            objs = []
            for o in m["objectives"][:12]:
                act = o.get("latestActual")
                href = f"/missions/{o['id']}"
                objs.append({"code": o["code"], "name": o["name"], "rag": o["rag"], "progressPct": o["progressPct"],
                             "progressCite": self.facts.add(f"{o['code']} progress", o["progressPct"], "%", href, "derived") if o["progressPct"] is not None else None,
                             "expectedPct": o.get("expectedPct"),
                             "latestActual": ({**act, "cite": self.facts.add(f"{o['code']} latest actual, {act['fy']}", act["value"], act["unit"],
                                                                              f"/lineage/{act['resultId']}" if act.get("resultId") else href, "result")}
                                              if act and act.get("value") is not None else None)})
                self.facts.note(o.get("expectedPct"))
            out.append({"code": m["code"], "name": m["name"], "rag": m["rag"], "progressPct": m["progressPct"],
                        "progressCite": self.facts.add(f"{m['code']} progress", m["progressPct"], "%", "/missions", "derived") if m["progressPct"] is not None else None,
                        "expectedPct": m["expectedPct"], "ragCounts": m["ragCounts"], "objectives": objs})
            self.facts.note(m["expectedPct"], *m["ragCounts"].values(), m["objectiveCount"])
        return {"missions": out}

    async def get_supplier_status(self, a: dict) -> dict:
        if not self.ctx.has("ESG.VALUE_CHAIN"):
            return {"error": "Supplier information needs the value-chain permission."}
        P = M.ValueChainPartner
        fys = sorted({f for (f,) in (await self.db.execute(select(P.fyLabel).where(P.partition == self.ctx.partition).distinct())).all()})
        if not fys:
            return {"error": "No value-chain partners are loaded."}
        fy = fys[-1]
        partners = (await self.db.execute(select(P).where(P.partition == self.ctx.partition, P.fyLabel == fy).order_by(P.code))).scalars().all()
        from ..models_scope3 import F_APPROVED, EsgFactor
        specific = {pid for (pid,) in (await self.db.execute(select(EsgFactor.partnerId).where(
            EsgFactor.partition == self.ctx.partition, EsgFactor.partnerId.is_not(None), EsgFactor.status == F_APPROVED))).all()}
        key = (a.get("id") or "").strip().lower()
        if key and key != "all":
            partners = [p for p in partners if key in (p.id.lower(), p.code.lower(), p.name.lower())]
            if not partners:
                return {"error": f"No partner '{a.get('id')}' in {fy}."}

        def basis(p) -> str:
            if p.id in specific:
                return "SUPPLIER_FACTOR"
            if p.scope3EmissionsTco2e is not None:
                return "SUPPLIER_TOTAL"
            return "SPEND_BASED"
        rows = []
        for p in partners:
            href = f"/value-chain/{p.id}"
            rows.append({"code": p.code, "name": p.name, "category": p.category, "basis": basis(p),
                         "questionnaire": p.questionnaireStatus if hasattr(p, "questionnaireStatus") else None,
                         "supplierScope3Tco2e": p.scope3EmissionsTco2e,
                         "cite": self.facts.add(f"{p.code} supplier figure, {fy}", p.scope3EmissionsTco2e, "tCO2e", href, "other")
                         if p.scope3EmissionsTco2e is not None else None})
        spend = [r for r in rows if r["basis"] == "SPEND_BASED"]
        out = {"fy": fy, "partners": len(rows), "spendBased": len(spend),
               "partnersCite": self.facts.add(f"Value-chain partners, {fy}", len(rows), None, "/value-chain", "count"),
               "spendBasedCite": self.facts.add(f"Partners still on spend-based factors, {fy}", len(spend), None, "/scope3", "count"),
               "items": (spend if key in ("", "all") else rows)[:40]}
        self.facts.note(len(rows) - len(spend))
        return out

    async def search_disclosures(self, a: dict) -> dict:
        text = (a.get("text") or "").strip()
        words = [w for w in re.findall(r"[A-Za-z0-9]+", text.lower()) if len(w) > 1 and w not in ("the", "and", "for", "of", "on", "in", "from")]
        if not words:
            return {"error": "Give a few words to search for."}
        D, X = M.FrameworkDisclosure, M.DisclosureMapping
        conds = [or_(D.code.ilike(f"%{w}%"), D.title.ilike(f"%{w}%"), D.principle.ilike(w)) for w in words]
        rows = (await self.db.execute(select(D).where(or_(*conds)))).scalars().all()
        scored = sorted(rows, key=lambda d: (-sum(1 for w in words if w in f"{d.code} {d.title} {d.principle or ''}".lower()), d.framework, d.code))[:10]
        maps = {}
        for m in (await self.db.execute(select(X).where(X.disclosureId.in_([d.id for d in scored] or ["-"])))).scalars():
            maps.setdefault(m.disclosureId, []).append(m.resultCode)
        N = M.EsgNarrative
        narr = (await self.db.execute(select(N).where(N.partition == self.ctx.partition, or_(*[N.slotKey.ilike(f"%{w}%") for w in words]))
                                      .order_by(N.fy.desc()))).scalars().all()
        if self.assessor:
            narr = [n for n in narr if n.status == "APPROVED"]
        return {"disclosures": [{"framework": d.framework, "code": d.code, "title": d.title, "principle": d.principle,
                                 "results": maps.get(d.id, []), "href": "/brsr" if d.framework == "BRSR" else "/frameworks"} for d in scored],
                "narratives": [{"fy": n.fy, "slot": n.slotKey, "status": n.status, "excerpt": (n.text or "")[:400]} for n in narr[:5]],
                "note": "Narrative text is shown as written; its numbers are not checked figures."}

    def tools(self) -> list[Tool]:
        s = nullable("string")
        return [
            Tool("get_metric", "An issued figure for a site or the company in a month or financial year, with the period before, the same "
                 "month a year earlier, and the change. metric: a result code (GHG_S2_LB_TCO2E) or words ('scope 2'). site: a site code "
                 "such as KTW-S05, or null for the company. period: 'FY 2025-26', '2025-04', 'April 2025', 'April' (the latest April "
                 "with figures) or null for the latest year.",
                 obj({"metric": {"type": "string"}, "site": s, "period": s}), self.get_metric),
            Tool("get_lineage", "Where an issued figure comes from: its formula, the calculation run and its hash, the records and the "
                 "factors it used. result_id comes from get_metric.", obj({"result_id": {"type": "string"}}), self.get_lineage),
            Tool("get_decomposition", "Splits the change of Scope 2 between a period and the one before into electricity used, the share "
                 "bought from the grid, and the grid factor (LMDI). kpi: 'scope 2', GHG_S2_LB_TCO2E or GHG_S2_MB_TCO2E. period and site "
                 "as for get_metric.", obj({"kpi": {"type": "string"}, "period": s, "site": s}), self.get_decomposition),
            Tool("list_anomalies", "Open flagged values and, for a month, what still blocks its close. filters.month: 'April', "
                 "'2025-04' or null; filters.site: a site code or null; filters.severity: BLOCK, WARN or null.",
                 obj({"filters": obj({"month": s, "site": s, "severity": s})}), self.list_anomalies),
            Tool("get_mission_status", "Progress of a mission and its objectives against their glide path. id: a mission code such as "
                 "M1, or 'all'.", obj({"id": {"type": "string"}}), self.get_mission_status),
            Tool("get_supplier_status", "Value-chain partners of the latest year and the basis of their Scope 3 figure: a supplier's own "
                 "factor, a supplier total, or spend-based. id: a partner code, or 'all' for those still spend-based.",
                 obj({"id": {"type": "string"}}), self.get_supplier_status),
            Tool("search_disclosures", "Finds BRSR and other framework disclosures by words or code (such as 'P6 energy'), the "
                 "figures each one is built from, and narrative text already written.", obj({"text": {"type": "string"}}),
                 self.search_disclosures),
        ]
