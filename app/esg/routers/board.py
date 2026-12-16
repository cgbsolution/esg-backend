"""Board paper (WS5), behind ``ff_board_v2``: the paper, an AI rewording of its headline that is shown
only when every number in it is one of the facts', the board pack PDF, and the same split for one site.

Reading needs ESG.EXEC or ESG.READ, like the board dashboard. Asking for a rewording needs ESG.EXEC
and AI switched on; every request is logged in ``EsgAiCall`` by the AI client and kept in
``EsgBoardNarrative`` whether or not it was shown. Each pack exported is kept in ``EsgBoardPack``
with its SHA-256 and the runs it used, and audited.
"""

from __future__ import annotations

import hashlib
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import get_db
from app.esg.committed import committed
from app.models._base import gen_id

from ..access import EsgCtx, audit, require_esg
from ..ai.client import AiError, ask
from ..board import narrative as N
from ..board import pack as P
from ..board import service as S
from ..common import site_map, user_names
from ..flags import need_flag
from ..models_board import EsgBoardNarrative, EsgBoardPack
from .reporting import _default_fy

FLAG = "ff_board_v2"
FY_PATTERN = r"^FY \d{4}-\d{2}$"
PROVIDERS = ("mock", "anthropic")
router = APIRouter(prefix="/api/esg/board", tags=["esg-board"])
Basis = Literal["TURNOVER", "PRODUCTION"]


async def _ctx(ctx: EsgCtx = Depends(require_esg(None))) -> EsgCtx:
    if not (ctx.has("ESG.EXEC") or ctx.has("ESG.READ")):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Missing permission 'ESG.EXEC'")
    need_flag(ctx, FLAG)
    return ctx


async def _fy(db: AsyncSession, ctx: EsgCtx, fy: str | None) -> str:
    return fy or await _default_fy(db, ctx.partition)


@router.get("/paper")
async def paper(fy: str | None = Query(None, pattern=FY_PATTERN), compare: str | None = Query(None, pattern=FY_PATTERN),
                basis: Basis = "TURNOVER", ctx: EsgCtx = Depends(_ctx), db: AsyncSession = Depends(get_db)):
    out = await S.paper(db, ctx.partition, ctx.setting.companyName, await _fy(db, ctx, fy), compare, basis)
    out["canPolish"] = ctx.has("ESG.EXEC") and bool(ctx.setting.aiEnabled) and ctx.setting.aiProvider in PROVIDERS
    out["aiEnabled"] = bool(ctx.setting.aiEnabled)
    out["packs"] = await _packs(db, ctx.partition, out["fy"])
    return out


class PolishIn(BaseModel):
    fy: str | None = Field(None, pattern=FY_PATTERN)
    compare: str | None = Field(None, pattern=FY_PATTERN)
    basis: Basis = "TURNOVER"


@router.post("/narrative/polish")
@committed
async def polish(body: PolishIn, ctx: EsgCtx = Depends(_ctx), db: AsyncSession = Depends(get_db)):
    """Ask the AI to reword the headline from the facts. The reworded text is shown only if every number
    in it is one of the facts' and it is three to five sentences; otherwise the template stays."""
    if not ctx.has("ESG.EXEC"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Rewording the headline needs the executive dashboards permission.")
    if not ctx.setting.aiEnabled:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "AI assistance is turned off for this organisation (ESG settings).")
    if ctx.setting.aiProvider not in PROVIDERS:
        raise HTTPException(status.HTTP_409_CONFLICT, "Rewording needs the Claude provider or the offline one. Change the AI provider in Settings.")
    fy = await _fy(db, ctx, body.fy)
    p = await S.paper(db, ctx.partition, ctx.setting.companyName, fy, body.compare, body.basis)
    n = p["narrative"]
    facts, tmpl = n["facts"], n["template"]
    run = next((r for r in p["runs"] if r["fy"] == fy), None)
    row = EsgBoardNarrative(id=gen_id(), partition=ctx.partition, fy=fy, compareFy=p["compareFy"], basis=body.basis,
                            runId=run and run["runId"], runHash=run and run["runHash"], facts=facts, factsHash=n["factsHash"],
                            template=tmpl, shown="TEMPLATE", unknownNumbers=[], provider=ctx.setting.aiProvider, createdById=ctx.user.id)
    try:
        ans = await ask(N.POLISH, partition=ctx.partition, provider=ctx.setting.aiProvider, text=N.prompt_text(facts, tmpl),
                        context={"facts": facts, "draft": tmpl}, user_id=ctx.user.id, ref=("EsgBoardNarrative", row.id))
        row.aiCallId = ans.call_id
        text = ans.data.get("text") if isinstance(ans.data, dict) else None
        row.polished = text if isinstance(text, str) else None
        ok, unknown, reason = N.check(row.polished or "", facts, template_text=tmpl)
        if ok:
            row.shown = "POLISHED"
        else:
            row.rejected, row.unknownNumbers = reason, unknown
    except AiError as e:
        row.rejected = f"The AI gave no usable answer: {e}"
    db.add(row)
    await db.flush()
    await audit(db, ctx.partition, ctx.user, "BOARD_NARRATIVE_POLISH", "EsgBoardNarrative", row.id,
                {"fy": fy, "compareFy": p["compareFy"], "basis": body.basis, "shown": row.shown, "unknownNumbers": row.unknownNumbers,
                 "aiCallId": row.aiCallId, "factsHash": row.factsHash})
    out = S.narrative_out(facts, row.factsHash, row)
    out["accepted"] = row.shown == "POLISHED"
    return out


