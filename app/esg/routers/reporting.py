"""ESG reporting API — F7 BRSR + BRSR Core assembly and export, F8 framework
views + coverage, F9 Scope 3."""

from __future__ import annotations

import csv
import io
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from app.core.deps import get_db

from .. import models as M
from ..access import EsgCtx, audit, require_esg
from ..calc import CORE_ENGINES, S3_METHODS
from ..catalog import CORE_ATTRIBUTES, RESULTS
from ..common import result_label, user_names
from ..formatting import num
from ..frameworks import FRAMEWORK_LABELS, NARRATIVE_SLOTS, framework_view, runs_for_fys
from ..units import fmt_inr
from ..social import catalog as SC
from ..social.policies import policy_matrix
from ..xbrl import build_instance, company_map, readiness

# result rows without the large lineage arrays
_LIGHT = (defer(M.EsgCalcResult.inputRecordIds), defer(M.EsgCalcResult.factorIds))

router = APIRouter(prefix="/api/esg", tags=["esg-reporting"])


async def _fys_upto(db: AsyncSession, partition: str, fy: str, n: int = 3) -> list[str]:
    all_ = sorted({p for (p,) in (await db.execute(select(M.EsgReportingPeriod.fy).where(M.EsgReportingPeriod.partition == partition))).all()})
    if fy not in all_:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No data for {fy}")
    i = all_.index(fy)
    return all_[max(0, i - n + 1): i + 1]


async def _default_fy(db: AsyncSession, partition: str) -> str:
    """Latest FY whose 12 months are all locked; else the latest FY."""
    from sqlalchemy import func

    rows = (await db.execute(select(M.EsgReportingPeriod.fy, func.count()).where(
        M.EsgReportingPeriod.partition == partition, M.EsgReportingPeriod.status.in_([M.PERIOD_LOCKED, M.PERIOD_RESTATED]))
        .group_by(M.EsgReportingPeriod.fy))).all()
    full = sorted(f for f, c in rows if c == 12)
    if full:
        return full[-1]
    all_ = sorted({p for (p,) in (await db.execute(select(M.EsgReportingPeriod.fy).where(M.EsgReportingPeriod.partition == partition))).all()})
    return all_[-1]


async def _flags(db, partition, fy) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for f in (await db.execute(select(M.EsgDisclosureFlag).where(M.EsgDisclosureFlag.partition == partition, M.EsgDisclosureFlag.fy == fy)
                               .order_by(M.EsgDisclosureFlag.createdAt.desc()))).scalars():
        out.setdefault(f.resultCode, []).append({"reason": f.reason, "before": f.beforeValue, "after": f.afterValue,
                                                 "at": f.createdAt.isoformat(), "refId": f.refId})
    return out


@router.get("/frameworks")
async def frameworks(fy: str | None = None, ctx: EsgCtx = Depends(require_esg("ESG.READ")), db: AsyncSession = Depends(get_db)):
    fy = fy or await _default_fy(db, ctx.partition)
    run_ids = await runs_for_fys(db, ctx.partition, [fy])
    out = []
    for fw in ("BRSR", "BRSR_CORE", "GRI", "SASB", "ISSB_S2", "CDP", "ESRS_E1"):
        v = await framework_view(db, ctx.partition, fw, None, [fy], run_ids=run_ids)
        total = sum(v["coverage"].values())
        out.append({"framework": fw, "label": FRAMEWORK_LABELS[fw], "fy": fy, "total": total,
                    "full": v["coverage"].get("FULL", 0), "partial": v["coverage"].get("PARTIAL", 0),
                    "notCovered": v["coverage"].get("NOT_COVERED", 0)})
    return {"fy": fy, "runId": run_ids.get(fy), "frameworks": out}


@router.get("/frameworks/{framework}")
async def framework(framework: str, fy: str | None = None, ctx: EsgCtx = Depends(require_esg(None)), db: AsyncSession = Depends(get_db)):
    if not (ctx.has("ESG.READ") or ctx.has("ESG.ASSURE")):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Missing permission 'ESG.READ'")
    if framework not in FRAMEWORK_LABELS:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown framework")
    fy = fy or await _default_fy(db, ctx.partition)
    fys = await _fys_upto(db, ctx.partition, fy)
    if ctx.has("ESG.ASSURE") and not ctx.has("ESG.READ"):
        fys = [f for f in fys if await _fy_locked(db, ctx.partition, f)]
        if not fys:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "No locked financial year is available to assessors")
    v = await framework_view(db, ctx.partition, framework, None, fys, run_ids=await runs_for_fys(db, ctx.partition, fys))
    v["flags"] = await _flags(db, ctx.partition, fys[-1])
    return v


