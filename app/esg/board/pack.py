"""The board pack as a PDF: cover, headline, KPIs with their decomposition waterfalls, the new tiles,
missions, value chain, open assurance queries, the close, and the scenarios chosen for the pack.

Every figure carries a footnote mark; each page ends with the notes it used, naming the calculation
run and its outputs hash. Helvetica only (the portal adds no fonts), so text is reduced to Latin-1
the way the BRSR export does it (₹ becomes "Rs"). The file is written uncompressed, so its text can
be read back by a test or a text search.
"""

from __future__ import annotations

from datetime import datetime, timezone

from ..formatting import day, num, pct_change, stamp, value

SLATE, INK, MUTED = (100, 116, 139), (15, 23, 42), (71, 85, 105)
UP, DOWN, TOTAL = (217, 116, 47), (31, 116, 168), (100, 116, 139)  # clay added, river removed, slate totals
EFFECT_LABEL = {"activity": "Activity", "mix": "Site mix", "intensity": "Intensity", "other": "Other sites"}


def t(s) -> str:
    return (str(s) if s is not None else "").replace("—", "-").replace("–", "-").replace("₹ ", "Rs ").replace("₹", "Rs ").replace("×", "x").replace(
        "÷", "/").replace("≥", ">=").replace("Σ", "sum").replace("₂", "2").encode("latin-1", "replace").decode("latin-1")