async def _packs(db: AsyncSession, partition: str, fy: str) -> list[dict]:
    rows = (await db.execute(select(EsgBoardPack).where(EsgBoardPack.partition == partition, EsgBoardPack.fy == fy)
                             .order_by(EsgBoardPack.createdAt.desc()).limit(10))).scalars().all()
    names = await user_names(db, {r.createdById for r in rows})
    return [{"id": r.id, "fy": r.fy, "compareFy": r.compareFy, "basis": r.basis, "sha256": r.sha256, "bytes": r.bytes, "pages": r.pages,
             "narrativeShown": r.narrativeShown, "scenarios": len(r.scenarioIds or []), "createdAt": r.createdAt.isoformat() if r.createdAt else None,
             "createdBy": names.get(r.createdById)} for r in rows]


@router.get("/pack.pdf")
@committed
async def pack(fy: str | None = Query(None, pattern=FY_PATTERN), compare: str | None = Query(None, pattern=FY_PATTERN),
               basis: Basis = "TURNOVER", ctx: EsgCtx = Depends(_ctx), db: AsyncSession = Depends(get_db)):
    fy = await _fy(db, ctx, fy)
    p = await S.paper(db, ctx.partition, ctx.setting.companyName, fy, compare, basis)
    if not p["runs"]:
        raise HTTPException(status.HTTP_409_CONFLICT, f"{fy} has no issued calculation run yet. Run a final calculation first.")
    content, pages = P.render(p, ctx.user.name)
    sha = hashlib.sha256(content).hexdigest()
    row = EsgBoardPack(id=gen_id(), partition=ctx.partition, fy=fy, compareFy=p["compareFy"], basis=basis,
                       runs=[{k: r[k] for k in ("fy", "runId", "runHash", "kind")} for r in p["runs"]],
                       scenarioIds=[s["id"] for s in p["scenarios"]], narrativeId=p["narrative"].get("narrativeId"),
                       narrativeShown=p["narrative"]["shown"], sha256=sha, bytes=len(content), pages=pages, createdById=ctx.user.id)
    db.add(row)
    await db.flush()
    await audit(db, ctx.partition, ctx.user, "BOARD_PACK_EXPORT", "EsgBoardPack", row.id,
                {"fy": fy, "compareFy": p["compareFy"], "basis": basis, "sha256": sha, "runs": [r["runHash"] for r in p["runs"]],
                 "scenarios": row.scenarioIds, "narrative": row.narrativeShown})
    name = f"board-pack-{fy.replace(' ', '')}.pdf"
    return Response(content, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="{name}"', "X-Board-Pack-Sha256": sha, "X-Board-Pack-Id": row.id})


@router.get("/site")
async def site(plantId: str | None = None, fy: str | None = Query(None, pattern=FY_PATTERN), compare: str | None = Query(None, pattern=FY_PATTERN),
               ctx: EsgCtx = Depends(_ctx), db: AsyncSession = Depends(get_db)):
    sm = await site_map(db, ctx.partition)
    if plantId is None:
        allowed = [pid for pid in sm if ctx.can_see_site(pid)]
        if not allowed:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "No site is assigned to your ESG scope.")
        plantId = ctx.user.plantId if ctx.user.plantId in allowed else allowed[0]
    if not ctx.can_see_site(plantId):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This site is outside your ESG scope.")
    if plantId not in sm:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Site not found")
    return await S.site_paper(db, ctx.partition, plantId, await _fy(db, ctx, fy), compare)