async def _fy_locked(db, partition, fy) -> bool:
    from sqlalchemy import func

    n = (await db.execute(select(func.count()).select_from(M.EsgReportingPeriod).where(
        M.EsgReportingPeriod.partition == partition, M.EsgReportingPeriod.fy == fy,
        M.EsgReportingPeriod.status.in_([M.PERIOD_LOCKED, M.PERIOD_RESTATED])))).scalar_one()
    return n == 12


@router.get("/brsr")
async def brsr(fy: str | None = None, lang: str | None = None, ctx: EsgCtx = Depends(require_esg(None)), db: AsyncSession = Depends(get_db)):
    v = await framework(framework="BRSR", fy=fy, ctx=ctx, db=db)
    core = await brsr_core(fy=v["fys"][-1], ctx=ctx, db=db)
    social = bool(ctx.flags.get("ff_social"))
    sections = {}
    for r in v["rows"]:
        # a social table (WS6) is shown as the BRSR lays it out; its cells are figures of the row, by result code
        t = SC.TABLE_BY_BRSR.get(r["code"]) if social else None
        if t is not None:
            r["table"] = SC.layout(t, lang if lang in SC.LANGS else "en")
        key = r["section"] if r["section"] != "C" else f"C.{r['principle']}"
        sections.setdefault(key, []).append(r)
    out = {**v, "sections": sections, "core": core, "fyLocked": await _fy_locked(db, ctx.partition, v["fys"][-1])}
    if social:
        out["policyMatrix"] = await policy_matrix(db, ctx.partition, v["fys"][-1])
    return out


@router.get("/brsr/core")
async def brsr_core(fy: str | None = None, ctx: EsgCtx = Depends(require_esg(None)), db: AsyncSession = Depends(get_db)):
    if not (ctx.has("ESG.READ") or ctx.has("ESG.ASSURE")):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Missing permission 'ESG.READ'")
    fy = fy or await _default_fy(db, ctx.partition)
    if ctx.has("ESG.ASSURE") and not ctx.has("ESG.READ") and not await _fy_locked(db, ctx.partition, fy):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Assessors can see locked financial years only")
    run_id = (await runs_for_fys(db, ctx.partition, [fy])).get(fy)
    res = {}
    if run_id:
        for r in (await db.execute(select(M.EsgCalcResult).options(*_LIGHT).where(M.EsgCalcResult.runId == run_id, M.EsgCalcResult.fy == fy,
                                                                 M.EsgCalcResult.plantId.is_(None), M.EsgCalcResult.periodMonth.is_(None)))).scalars():
            res[r.resultCode] = r
    flags = await _flags(db, ctx.partition, fy)
    run = await db.get(M.EsgCalculationRun, run_id) if run_id else None
    old_engine = run is not None and run.engineVersion not in CORE_ENGINES
    ppp = await _ppp_basis(db, res)
    attrs = []
    for n, (title, codes) in CORE_ATTRIBUTES.items():
        figs = []
        for c in codes:
            r = res.get(c)
            missing = ("Not in this run: it was calculated before the BRSR Core breakdowns. Recalculate the year to add it."
                       if old_engine else "Cannot be computed — not calculated yet.")
            figs.append({"resultCode": c, "label": result_label(c), "unit": RESULTS[c][1],
                         "resultId": r.id if r else None, "value": r.value if r else None,
                         "computable": bool(r and r.computable),
                         "note": (r.note if r else missing),
                         "basis": ppp["text"] if (ppp and c.endswith("_PPP")) else None,
                         "recalculated": c in flags})
        checks = _core_checks(n, res)
        ok = all(f["computable"] for f in figs)
        status_ = "COMPLETE" if ok and not checks else ("PARTIAL" if any(f["computable"] for f in figs) else "CANNOT_BE_COMPUTED")
        attrs.append({"attribute": n, "title": title, "figures": figs, "checks": checks, "status": status_})
    return {"fy": fy, "runId": run_id, "engineVersion": run.engineVersion if run else None, "attributes": attrs, "ppp": ppp}


