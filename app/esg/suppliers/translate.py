"""Machine-assisted drafts of questionnaire wording (WS7).

Drafts go through the one AI wrapper, so each is logged in ``EsgAiCall``, and are
stored as MACHINE_DRAFT: the portal shows them with a note until a person who
reads the language marks them reviewed. A reviewed translation is never
replaced by a draft. When the English changes, its old translation stops being
used (the source hash no longer matches) and a new draft can be made.
"""

from __future__ import annotations

import json
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import models as M
from ..ai import client as ai
from ..ai.prompts.supplier import LANGUAGES, TRANSLATE
from ..models_supplier import TR_MACHINE, TR_REVIEWED, EsgTranslation
from . import templates as T
from .glossary import DRAFTS

PROVIDERS = ("mock", "anthropic")


@ai.offline("supplier.translate")
def offline_translate(ctx: dict) -> dict:
    """Without a network: the drafts shipped with the built-in questionnaire. Other text stays in English."""
    loc = ctx["locale"]
    return {"items": [{"key": k, "text": DRAFTS[e][loc]} for k, e in ctx["items"].items() if loc in DRAFTS.get(e, {})]}


async def provider_of(db: AsyncSession, partition: str) -> str | None:
    s = (await db.execute(select(M.EsgTenantSetting).where(M.EsgTenantSetting.partition == partition))).scalar_one_or_none()
    return s.aiProvider if s is not None and s.aiEnabled and s.aiProvider in PROVIDERS else None


async def existing(db: AsyncSession, partition: str, code: str) -> dict[tuple[str, str], EsgTranslation]:
    return {(t.key, t.locale): t for t in (await db.execute(select(EsgTranslation).where(
        EsgTranslation.partition == partition, EsgTranslation.namespace == f"qt:{code}"))).scalars()}


async def draft(db: AsyncSession, partition: str, code: str, defn: dict, locales: list[str], *, user_id: str | None,
                now: datetime, provider: str | None = None) -> dict:
    """Draft every string that has no current translation. Returns counts per language."""
    provider = provider or await provider_of(db, partition)
    if provider is None:
        raise ai.AiError("Machine translation is turned off for your company. Type the translations in instead.")
    english = T.text_keys(defn)
    have = await existing(db, partition, code)
    out: dict[str, dict] = {}
    for loc in [x for x in locales if x in LANGUAGES]:
        todo = {k: e for k, e in english.items() if e.strip()
                and not ((t := have.get((k, loc))) and t.sourceHash == T.source_hash(e))}
        if not todo:
            out[loc] = {"drafted": 0, "upToDate": len(english)}
            continue
        ans = await ai.ask(TRANSLATE, partition=partition, provider=provider, user_id=user_id, ref=("Questionnaire", code),
                           text=f"Translate into {LANGUAGES[loc]}.\n\n" + json.dumps(todo, ensure_ascii=False, indent=1),
                           context={"locale": loc, "items": todo})
        n = 0
        for item in (ans.data or {}).get("items") or []:
            k, text = item.get("key"), (item.get("text") or "").strip()
            if k not in todo or not text:
                continue
            t = have.get((k, loc))
            if t is not None and t.status == TR_REVIEWED and t.sourceHash == T.source_hash(todo[k]):
                continue
            if t is None:
                t = EsgTranslation(partition=partition, namespace=f"qt:{code}", key=k, locale=loc, text=text, sourceHash="")
                db.add(t)
                have[(k, loc)] = t
            t.text, t.status, t.sourceHash, t.aiCallId = text[:4000], TR_MACHINE, T.source_hash(todo[k]), ans.call_id
            t.reviewedById = t.reviewedAt = None
            n += 1
        out[loc] = {"drafted": n, "leftInEnglish": len(todo) - n, "aiCallId": ans.call_id}
    await db.flush()
    return out
