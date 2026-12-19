"""Copilot v2 (WS8C): answers from read-only look-ups, every figure cited.

Needs ``ff_copilot_v2``, AI switched on, and ESG.COPILOT or ESG.ASSURE (an assessor's look-ups see
locked periods only). Suppliers sign in elsewhere and never reach this. Each turn is logged in
``EsgAiCall`` by the AI client and kept in ``EsgCopilotTurn`` with what the check removed.
"""

from __future__ import annotations

import calendar
import logging
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import get_db
from app.esg.committed import committed
from app.models._base import gen_id

from .. import models as M
from ..access import EsgCtx, audit, require_esg
from ..ai.client import AiError, Tool, tool_loop
from ..ai.prompts.copilot import ANSWER, SUGGESTED
from ..common import site_map
from ..copilot import offline as _offline  # noqa: F401  registers the offline stand-in
from ..copilot.facts import Facts, check
from ..copilot.tools import Toolbox
from ..flags import need_flag
from ..models_analytics import EsgCopilotTurn
from ..quality import service as quality

router = APIRouter(prefix="/api/esg/copilot/v2", tags=["esg-copilot"])
FLAG = "ff_copilot_v2"
PROVIDERS = ("mock", "anthropic")
log = logging.getLogger(__name__)


async def _ctx(ctx: EsgCtx = Depends(require_esg(None))) -> EsgCtx:
    if not (ctx.has("ESG.COPILOT") or ctx.has("ESG.ASSURE")):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "The Copilot needs the Copilot permission.")
    need_flag(ctx, FLAG)
    return ctx


def _provider(ctx: EsgCtx) -> str:
    if not ctx.setting.aiEnabled:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "AI assistance is turned off for this organisation (ESG settings).")
    if ctx.setting.aiProvider not in PROVIDERS:
        raise HTTPException(status.HTTP_409_CONFLICT, "The Copilot needs the Claude provider or the offline one. Change the AI provider in Settings.")
    return ctx.setting.aiProvider


def _safe(t: Tool, facts: Facts) -> Tool:
    """A look-up that fails says so to the model instead of ending the answer. Whatever a look-up
    returns is kept for the check."""
    async def run(args: dict) -> dict:
        try:
            out = await t.run(args)
        except Exception:  # noqa: BLE001
            log.exception("copilot tool %s failed", t.name)
            return {"error": f"The {t.name} look-up failed."}
        facts.absorb(out)
        return out
    return Tool(t.name, t.description, t.schema, run)


async def _months(db: AsyncSession, ctx: EsgCtx) -> tuple[str, str]:
    """Names of the latest closed month, and of the first month not closed that has blockers (else the first not closed)."""
    ps = (await db.execute(select(M.EsgReportingPeriod).where(
        M.EsgReportingPeriod.partition == ctx.partition, M.EsgReportingPeriod.periodMonth <= date.today().replace(day=1))
        .order_by(M.EsgReportingPeriod.periodMonth))).scalars().all()
    shut = [p.periodMonth for p in ps if p.status in (M.PERIOD_LOCKED, M.PERIOD_RESTATED)]
    after = [p.periodMonth for p in ps if p.status in (M.PERIOD_OPEN, M.PERIOD_IN_REVIEW) and (not shut or p.periodMonth > shut[-1])]
    issues = set((await db.execute(select(M.EsgDataQualityIssue.periodMonth).where(
        M.EsgDataQualityIssue.partition == ctx.partition, M.EsgDataQualityIssue.status == M.DQ_OPEN,
        M.EsgDataQualityIssue.severity == M.SEV_BLOCKER))).scalars())
    issues |= set(await quality.open_blocks_by_month(db, ctx.partition))
    held = next((m for m in after if m in issues), after[0] if after else shut[-1] if shut else date.today())
    closed = shut[-1] if shut else held
    return calendar.month_name[closed.month], calendar.month_name[held.month]


async def _suggestions(db: AsyncSession, ctx: EsgCtx) -> list[str]:
    """The shipped questions, about this company's fifth site, its latest closed month and the month held back now."""
    codes = sorted(s["code"] for pid, s in (await site_map(db, ctx.partition)).items() if ctx.can_see_site(pid))
    site = next((c for c in codes if c.endswith("-S05")), next((c for c in codes if "-S" in c), codes[0] if codes else "S05"))
    closed, held = await _months(db, ctx)
    qs = [q.format(site=site, closed=closed, open=held) for q in SUGGESTED]
    if ctx.has("ESG.ASSURE") and not ctx.has("ESG.READ"):
        qs = [q for q in qs if "supplier" not in q.lower() and "close" not in q.lower()]
    return qs