async def _ppp_basis(db: AsyncSession, res: dict) -> dict | None:
    """The PPP conversion the run used for the PPP-adjusted intensities: rate, set and source, disclosed beside the figures."""
    rid = next((res[c].id for c in ("GHG_INTENSITY_PPP", "ENERGY_INTENSITY_PPP") if c in res), None)
    ids = (await db.execute(select(M.EsgCalcResult.factorIds).where(M.EsgCalcResult.id == rid))).scalar_one_or_none() if rid else None
    if not ids:
        return None
    row = (await db.execute(select(M.EmissionFactor, M.EmissionFactorSet).join(M.EmissionFactorSet, M.EmissionFactorSet.id == M.EmissionFactor.setId)
                            .where(M.EmissionFactor.id.in_(ids), M.EmissionFactor.factorCode == "PPP_INR_PER_USD"))).first()
    if row is None:
        return None
    f, s = row
    text = f"Revenue converted at {f.value:g} ₹ per international $ (PPP), from {s.name}: {f.citation}"
    return {"value": f.value, "unit": f.unit, "setName": s.name, "citation": f.citation, "text": text}


WASTE_BALANCE_TOLERANCE = 0.05


def _core_checks(attribute: int, res: dict) -> list[str]:
    """Consistency checks an attribute must pass, beyond every figure being present, to be complete."""
    v = lambda c: res[c].value if c in res and res[c].value is not None else None  # noqa: E731
    out: list[str] = []
    if attribute == 4:
        gen, rec, dis = v("WASTE_TOTAL_T"), v("WASTE_RECOVERED_T"), v("WASTE_DISPOSED_T")
        if gen and rec is not None and dis is not None and gen - rec - dis > WASTE_BALANCE_TOLERANCE * gen:
            gap = gen - rec - dis
            out.append(f"{gap:,.1f} t of the {gen:,.1f} t generated is neither recovered nor disposed "
                       f"({gap / gen * 100:.1f}%). Record where it went, or that it is held on site, before the year is complete.")
    if attribute == 2:
        dis, parts = v("WATER_DISCHARGE_KL"), [v(f"WATER_DIS_{d}_{t}_KL") for d in ("SURFACE", "GROUND", "SEA", "THIRD", "OTHER") for t in ("NT", "T")]
        if dis and all(p is not None for p in parts) and abs(sum(parts) - dis) > 0.01 * dis:
            out.append("Water discharged by destination does not add up to the total discharged.")
    return out


class NarrativeIn(BaseModel):
    fy: str
    slotKey: str
    text: str = Field(min_length=1)
    aiDraftId: str | None = None


@router.get("/narratives")
async def narratives(fy: str, ctx: EsgCtx = Depends(require_esg("ESG.READ")), db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(M.EsgNarrative).where(M.EsgNarrative.partition == ctx.partition, M.EsgNarrative.fy == fy))).scalars().all()
    names = await user_names(db, {r.authorId for r in rows} | {r.approvedById for r in rows})
    by = {r.slotKey: r for r in rows}
    return [{"slotKey": s, "id": by[s].id if s in by else None, "text": by[s].text if s in by else "", "status": by[s].status if s in by else "EMPTY",
             "aiAssisted": by[s].aiAssisted if s in by else False, "author": names.get(by[s].authorId) if s in by else None,
             "approvedBy": names.get(by[s].approvedById) if s in by else None,
             "approvedAt": by[s].approvedAt.isoformat() if s in by and by[s].approvedAt else None} for s in NARRATIVE_SLOTS]


@router.put("/narratives")
async def save_narrative(body: NarrativeIn, ctx: EsgCtx = Depends(require_esg("ESG.REPORT")), db: AsyncSession = Depends(get_db)):
    if body.slotKey not in NARRATIVE_SLOTS:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown narrative slot")
    n = (await db.execute(select(M.EsgNarrative).where(M.EsgNarrative.partition == ctx.partition, M.EsgNarrative.fy == body.fy,
                                                       M.EsgNarrative.slotKey == body.slotKey))).scalar_one_or_none()
    draft = await db.get(M.EsgAiDraft, body.aiDraftId) if body.aiDraftId else None
    if n is None:
        n = M.EsgNarrative(partition=ctx.partition, fy=body.fy, slotKey=body.slotKey)
        db.add(n)
    n.text, n.status, n.authorId, n.approvedById, n.approvedAt = body.text, "DRAFT", ctx.user.id, None, None
    if draft is not None:
        n.aiAssisted, n.aiDraftId = True, draft.id
    await db.flush()
    await audit(db, ctx.partition, ctx.user, "NARRATIVE_SAVE", "EsgNarrative", n.id, {"slot": body.slotKey, "aiAssisted": n.aiAssisted})
    await db.commit()
    return {"id": n.id, "status": n.status, "aiAssisted": n.aiAssisted}


