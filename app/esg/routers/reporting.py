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
from ..calc import S3_METHODS
from ..catalog import CORE_ATTRIBUTES, RESULTS
from ..common import result_label, user_names
from ..formatting import num
from ..frameworks import FRAMEWORK_LABELS, NARRATIVE_SLOTS, framework_view, runs_for_fys
from ..units import fmt_inr
from ..social import catalog as SC
from ..social.policies import policy_matrix
from ..xbrl import build_instance, readiness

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
    attrs = []
    for n, (title, codes) in CORE_ATTRIBUTES.items():
        figs = []
        for c in codes:
            r = res.get(c)
            figs.append({"resultCode": c, "label": result_label(c), "unit": RESULTS[c][1],
                         "resultId": r.id if r else None, "value": r.value if r else None,
                         "computable": bool(r and r.computable),
                         "note": (r.note if r else "Cannot be computed — not calculated yet."),
                         "recalculated": c in flags})
        attrs.append({"attribute": n, "title": title, "figures": figs,
                      "status": "COMPLETE" if all(f["computable"] for f in figs) else ("PARTIAL" if any(f["computable"] for f in figs) else "CANNOT_BE_COMPUTED")})
    return {"fy": fy, "runId": run_id, "attributes": attrs}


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
        return (s or "").replace("—", "-").replace("–", "-").replace("₹", "Rs ").replace("×", "x").replace("÷", "/").replace("≥", ">=").encode("latin-1", "replace").decode("latin-1")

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
    pdf.cell(0, 6, t("Synthetic demo data. Every figure can be traced to its source records in the ESG portal."), new_x="LMARGIN", new_y="NEXT")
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
            pm = data["policyMatrix"]
            grid(f"Policy and management processes, from the policy register ({pm['fy']})", ["Disclosure question", *pm["principles"]],
                 [[f"{row['key']}. {row['label']}", *[row["cells"][p]["value"] for p in pm["principles"]]] for row in pm["rows"]], first=110.0)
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
                                       entry_setting=ctx.setting.xbrlEntryPoint)
    return data, xml, xsd, version


@router.get("/brsr/filing-readiness")
async def filing_readiness(fy: str | None = None, ctx: EsgCtx = Depends(require_esg("ESG.ADMIN")), db: AsyncSession = Depends(get_db)):
    """For admins: whether the next XBRL export can be filed as it stands, and what is missing."""
    data = await brsr(fy=fy, ctx=ctx, db=db)
    codes = {f["resultCode"] for r in data["rows"] for f in r["figures"] if f["kind"] == "METRIC" and any(c is not None for c in f["byFy"].values())}
    return {"fy": data["fys"][-1], "lastVersion": ctx.setting.xbrlTaxonomyVersion,
            **readiness(setting=ctx.setting.xbrlEntryPoint, cin=ctx.setting.cin, fy_locked=bool(data.get("fyLocked")), result_codes=codes)}


@router.get("/brsr/export.xbrl")
async def export_xbrl(fy: str | None = None, ctx: EsgCtx = Depends(require_esg("ESG.REPORT")), db: AsyncSession = Depends(get_db)):
    data, xml, _xsd, version = await _xbrl(db, ctx, fy)
    s = await db.get(M.EsgTenantSetting, ctx.setting.id)
    s.xbrlTaxonomyVersion = version
    await audit(db, ctx.partition, ctx.user, "BRSR_EXPORT_XBRL", "BRSR", None, {"fy": data["fys"][-1], "taxonomyVersion": version})
    await db.commit()
    return Response(xml, media_type="application/xml", headers={
        "Content-Disposition": f'attachment; filename="BRSR-{data["fys"][-1].replace(" ", "")}.xml"', "X-Xbrl-Taxonomy-Version": version})


@router.get("/brsr/esg-brsr-demo.xsd")
async def export_xsd(fy: str | None = None, ctx: EsgCtx = Depends(require_esg("ESG.REPORT")), db: AsyncSession = Depends(get_db)):
    _d, _xml, xsd, _v = await _xbrl(db, ctx, fy)
    return Response(xsd, media_type="application/xml")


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