@router.get("/suggestions")
async def suggestions(ctx: EsgCtx = Depends(_ctx), db: AsyncSession = Depends(get_db)):
    return {"questions": await _suggestions(db, ctx), "provider": ctx.setting.aiProvider if ctx.setting.aiEnabled else None,
            "aiEnabled": ctx.setting.aiEnabled, "assessor": ctx.has("ESG.ASSURE") and not ctx.has("ESG.READ")}


class AskIn(BaseModel):
    question: str = Field(min_length=3, max_length=500)
    conversationId: str | None = Field(None, max_length=64)


def _turn_out(t: EsgCopilotTurn) -> dict:
    return {"id": t.id, "conversationId": t.conversationId, "question": t.question, "answer": t.answer, "citations": t.citations,
            "removed": t.removed, "tools": t.tools, "provider": t.provider, "status": t.status,
            "createdAt": t.createdAt.isoformat() if t.createdAt else None}


async def _history(db: AsyncSession, ctx: EsgCtx, cid: str) -> list[EsgCopilotTurn]:
    T = EsgCopilotTurn
    return list((await db.execute(select(T).where(T.partition == ctx.partition, T.conversationId == cid, T.userId == ctx.user.id)
                                  .order_by(T.createdAt))).scalars())


@router.post("/ask")
@committed
async def ask(body: AskIn, ctx: EsgCtx = Depends(_ctx), db: AsyncSession = Depends(get_db)):
    provider = _provider(ctx)
    cid = body.conversationId or gen_id()
    earlier = await _history(db, ctx, cid) if body.conversationId else []
    if body.conversationId and not earlier:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown conversation")
    history: list[dict] = []
    for t in earlier[-6:]:
        if t.status == "OK":
            history += [{"role": "user", "content": t.question}, {"role": "assistant", "content": t.answer}]
    facts = Facts()
    box = Toolbox(db, ctx, facts)
    turn_id = gen_id()
    question = body.question.strip()
    try:
        conv = await tool_loop(ANSWER, partition=ctx.partition, provider=provider, question=question, history=history,
                               tools=[_safe(t, facts) for t in box.tools()], user_id=ctx.user.id, ref=("EsgCopilotTurn", turn_id))
    except AiError as e:
        db.add(EsgCopilotTurn(id=turn_id, partition=ctx.partition, conversationId=cid, userId=ctx.user.id, question=question,
                              answer="", citations=[], tools=[], removed=[], provider=provider, status="ERROR"))
        await db.commit()
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, str(e)) from e
    checked = check(conv.text, facts)
    refs = facts.by_ref()
    citations = [refs[r].out() for r in checked.cited]
    used = [{"name": u.name, "input": u.input, "facts": sum(1 for _ in _refs_in(u.output)), "error": u.output.get("error")} for u in conv.used]
    t = EsgCopilotTurn(id=turn_id, partition=ctx.partition, conversationId=cid, userId=ctx.user.id, question=question,
                       answer=checked.text, draft=conv.text if checked.text != conv.text else None, citations=citations, tools=used,
                       removed=checked.removed, provider=provider, aiCallId=conv.call_id, status="OK")
    db.add(t)
    await db.flush()
    await audit(db, ctx.partition, ctx.user, "COPILOT_ASK", "EsgCopilotTurn", t.id,
                {"aiCallId": conv.call_id, "tools": [u["name"] for u in used], "citations": len(citations), "removed": len(checked.removed)})
    await db.refresh(t)
    return _turn_out(t)


def _refs_in(o) -> list[str]:
    out: list[str] = []
    if isinstance(o, dict):
        for k, v in o.items():
            if k.lower().endswith("cite") and isinstance(v, str):
                out.append(v)
            else:
                out += _refs_in(v)
    elif isinstance(o, list):
        for v in o:
            out += _refs_in(v)
    return out


@router.get("/conversations")
async def conversations(ctx: EsgCtx = Depends(_ctx), db: AsyncSession = Depends(get_db)):
    T = EsgCopilotTurn
    rows = (await db.execute(select(T.conversationId, func.min(T.createdAt), func.max(T.createdAt), func.count()).where(
        T.partition == ctx.partition, T.userId == ctx.user.id).group_by(T.conversationId)
        .order_by(func.max(T.createdAt).desc()).limit(20))).all()
    firsts = {}
    for cid, first, _, _ in rows:
        firsts[cid] = (await db.execute(select(T.question).where(T.partition == ctx.partition, T.conversationId == cid,
                                                                 T.createdAt == first).limit(1))).scalar_one_or_none()
    return {"items": [{"id": cid, "title": firsts.get(cid), "turns": n, "lastAt": last.isoformat()} for cid, _, last, n in rows]}


@router.get("/conversations/{cid}")
async def conversation(cid: str, ctx: EsgCtx = Depends(_ctx), db: AsyncSession = Depends(get_db)):
    turns = await _history(db, ctx, cid)
    if not turns:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown conversation")
    return {"id": cid, "turns": [_turn_out(t) for t in turns]}