@router.post("/narratives/{nid}/approve")
async def approve_narrative(nid: str, ctx: EsgCtx = Depends(require_esg("ESG.REPORT_APPROVE")), db: AsyncSession = Depends(get_db)):
    n = await db.get(M.EsgNarrative, nid)
    if n is None or n.partition != ctx.partition:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Narrative not found")
    if n.aiAssisted and n.authorId == ctx.user.id and not ctx.has("ESG.ADMIN"):
        pass  # the author may approve their own edit of an AI draft only via a named approver; enforced below
    if n.authorId == ctx.user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "A narrative needs a named approver other than its author")
    n.status, n.approvedById, n.approvedAt = "APPROVED", ctx.user.id, datetime.now(timezone.utc)
    await audit(db, ctx.partition, ctx.user, "NARRATIVE_APPROVE", "EsgNarrative", n.id, {"aiAssisted": n.aiAssisted})
    await db.commit()
    return {"ok": True, "status": n.status}


# ── exports ─────────────────────────────────────────────────────────────────
def _fmt(v, unit):
    if v is None:
        return "Cannot be computed"
    if unit == "flag":
        return "Yes" if v else "No"
    if unit == "%":
        return f"{num(v, 2, trim=False)}%"
    if unit == "INR":
        return fmt_inr(v)
    if abs(v) >= 1000:
        return f"{num(v, 0)} {unit}"
    return f"{num(v, 2, trim=False)} {unit}"