class Pack:
    def __init__(self, paper: dict, by: str | None):
        from fpdf import FPDF

        self.p, self.by = paper, by
        self.pdf = FPDF(format="A4", orientation="P")
        self.pdf.set_compression(False)
        self.pdf.set_auto_page_break(True, 28)
        self.pdf.set_margins(15, 15, 15)
        self.notes: dict[str, int] = {}  # run hash -> mark
        self.page_notes: list[int] = []
        self.run_by_hash = {r["runHash"]: r for r in paper["runs"]}
        self.font = "Helvetica"

    # ── text helpers ──
    def mark(self, fig: dict | None) -> str:
        h = (fig or {}).get("runHash")
        if not h:
            return ""
        n = self.notes.setdefault(h, len(self.notes) + 1)
        if n not in self.page_notes:
            self.page_notes.append(n)
        return f" [{n}]"

    def fv(self, fig: dict | None, code: str | None = None) -> str:
        if not fig or fig.get("value") is None:
            return "-"
        return t(value(fig["value"], fig["unit"], code=code or fig.get("resultCode"))) + self.mark(fig)

    def h1(self, s: str) -> None:
        self.pdf.set_font(self.font, "B", 15)
        self.pdf.set_text_color(*INK)
        self.pdf.cell(0, 9, t(s), new_x="LMARGIN", new_y="NEXT")

    def h2(self, s: str) -> None:
        self.pdf.ln(1.5)
        self.pdf.set_font(self.font, "B", 10.5)
        self.pdf.set_text_color(*INK)
        self.pdf.cell(0, 6.5, t(s), new_x="LMARGIN", new_y="NEXT")

    def para(self, s: str, size: float = 9, style: str = "") -> None:
        self.pdf.set_font(self.font, style, size)
        self.pdf.set_text_color(*INK)
        self.pdf.multi_cell(0, size * 0.5, t(s), align="L", new_x="LMARGIN", new_y="NEXT")

    def small(self, s: str) -> None:
        self.pdf.set_font(self.font, "I", 7.5)
        self.pdf.set_text_color(*MUTED)
        self.pdf.multi_cell(0, 3.8, t(s), align="L", new_x="LMARGIN", new_y="NEXT")
        self.pdf.set_text_color(*INK)

    def table(self, head: list[str], rows: list[list[str]], widths: list[float]) -> None:
        pdf = self.pdf
        pdf.set_font(self.font, "B", 7.5)
        pdf.set_text_color(*MUTED)
        for h, w in zip(head, widths):
            pdf.cell(w, 5, t(h), border="B", align="L" if w == widths[0] else "R")
        pdf.ln(5)
        pdf.set_font(self.font, "", 7.5)
        pdf.set_text_color(*INK)
        for r in rows:
            if pdf.get_y() > pdf.h - 34:
                self.new_page()
            for i, (c, w) in enumerate(zip(r, widths)):
                pdf.cell(w, 5, t(c), border="B", align="L" if i == 0 else "R")
            pdf.ln(5)

    # ── pages ──
    def flush_notes(self) -> None:
        if not self.page_notes:
            return
        pdf = self.pdf
        pdf.set_auto_page_break(False)
        pdf.set_y(pdf.h - 24)
        pdf.set_draw_color(*SLATE)
        pdf.line(pdf.l_margin, pdf.get_y(), pdf.l_margin + 50, pdf.get_y())
        pdf.ln(1)
        pdf.set_font(self.font, "", 6.5)
        pdf.set_text_color(*MUTED)
        by_n = {n: h for h, n in self.notes.items()}
        for n in sorted(self.page_notes):
            h = by_n[n]
            r = self.run_by_hash.get(h, {})
            when = day(datetime.fromisoformat(r["createdAt"])) if r.get("createdAt") else "-"
            pdf.cell(0, 3.4, t(f"[{n}] {r.get('kind', 'Run')} calculation run '{r.get('title') or r.get('runId', '')}', issued {when}, "
                               f"engine v{r.get('engineVersion', '-')}. Outputs hash {h}"), new_x="LMARGIN", new_y="NEXT")
        pdf.set_text_color(*INK)
        pdf.set_auto_page_break(True, 28)
        self.page_notes = []

    def new_page(self) -> None:
        if self.pdf.page:
            self.flush_notes()
        self.pdf.add_page()
        if self.pdf.page > 1:
            self.pdf.set_font(self.font, "", 7)
            self.pdf.set_text_color(*MUTED)
            self.pdf.cell(0, 4, t(f"{self.p['companyName']} - board paper {self.p['fy']} (compared with {self.p['compareFy']})"),
                          new_x="LMARGIN", new_y="NEXT")
            self.pdf.set_text_color(*INK)
            self.pdf.ln(1)

    def cover(self) -> None:
        p, pdf = self.p, self.pdf
        self.new_page()
        pdf.ln(40)
        pdf.set_font(self.font, "B", 24)
        pdf.multi_cell(0, 11, t(p["companyName"]), align="L", new_x="LMARGIN", new_y="NEXT")
        pdf.set_font(self.font, "", 15)
        pdf.cell(0, 9, t(f"Sustainability board paper - {p['fy']}"), new_x="LMARGIN", new_y="NEXT")
        pdf.set_font(self.font, "", 10)
        pdf.set_text_color(*MUTED)
        basis = "turnover (Rs crore)" if p["basis"] == "TURNOVER" else "production (pieces), site by site"
        pdf.cell(0, 6, t(f"Compared with {p['compareFy']}. Changes split by {basis}."), new_x="LMARGIN", new_y="NEXT")
        pdf.cell(0, 6, t(f"Prepared {stamp(datetime.now(timezone.utc))}" + (f" by {self.by}" if self.by else "")), new_x="LMARGIN", new_y="NEXT")
        pdf.ln(10)
        pdf.set_text_color(*INK)
        pdf.set_font(self.font, "B", 9)
        pdf.cell(0, 6, "Calculation runs behind this paper", new_x="LMARGIN", new_y="NEXT")
        pdf.set_font(self.font, "", 8)
        for r in p["runs"]:
            pdf.multi_cell(0, 4.5, t(f"{r['fy']}: {r['kind']} run '{r.get('title') or r['runId']}'\noutputs hash {r['runHash']}"),
                           align="L", new_x="LMARGIN", new_y="NEXT")
            pdf.ln(1)
        pdf.ln(4)
        self.small("Every figure in this pack is footnoted with the outputs hash of the calculation run it comes from. A figure marked "
                   "'worked out' is two results of the same run put side by side; the formula is given with it.")

    def headline(self) -> None:
        n = self.p["narrative"]
        self.new_page()
        self.h1("Headline")
        self.para(n["text"], 11)
        self.pdf.ln(2)
        if n["shown"] == "POLISHED":
            self.small("Reworded by AI from the facts below and checked: every number in it is one of the facts' numbers.")
        else:
            self.small("Written from the facts below by the portal's template.")
        last = n.get("lastAttempt")
        if last and last.get("current") and last.get("rejected"):
            self.small(f"An AI rewording was rejected: {last['rejected']}"
                       + (f" Not in the facts: {', '.join(last['unknownNumbers'])}." if last.get("unknownNumbers") else ""))
        h = (n["facts"] or {}).get("headline")
        d = self.p["decompositions"].get("GHG_S12_LB_TCO2E") or {}
        if h and d.get("available"):
            fig = {"runHash": (d.get("runs") or {}).get(self.p["fy"])}
            self.h2("The facts")
            self.table(["Fact", "Value"], [
                [f"{h['kpi']}, {self.p['compareFy']}", f"{num(h['before'], 1)} {h['unit']}{self.mark(fig)}"],
                [f"{h['kpi']}, {self.p['fy']}", f"{num(h['after'], 1)} {h['unit']}{self.mark(fig)}"],
                ["Change", pct_change(h["changePct"])],
                [f"Intensity {h['intensityLabel']}", pct_change(h["intensityChangePct"])],
                *[[f"{EFFECT_LABEL[k]} effect", f"{num(v, 1)} {h['unit']}{self.mark(fig)}"] for k, v in h["effects"].items()],
            ], [110, 70])

    def kpis(self) -> None:
        self.new_page()
        self.h1("Key figures")
        rows = []
        for tl in [x for x in self.p["tiles"] if x["kind"] == "DECOMPOSED"]:
            tg = tl.get("target")
            rows.append([tl["label"], self.fv(tl["prior"]), self.fv(tl["current"]), pct_change(tl["yoyPct"]),
                         "-" if not tg else t(value(tg["glideValue"], tg["unit"])), "No target" if not tg else tg["statusLabel"]])
        self.table(["Figure", self.p["compareFy"], self.p["fy"], "Change", f"Glide path {self.p['fy']}", "Status"], rows, [52, 30, 30, 18, 32, 18])
        self.h2("Intensity")
        rows = []
        for tl in [x for x in self.p["tiles"] if x["kind"] == "DECOMPOSED"]:
            for v in tl["intensity"]:
                rows.append([f"{tl['label']} {v['short']}", self.fv(v["prior"]), self.fv(v["current"]), pct_change(v["yoyPct"])])
        self.table(["Intensity", self.p["compareFy"], self.p["fy"], "Change"], rows, [74, 45, 45, 16])
        ppp = next((v.get("factor") for x in self.p["tiles"] if x["kind"] == "DECOMPOSED" for v in x["intensity"] if v["key"] == "PPP"), None)
        if ppp:
            self.small(f"PPP: {num(ppp['value'], 2)} {ppp['unit']} - {ppp['citation']} (factor set {ppp['setCode']} v{ppp['setVersion']}).")
        for tl in [x for x in self.p["tiles"] if x["kind"] == "DECOMPOSED"]:
            d = tl["decomposition"]
            if self.pdf.get_y() > self.pdf.h - 90:
                self.new_page()
            self.h2(f"Why {tl['label'].lower()} moved ({d['intensityLabel']})")
            if not d.get("available"):
                self.small(d.get("reason") or "Not available.")
                continue
            self.waterfall(d)

    def waterfall(self, d: dict) -> None:
        pdf = self.pdf
        steps = [("Before", d["before"], "total")] + [(EFFECT_LABEL[k], v, "effect") for k, v in d["effects"].items() if v is not None] \
            + [("After", d["after"], "total")]
        fig = {"runHash": (d.get("runs") or {}).get(d["fy"])}
        levels, run = [], 0.0
        for lab, v, kind in steps:
            if kind == "total":
                levels.append((0.0, v))
                run = v
            else:
                levels.append((run, run + v))
                run += v
        ends = [x for (_, _, kind), (a, b) in zip(steps, levels) for x in ((a, b) if kind == "effect" else (b,))]
        lo, hi = min(ends), max(ends)
        floor = max(0.0, lo - (hi - lo) * 0.6)
        x0, y0, w, h = pdf.l_margin + 4, pdf.get_y() + 6, pdf.w - pdf.l_margin - pdf.r_margin - 8, 42
        bw = w / len(steps)

        def ypos(v: float) -> float:
            return y0 + h - (v - floor) / (hi - floor) * h if hi > floor else y0 + h

        pdf.set_draw_color(*SLATE)
        pdf.line(x0, y0 + h, x0 + w, y0 + h)
        for i, ((lab, v, kind), (a, b)) in enumerate(zip(steps, levels)):
            colour = TOTAL if kind == "total" else (UP if v > 0 else DOWN)
            pdf.set_fill_color(*colour)
            top, bottom = ypos(max(a, b) if kind == "effect" else v), ypos(min(a, b) if kind == "effect" else floor)
            pdf.rect(x0 + i * bw + bw * 0.18, top, bw * 0.64, max(0.4, bottom - top), style="F")
            pdf.set_font(self.font, "", 6.8)
            pdf.set_text_color(*INK)
            pdf.set_xy(x0 + i * bw, top - 4.2)
            sign = "+" if (kind == "effect" and v > 0) else ""
            pdf.cell(bw, 4, t(f"{sign}{num(v, 1)}{self.mark(fig)}"), align="C")
            pdf.set_xy(x0 + i * bw, y0 + h + 0.8)
            pdf.set_text_color(*MUTED)
            pdf.cell(bw, 4, t(lab), align="C")
        pdf.set_text_color(*INK)
        pdf.set_y(y0 + h + 6)
        effects = " + ".join(f"{EFFECT_LABEL[k].lower()} {num(v, 1)}" for k, v in d["effects"].items() if v is not None)
        self.small(f"{d['unit']}. Change {num(d['change'], 1)} = {effects}. The axis starts at {num(floor, 0)}, not zero. "
                   + (d.get("note") or "") + (f" {d['sites']['inBoth']} sites produced in both years; {d['sites']['other']} other sites are "
                                              "shown together." if d.get("sites") else ""))

    def more(self) -> None:
        tiles = {x["kind"]: x for x in self.p["tiles"]}
        self.new_page()
        self.h1("Other headline figures")
        rows = []
        for kind in ("SCOPE3", "RE_ELECTRICITY", "WATER_SOURCES", "WASTE_SPLIT", "LTIFR", "BASIC", "WAGES"):
            tl = tiles.get(kind)
            if not tl:
                continue
            tg = tl.get("target")
            rows.append([tl["label"], self.fv(tl["prior"]), self.fv(tl["current"]), pct_change(tl["yoyPct"]),
                         "No target" if not tg else f"{tg['statusLabel']} ({t(value(tg['glideValue'], tg['unit']))})"])
        self.table(["Figure", self.p["compareFy"], self.p["fy"], "Change", "Target"], rows, [56, 32, 32, 20, 40])
        s3 = tiles.get("SCOPE3")
        if s3:
            self.h2("Scope 3")
            self.para(f"Scope 3 is {self.fv(s3['current'])}; {self.fv(s3.get('supplierSpecific'))} of it is from supplier-specific data.", 8.5)
        re_ = tiles.get("RE_ELECTRICITY")
        if re_:
            k = re_["electricityKwh"]
            self.h2("Renewable electricity")
            self.para(f"{self.fv(re_['current'])} of electricity was renewable: power purchase agreements {num(k['ppa'], 0)} kWh, on-site solar "
                      f"{num(k['solar'], 0)} kWh, grid {num(k['grid'], 0)} kWh{self.mark(re_['current'])}. Renewable share of all energy: "
                      f"{self.fv(re_.get('energyShare'))}.", 8.5)
        w = tiles.get("WATER_SOURCES")
        if w:
            self.h2("Water withdrawal by source")
            self.table(["Source", "kL", "Share"], [[s["label"], num(s["kl"], 0) + self.mark(w["current"]), "-" if s["sharePct"] is None else f"{num(s['sharePct'], 1)}%"]
                                                  for s in w["bySource"]], [90, 50, 40])
            ws = w["waterStress"]
            self.small(f"{w['sourceNote']} Water stress: {ws['sitesFlagged']} of {ws['sitesAssessed']} sites, "
                       f"{'-' if ws['sharePct'] is None else num(ws['sharePct'], 1)}% of withdrawal. {ws['basis']}")
        ws_ = tiles.get("WASTE_SPLIT")
        if ws_:
            self.h2("Waste")
            self.para(f"Of {self.fv(ws_['current'])} generated, {self.fv(ws_['recovered'])} was recovered and {self.fv(ws_['disposed'])} "
                      f"disposed" + (f"; {num(ws_['notSplit'], 1)} t is not yet split." if ws_.get("notSplit") else "."), 8.5)
        lt = tiles.get("LTIFR")
        if lt:
            f = lt["feed"]
            self.h2("Safety")
            self.para(f"LTIFR {self.fv(lt['current'], 'LTIFR')} per million hours worked. {f['fromSafeOps']} of the {f['records']} records "
                      f"behind it came from SafeOps360" + (f"; last sync {stamp(datetime.fromisoformat(f['lastSyncAt']))} ({f['lastSyncStatus']})."
                                                         if f.get("lastSyncAt") else "."), 8.5)
            y = f.get("yearToDate")
            if y:
                fig = y["figure"]
                shown = self.fv(fig, "LTIFR") if fig.get("value") is not None else f"not yet ({fig.get('note') or 'cannot be computed'})"
                self.para(f"{y['fy']} so far: LTIFR {shown}, with {y['fromSafeOps']} of {y['records']} records from SafeOps360.", 8.5)
        wg = tiles.get("WAGES")
        if wg:
            self.h2("Minimum wage")
            self.table(["Group", "Paid at least minimum wage"], [[g["label"], "-" if g["pct"] is None else f"{num(g['pct'], 2)}%{self.mark(wg['current'])}"]
                                                              for g in wg["byGroup"]], [90, 90])

    def missions(self) -> None:
        self.new_page()
        m = self.p["missions"]
        self.h1("Missions")
        self.para(f"As of {m['asOf'] or '-'}: {m['GREEN']} on track, {m['AMBER']} at risk, {m['RED']} off track, {m['NOT_TRACKED']} not tracked.", 9)
        self.table(["Mission", "Progress", "Expected", "Status"],
                   [[f"{r['code']} {r['name']}", "-" if r["progressPct"] is None else f"{num(r['progressPct'], 1)}%", f"{num(r['expectedPct'], 1)}%",
                     r["statusLabel"]] for r in self.p["missionRows"]], [100, 25, 25, 30])
        self.small("Progress is the share of the planned change achieved so far; a mission is on track when progress is at least the share of "
                   "the time that has passed, at risk when it is at least half of that.")
        vc = self.p["valueChain"]
        q = vc["questionnaires"]
        self.h2("Value chain")
        self.para(f"Scope 3 {self.fv(vc['scope3'])}; supplier-specific share {self.fv(vc['supplierSpecific'])}. Supplier questionnaires: "
                  f"{q['sent']} sent, {q['notStarted']} not started, {q['inProgress']} in progress, {q['submitted']} submitted, "
                  f"{q['returned']} returned, {q['accepted']} accepted.", 8.5)
        a = self.p["assurance"]
        self.h2(f"Open assurance queries ({a['openQueries']})")
        if a["open"]:
            self.table(["Figure", "Year", "Open for", "Question"],
                       [[q_["label"][:40], q_["fy"], f"{q_['ageDays']} days" if q_["ageDays"] is not None else "-", q_["question"][:60]]
                        for q_ in a["open"][:15]], [50, 22, 20, 88])
        else:
            self.small("No assurance query is open.")
        c = self.p["close"]
        self.h2("Close")
        if c:
            self.para(f"{c['label']} ({c['periodStatus'].replace('_', ' ').lower()}): {c['approved']} of {c['tasks']} data tasks approved "
                      f"({num(c['completenessPct'], 0)}%), {c['openBlockers']} blockers and {c['openWarnings']} warnings open, "
                      f"{c['sitesReady']} of {c['sitesTotal']} sites ready.", 8.5)
        else:
            self.small("Every month with data is locked.")

    def scenarios(self) -> None:
        sc = self.p["scenarios"]
        if not sc:
            return
        self.new_page()
        self.h1("Scenarios")
        for s in sc:
            self.h2(s["name"])
            run = self.run_by_hash.get(s["baseRunHash"])
            fig = {"runHash": s["baseRunHash"]} if run else None
            self.para(f"From {s['baseFy']} to {s['lastFy']}: Scope 1+2 {num(s['scenario'], 1)} tCO2e with the projects, against "
                      f"{num(s['baseline'], 1)} tCO2e without{self.mark(fig) if fig else ''}. "
                      + ("Recomputed from its stored inputs: same result." if s["reproduced"] else "Recomputed: the result differs from the stored one."), 8.5)
            for tg in s["targets"]:
                self.small(f"Target: {tg['label']} {tg['fy']}: {num(tg['value'], 1)}; scenario {num(tg['scenarioValue'], 1)} - "
                           f"{'met' if tg['met'] else 'not met'}.")
            self.small(f"Base run outputs hash {s['baseRunHash']}; scenario inputs {s['inputsHash'][:16]}, outputs {s['outputsHash'][:16]}.")

    def build(self) -> tuple[bytes, int]:
        self.cover()
        self.headline()
        self.kpis()
        self.more()
        self.missions()
        self.scenarios()
        self.flush_notes()
        return bytes(self.pdf.output()), self.pdf.page


def render(paper: dict, by: str | None) -> tuple[bytes, int]:
    return Pack(paper, by).build()