@router.get("/brsr/export.pdf")
async def export_pdf(fy: str | None = None, ctx: EsgCtx = Depends(require_esg("ESG.REPORT")), db: AsyncSession = Depends(get_db)):
    from fpdf import FPDF

    data = await brsr(fy=fy, ctx=ctx, db=db)
    fys = data["fys"]
    pdf = FPDF(format="A4", orientation="L")
    pdf.set_auto_page_break(True, 12)
    pdf.add_page()
    font = "Helvetica"

    def t(s: str) -> str:
        return (s or "").replace("—", "-").replace("–", "-").replace("₹ ", "Rs ").replace("₹", "Rs ").replace("×", "x").replace("÷", "/").replace("≥", ">=").encode("latin-1", "replace").decode("latin-1")

    def grid(title: str, head: list[str], rows: list[list[str]], first: float = 70.0) -> None:
        """A BRSR table: the first column for the row label, the rest shared out."""
        width = pdf.w - pdf.l_margin - pdf.r_margin
        rest = (width - first) / max(1, len(head) - 1)
        pdf.set_font(font, "I", 7.5)
        pdf.cell(0, 4.5, t(title), new_x="LMARGIN", new_y="NEXT")
        pdf.set_font(font, "B", 6.5)
        h = 4.2
        y0 = pdf.get_y()
        x = pdf.l_margin
        lines = max(1, *[len(pdf.multi_cell(first if i == 0 else rest, 3.2, t(c), dry_run=True, output="LINES")) for i, c in enumerate(head)])
        for i, c in enumerate(head):
            w = first if i == 0 else rest
            pdf.set_xy(x, y0)
            pdf.multi_cell(w, 3.2, t(c), border=0)
            x += w
        pdf.set_xy(pdf.l_margin, y0 + lines * 3.2 + 0.6)
        pdf.set_font(font, "", 7)
        for row in rows:
            for i, c in enumerate(row):
                pdf.cell(first if i == 0 else rest, h, t(c), border="T", align="L" if i == 0 else "R")
            pdf.ln(h)
        pdf.ln(1.5)

    def table_rows(r: dict, fy_: str) -> tuple[list[str], list[list[str]]]:
        tab = r["table"]
        by = {f["resultCode"]: (f["byFy"] or {}).get(fy_) for f in r["figures"] if f["kind"] == "METRIC"}
        head = [""] + [c["label"] for c in tab["cols"]]
        rows = []
        for row in tab["rows"]:
            line = [row["label"]]
            for c in tab["cols"]:
                cell = row["cells"].get(c["key"])
                fig = by.get(cell["code"]) if cell else None
                line.append("" if cell is None else "-" if not fig or not fig["computable"] else _fmt(fig["value"], fig["unit"]).replace(" count", ""))
            rows.append(line)
        return head, rows

    pdf.set_font(font, "B", 16)
    pdf.cell(0, 10, t(f"Business Responsibility & Sustainability Report - {ctx.setting.companyName}"), new_x="LMARGIN", new_y="NEXT")
    pdf.set_font(font, "", 10)
    pdf.cell(0, 6, t(f"Reporting year {fys[-1]}  |  CIN {ctx.setting.cin}  |  Comparatives: {', '.join(fys[:-1]) or 'none'}  |  "
                     f"{'All months locked' if data['fyLocked'] else 'PROVISIONAL - not all months locked'}"), new_x="LMARGIN", new_y="NEXT")
    pdf.cell(0, 6, t(("Sample data for a fictional company. " if ctx.setting.isDemo else "")
                     + "Every figure can be traced to its source records in the ESG portal."), new_x="LMARGIN", new_y="NEXT")
    pdf.ln(2)
    pdf.set_font(font, "B", 12)
    pdf.cell(0, 8, "BRSR Core - assurance attributes", new_x="LMARGIN", new_y="NEXT")
    pdf.set_font(font, "", 9)
    for a in data["core"]["attributes"]:
        pdf.set_font(font, "B", 9)
        pdf.cell(0, 6, t(f"Attribute {a['attribute']} - {a['title']}"), new_x="LMARGIN", new_y="NEXT")
        pdf.set_font(font, "", 9)
        for f in a["figures"]:
            pdf.cell(150, 5, t("   " + f["label"]))
            pdf.cell(0, 5, t(_fmt(f["value"], f["unit"]) if f["computable"] else (f["note"] or "Cannot be computed")), new_x="LMARGIN", new_y="NEXT")
    for key in sorted(data["sections"]):
        pdf.add_page()
        pdf.set_font(font, "B", 12)
        if key == "A":
            title = "Section A - General disclosures"
        elif key == "B":
            title = "Section B - Management and process disclosures"
        else:
            title = f"Section C - Principle {key.split('.', 1)[1].lstrip('P')}"
        pdf.cell(0, 8, t(title), new_x="LMARGIN", new_y="NEXT")
        if key == "B" and data.get("policyMatrix"):
            # Section B questions 1 to 12 in order: Yes / No questions as a table by principle, the rest in words.
            pm = data["policyMatrix"]
            ps = pm["principles"]
            pdf.set_font(font, "I", 7.5)
            pdf.multi_cell(0, 4.5, t(f"Policy and management processes ({pm['fy']}): questions 1 to 4, 10 and 11 from the policy register, "
                                     "the rest from the Section B answers."), new_x="LMARGIN", new_y="NEXT")
            batch: list[dict] = []

            def flush_b() -> None:
                if batch:
                    grid("", ["Question", *ps], [[f"{r['key']}. {r.get('short') or r['label']}", *[r["cells"][p]["value"] for p in ps]]
                                                 for r in batch], first=110.0)
                    batch.clear()

            for row in pm["rows"]:
                company = row.get("scope") == "company"
                if row.get("kind") == "yesno" and not company:
                    batch.append(row)
                    named = [f"{p}: {row['cells'][p]['detail']}" for p in ps if row["cells"][p].get("detail")]
                    if named:
                        flush_b()
                        pdf.set_font(font, "", 7)
                        pdf.multi_cell(0, 4, t(f"   {row['key']}. Agency - " + "; ".join(named)), new_x="LMARGIN", new_y="NEXT")
                        pdf.ln(1)
                    continue
                flush_b()
                pdf.set_font(font, "B", 7.5)
                pdf.multi_cell(0, 4, t(f"{row['key']}. {row['label']}"), new_x="LMARGIN", new_y="NEXT")
                pdf.set_font(font, "", 7.5)
                if company:
                    pdf.multi_cell(0, 4, t(row.get("value") or "-"), new_x="LMARGIN", new_y="NEXT")
                    if row.get("detail"):
                        pdf.multi_cell(0, 4, t(row["detail"]), new_x="LMARGIN", new_y="NEXT")
                elif len({row["cells"][p]["value"] for p in ps}) == 1 and not any(row["cells"][p].get("detail") for p in ps):
                    pdf.multi_cell(0, 4, t(f"   {ps[0]} to {ps[-1]}: {row['cells'][ps[0]]['value']}"), new_x="LMARGIN", new_y="NEXT")
                else:
                    for p in ps:
                        c = row["cells"][p]
                        pdf.multi_cell(0, 4, t(f"   {p}: {c['value']}" + (f" ({c['detail']})" if c.get("detail") else "")),
                                       new_x="LMARGIN", new_y="NEXT")
                pdf.ln(1.5)
            flush_b()
        for r in data["sections"][key]:
            pdf.set_font(font, "B", 9)
            pdf.multi_cell(0, 5, t(f"{r['code']}  {r['title']}  [{r['indicatorClass'] or ''}{' | Core ' + str(r['coreAttribute']) if r['isCore'] else ''}]"),
                           new_x="LMARGIN", new_y="NEXT")
            pdf.set_font(font, "", 8)
            shown: set[str] = set()
            if r.get("table"):
                for y in reversed(fys[-2:]):
                    head, rows = table_rows(r, y)
                    grid(f"{r['table']['title']} - {y}", head, rows)
                shown = {c["code"] for row in r["table"]["rows"] for c in row["cells"].values()}
                if r["table"].get("note"):
                    pdf.set_font(font, "I", 7)
                    pdf.multi_cell(0, 4, t("   " + r["table"]["note"]), new_x="LMARGIN", new_y="NEXT")
                    pdf.set_font(font, "", 8)
            for f in r["figures"]:
                if f["resultCode"] in shown:
                    continue
                if f["kind"] == "NARRATIVE":
                    txt = (f["byFy"].get(fys[-1]) or {}).get("text") or "(narrative not yet approved)"
                    pdf.multi_cell(0, 4.5, t("   " + txt), new_x="LMARGIN", new_y="NEXT")
                    continue
                cells = []
                for y in fys:
                    c = f["byFy"].get(y)
                    cells.append(f"{y}: " + (_fmt(c["value"], c["unit"]) if c and c["computable"] else "Cannot be computed"))
                pdf.multi_cell(0, 4.5, t(f"   {f['label']} - " + "   |   ".join(cells)), new_x="LMARGIN", new_y="NEXT")
    content = bytes(pdf.output())
    await audit(db, ctx.partition, ctx.user, "BRSR_EXPORT_PDF", "BRSR", None, {"fy": fys[-1]})
    await db.commit()
    return Response(content, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="BRSR-{fys[-1].replace(" ", "")}.pdf"'})


async def _xbrl(db, ctx, fy):
    data = await brsr(fy=fy, ctx=ctx, db=db)
    facts = []
    seen = set()
    for r in data["rows"]:
        for f in r["figures"]:
            if f["kind"] != "METRIC":
                continue
            for y, c in f["byFy"].items():
                k = (f["resultCode"], y)
                if c is None or k in seen:
                    continue
                seen.add(k)
                facts.append({"resultCode": f["resultCode"], "fy": y, "value": c["value"], "unit": c["unit"]})
    xml, xsd, version = build_instance(cin=ctx.setting.cin or "UNKNOWN", company=ctx.setting.companyName, fys=data["fys"], facts=facts,
                                       entry_setting=ctx.setting.xbrlEntryPoint, element_map=company_map(ctx.setting.settingsJson))
    return data, xml, xsd, version


@router.get("/brsr/filing-readiness")
async def filing_readiness(fy: str | None = None, ctx: EsgCtx = Depends(require_esg(None)), db: AsyncSession = Depends(get_db)):
    """Whether the BRSR can be filed as it stands, and what is missing: the content (narratives, placeholders,
    Core completeness, bills, assessor queries) and the XBRL package (year locked, CIN, taxonomy, element map)."""
    if not (ctx.has("ESG.REPORT") or ctx.has("ESG.ADMIN")):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Missing permission 'ESG.REPORT'")
    data = await brsr(fy=fy, ctx=ctx, db=db)
    fy_ = data["fys"][-1]
    codes = {f["resultCode"] for r in data["rows"] for f in r["figures"] if f["kind"] == "METRIC" and any(c is not None for c in f["byFy"].values())}
    pkg = readiness(setting=ctx.setting.xbrlEntryPoint, cin=ctx.setting.cin, fy_locked=bool(data.get("fyLocked")), result_codes=codes,
                    company=company_map(ctx.setting.settingsJson))
    content = await _content_checks(db, ctx, data)
    checks = content + pkg["checks"]
    return {"fy": fy_, "lastVersion": ctx.setting.xbrlTaxonomyVersion,
            "lastExportAt": ctx.setting.xbrlLastExportAt.isoformat() if ctx.setting.xbrlLastExportAt else None,
            **pkg, "checks": checks, "ready": all(c["ok"] for c in checks), "contentReady": all(c["ok"] for c in content)}


def _plural(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else (many or one + 's')}"


async def _content_checks(db: AsyncSession, ctx: EsgCtx, data: dict) -> list[dict]:
    """What in the report itself is not ready to file."""
    import json

    from ..access import fy_bounds, months_between
    from ..assurance_counts import query_counts
    from ..dq import missing_evidence
    from ..frameworks import has_placeholder

    fy_ = data["fys"][-1]
    narr = [r for r in data["rows"] if r["valueKind"] == "NARRATIVE"]
    unwritten = [r["code"] for r in narr if r["coverage"] != "FULL"]
    holders = sorted({r["code"] for r in narr for f in r["figures"] if f["kind"] == "NARRATIVE"
                      and has_placeholder((f["byFy"].get(fy_) or {}).get("text"))})
    if data.get("policyMatrix") and has_placeholder(json.dumps(data["policyMatrix"], ensure_ascii=False)):
        holders.append("Section B")
    core = data.get("core") or {}
    core_open = [a for a in core.get("attributes", []) if a["status"] != "COMPLETE"]
    no_bill = await missing_evidence(db, ctx.partition, months_between(*fy_bounds(fy_)))
    q = await query_counts(db, ctx.partition)
    return [
        {"key": "narratives", "ok": not unwritten, "label": "Narratives approved for this year",
         "detail": "Every narrative disclosure is written and approved for this year." if not unwritten
         else f"{_plural(len(unwritten), 'narrative disclosure')} not approved for {fy_}.", "items": unwritten[:50]},
        {"key": "placeholders", "ok": not holders, "label": "No placeholder text",
         "detail": "No text still holds a placeholder." if not holders
         else f"{_plural(len(holders), 'disclosure')} still {'holds' if len(holders) == 1 else 'hold'} placeholder text, such as a “to be decided” note or an [insert …] marker.",
         "items": holders[:50]},
        {"key": "core", "ok": bool(core.get("attributes")) and not core_open, "label": "BRSR Core complete",
         "detail": "All nine Core attributes are complete." if core.get("attributes") and not core_open
         else f"{_plural(len(core_open), 'Core attribute')} not complete: " + ", ".join(str(a["attribute"]) for a in core_open[:9]) + ".",
         "items": [a["attribute"] for a in core_open]},
        {"key": "evidence", "ok": not no_bill, "label": "Every billed value has its bill",
         "detail": "Every value that needs a bill has one attached." if not no_bill
         else f"{_plural(len(no_bill), 'value')} of {fy_} {'needs' if len(no_bill) == 1 else 'need'} a bill and {'has' if len(no_bill) == 1 else 'have'} none attached."},
        {"key": "queries", "ok": q.open == 0, "label": "No open assessor queries",
         "detail": "No assessor query is waiting for the company." if q.open == 0
         else f"{_plural(q.open, 'assessor query', 'assessor queries')} waiting for an answer."},
    ]


@router.get("/brsr/export.xbrl")
async def export_xbrl(fy: str | None = None, ctx: EsgCtx = Depends(require_esg("ESG.REPORT")), db: AsyncSession = Depends(get_db)):
    data, xml, _xsd, version = await _xbrl(db, ctx, fy)
    s = await db.get(M.EsgTenantSetting, ctx.setting.id)
    s.xbrlTaxonomyVersion = version
    s.xbrlLastExportAt = datetime.now(timezone.utc)
    await audit(db, ctx.partition, ctx.user, "BRSR_EXPORT_XBRL", "BRSR", None, {"fy": data["fys"][-1], "taxonomyVersion": version})
    await db.commit()
    return Response(xml, media_type="application/xml", headers={
        "Content-Disposition": f'attachment; filename="BRSR-{data["fys"][-1].replace(" ", "")}.xml"', "X-Xbrl-Taxonomy-Version": version})


@router.get("/brsr/brsr-portal.xsd")
@router.get("/brsr/esg-brsr-demo.xsd", include_in_schema=False)  # the address exports made before the rename point at
async def export_xsd(fy: str | None = None, ctx: EsgCtx = Depends(require_esg("ESG.REPORT")), db: AsyncSession = Depends(get_db)):
    _d, _xml, xsd, _v = await _xbrl(db, ctx, fy)
    return Response(xsd, media_type="application/xml")


@router.get("/brsr/xbrl/element-template.csv")
async def element_template(fy: str | None = None, ctx: EsgCtx = Depends(require_esg(None)), db: AsyncSession = Depends(get_db)):
    """Every figure the XBRL export carries, with the element already mapped, for the company to fill in
    from the SEBI BRSR taxonomy and load in Settings."""
    if not (ctx.has("ESG.REPORT") or ctx.has("ESG.ADMIN")):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Missing permission 'ESG.REPORT'")
    data = await brsr(fy=fy, ctx=ctx, db=db)
    mapped = (company_map(ctx.setting.settingsJson) or {}).get("elements") or {}
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["resultCode", "element", "figure", "unit", "disclosures"])
    seen: dict[str, list] = {}
    for r in data["rows"]:
        for f in r["figures"]:
            if f["kind"] == "METRIC" and f.get("resultCode"):
                row = seen.setdefault(f["resultCode"], [f["resultCode"], mapped.get(f["resultCode"], ""), f["label"], f.get("unit") or "", []])
                if r["code"] not in row[4]:
                    row[4].append(r["code"])
    for row in sorted(seen.values()):
        w.writerow([*row[:4], " ".join(row[4])])
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="BRSR-element-map-{data["fys"][-1].replace(" ", "")}.csv"'})


@router.get("/brsr/export.csv")
async def export_csv(fy: str | None = None, ctx: EsgCtx = Depends(require_esg("ESG.REPORT")), db: AsyncSession = Depends(get_db)):
    data = await brsr(fy=fy, ctx=ctx, db=db)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Code", "Disclosure", "Class", "Core attribute", "Figure", "FY", "Value", "Unit", "Status", "Sources", "Result id"])
    for r in data["rows"]:
        for f in r["figures"]:
            if f["kind"] != "METRIC":
                continue
            for y, c in f["byFy"].items():
                w.writerow([r["code"], r["title"], r["indicatorClass"], r["coreAttribute"] or "", f["label"], y,
                            "" if not c or c["value"] is None else c["value"], c["unit"] if c else "",
                            "OK" if c and c["computable"] else "CANNOT_BE_COMPUTED", ";".join(c["sources"]) if c else "", c["resultId"] if c else ""])
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="BRSR-{data["fys"][-1].replace(" ", "")}.csv"'})


# ── F9: Scope 3 ─────────────────────────────────────────────────────────────
@router.get("/scope3")
async def scope3(fy: str | None = None, ctx: EsgCtx = Depends(require_esg("ESG.READ")), db: AsyncSession = Depends(get_db)):
    fy = fy or await _default_fy(db, ctx.partition)
    run_id = (await runs_for_fys(db, ctx.partition, [fy])).get(fy)
    cats = []
    total = None
    if run_id:
        res = {r.resultCode: r for r in (await db.execute(select(M.EsgCalcResult).options(*_LIGHT).where(
            M.EsgCalcResult.runId == run_id, M.EsgCalcResult.fy == fy, M.EsgCalcResult.periodMonth.is_(None), M.EsgCalcResult.plantId.is_(None),
            (M.EsgCalcResult.resultCode.like("GHG_S3_%")) | (M.EsgCalcResult.resultCode.like("S3_DQI_%"))))).scalars()}
        for code in ("GHG_S3_C1", "GHG_S3_C3", "GHG_S3_C4", "GHG_S3_C5", "GHG_S3_C6", "GHG_S3_C7", "GHG_S3_C9", "GHG_S3_C12"):
            r = res.get(code)
            dq = res[f"S3_DQI_C{code.split('_C')[1]}"].value if f"S3_DQI_C{code.split('_C')[1]}" in res else None  # engine 2
            if dq is None and r and r.note and "DQ score" in r.note:
                try:
                    dq = float(r.note.split("DQ score ")[1].split()[0].rstrip("."))
                except Exception:  # noqa: BLE001
                    dq = None
            cats.append({"code": code, "category": int(code.split("_C")[1]), "label": result_label(code),
                         "resultId": r.id if r else None, "value": r.value if r else None, "computable": bool(r and r.computable),
                         "method": "SPEND_BASED + SUPPLIER_SPECIFIC" if code == "GHG_S3_C1" else "ACTIVITY_BASED",
                         "methodText": S3_METHODS[code], "dqScore": dq, "note": r.note if r else None})
        total = res.get("GHG_S3_TOTAL")
    overrides = (await db.execute(select(M.ValueChainPartner).where(M.ValueChainPartner.partition == ctx.partition, M.ValueChainPartner.fyLabel == fy,
                                                                   M.ValueChainPartner.scope3EmissionsTco2e.is_not(None)))).scalars().all()
    return {"fy": fy, "runId": run_id, "categories": cats,
            "total": {"value": total.value, "resultId": total.id, "note": total.note, "computable": total.computable} if total else None,
            "dqScale": "1 = supplier-specific / primary data (best) … 5 = spend-based estimate only",
            "supplierOverrides": [{"partnerId": p.id, "code": p.code, "name": p.name, "category": p.category,
                                   "scope3Category": 1 if p.side == "UPSTREAM" else None, "spendInr": p.spendInr,
                                   "tco2e": p.scope3EmissionsTco2e} for p in overrides]}
