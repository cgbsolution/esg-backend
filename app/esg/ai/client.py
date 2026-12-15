"""The only way the portal talks to a model.

``ask`` gets one structured answer, ``tool_loop`` lets the model call read-only
tools. Both write one ``EsgAiCall`` row per request, in a separate transaction,
so a failed call is on record too. One call carries one tenant's data: the
tenant is a required argument and is stored with the call.

Providers:

* ``mock`` (default)  the offline functions registered with ``@offline``. No
  network. Each is deterministic.
* ``anthropic``       Claude through the official SDK. Credentials come from the
  environment and are never logged.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from app.core import db as core_db

from ..models_platform import EsgAiCall
from .prompts import Prompt

log = logging.getLogger("esg.ai")


def model_for(prompt: Prompt) -> str:
    if prompt.fast:
        return os.environ.get("ANTHROPIC_MODEL_FAST", "claude-haiku-5-5")
    return os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-5-5")


class AiError(RuntimeError):
    """The model gave no usable answer. The message is fit to show a user."""


@dataclass
class Image:
    data: bytes
    media_type: str = "image/png"


@dataclass
class Answer:
    data: Any
    call_id: str
    provider: str
    model: str


@dataclass
class Usage:
    input: int = 0
    output: int = 0

    def add(self, u: Any) -> None:
        self.input += (u.input_tokens or 0) + (getattr(u, "cache_read_input_tokens", 0) or 0) + (getattr(u, "cache_creation_input_tokens", 0) or 0)
        self.output += u.output_tokens or 0


Offline = Callable[[dict], dict | Awaitable[dict]]
OFFLINE: dict[str, Offline] = {}


def offline(name: str):
    """Register the offline stand-in of a prompt. It gets the ``context`` passed to ``ask``."""
    def deco(fn: Offline) -> Offline:
        OFFLINE[name] = fn
        return fn
    return deco


def input_hash(prompt: Prompt, text: str, images: list[Image]) -> str:
    h = hashlib.sha256(f"{prompt.id}\n{text}".encode())
    for im in images:
        h.update(hashlib.sha256(im.data).digest())
    return h.hexdigest()


async def record(**kw) -> str:
    async with core_db.new_session() as s:
        row = EsgAiCall(**kw)
        s.add(row)
        await s.commit()
        return row.id


_sdk = None


def _claude():
    global _sdk
    if _sdk is None:
        import anthropic

        _sdk = anthropic.AsyncAnthropic(timeout=120.0)
    return _sdk


def _extras(model: str) -> dict:
    # A declined request is retried by the API on another model where it supports that.
    return {} if "haiku" in model else {"fallbacks": "default", "betas": ["server-side-fallback-2026-07-01"]}


def _explain(e: Exception) -> str:
    import anthropic

    if isinstance(e, anthropic.AuthenticationError | anthropic.PermissionDeniedError):
        return "The AI service refused our credentials. Ask your administrator to check the key."
    if isinstance(e, anthropic.RateLimitError):
        return "The AI service is busy. Try again in a few minutes."
    if isinstance(e, anthropic.APIConnectionError):
        return "The AI service cannot be reached."
    if isinstance(e, anthropic.APIStatusError):
        return f"The AI service returned an error ({e.status_code})."
    if isinstance(e, anthropic.AnthropicError):
        return "The AI service is not set up. Ask your administrator to add credentials."
    return str(e)


async def _claude_create(prompt: Prompt, usage: Usage, **kw):
    model = model_for(prompt)
    cfg: dict[str, Any] = {"effort": prompt.effort}
    if prompt.schema:
        cfg["format"] = {"type": "json_schema", "schema": prompt.schema}
    r = await _claude().beta.messages.create(model=model, max_tokens=prompt.max_tokens, system=prompt.system, output_config=cfg,
                                             **_extras(model), **kw)
    usage.add(r.usage)
    if r.stop_reason == "refusal":
        raise AiError("The AI service declined this request.")
    if r.stop_reason == "max_tokens":
        raise AiError("The AI answer was cut short, so it was not used.")
    return r


async def ask(prompt: Prompt, *, partition: str, provider: str, text: str, images: list[Image] | None = None, context: dict | None = None,
              user_id: str | None = None, ref: tuple[str, str] | None = None, redact: Callable[[dict], dict] = lambda d: d) -> Answer:
    """One structured answer that fits ``prompt.schema``. ``context`` is what the offline stand-in works from."""
    images, usage, t0 = images or [], Usage(), time.perf_counter()
    model = model_for(prompt) if provider == "anthropic" else "offline"
    row = dict(partition=partition, purpose=prompt.name, provider=provider, model=model, promptVersion=prompt.version,
               inputHash=input_hash(prompt, text, images), pages=len(images), userId=user_id,
               refKind=ref[0] if ref else None, refId=ref[1] if ref else None)
    try:
        if provider == "mock":
            out = OFFLINE[prompt.name](context or {})
            data = await out if hasattr(out, "__await__") else out
        elif provider == "anthropic":
            content = [{"type": "image", "source": {"type": "base64", "media_type": i.media_type, "data": base64.standard_b64encode(i.data).decode()}}
                       for i in images] + [{"type": "text", "text": text}]
            r = await _claude_create(prompt, usage, messages=[{"role": "user", "content": content}])
            data = json.loads(next(b.text for b in r.content if b.type == "text"))
        else:
            raise AiError("This feature needs the Claude provider. Change the AI provider in Settings.")
    except Exception as e:
        msg = str(e) if isinstance(e, AiError) else _explain(e) if provider == "anthropic" else f"{type(e).__name__}: {e}"
        await record(**row, status="ERROR", error=msg[:500], latencyMs=int((time.perf_counter() - t0) * 1000),
                     inputTokens=usage.input, outputTokens=usage.output)
        raise AiError(msg) from e
    call_id = await record(**row, outputJson=redact(data), latencyMs=int((time.perf_counter() - t0) * 1000),
                           inputTokens=usage.input, outputTokens=usage.output)
    return Answer(data, call_id, provider, model)


@dataclass
class Tool:
    name: str
    description: str
    schema: dict
    run: Callable[[dict], Awaitable[dict]]


@dataclass
class ToolUse:
    name: str
    input: dict
    output: dict


@dataclass
class Conversation:
    text: str
    used: list[ToolUse] = field(default_factory=list)
    call_id: str = ""


async def tool_loop(prompt: Prompt, *, partition: str, provider: str, question: str, history: list[dict], tools: list[Tool],
                    user_id: str | None = None, ref: tuple[str, str] | None = None, max_turns: int = 8) -> Conversation:
    """Answer a question with tools. Tools only read; what they returned comes back for checking."""
    by_name, used, usage, t0 = {t.name: t for t in tools}, [], Usage(), time.perf_counter()

    async def call(name: str, args: dict) -> dict:
        out = await by_name[name].run(args) if name in by_name else {"error": f"There is no tool called {name}."}
        used.append(ToolUse(name, args, out))
        return out

    model = model_for(prompt) if provider == "anthropic" else "offline"
    row = dict(partition=partition, purpose=prompt.name, provider=provider, model=model, promptVersion=prompt.version,
               inputHash=input_hash(prompt, json.dumps([history, question], sort_keys=True, default=str), []), userId=user_id,
               refKind=ref[0] if ref else None, refId=ref[1] if ref else None)
    try:
        if provider == "mock":
            text = (await OFFLINE[prompt.name]({"question": question, "history": history, "call": call}))["text"]
        elif provider == "anthropic":
            defs = [{"name": t.name, "description": t.description, "input_schema": t.schema, "strict": True} for t in tools]
            messages: list[dict] = [*history, {"role": "user", "content": question}]
            for _ in range(max_turns):
                r = await _claude_create(prompt, usage, messages=messages, tools=defs, cache_control={"type": "ephemeral"})
                uses = [b for b in r.content if b.type == "tool_use"]
                if not uses:
                    text = "\n".join(b.text for b in r.content if b.type == "text")
                    break
                messages.append({"role": "assistant", "content": r.content})
                messages.append({"role": "user", "content": [
                    {"type": "tool_result", "tool_use_id": b.id, "content": json.dumps(await call(b.name, dict(b.input)), default=str)} for b in uses]})
            else:
                raise AiError("The question needed too many look-ups. Ask about one figure at a time.")
        else:
            raise AiError("The Copilot needs the Claude provider. Change the AI provider in Settings.")
    except Exception as e:
        msg = str(e) if isinstance(e, AiError) else _explain(e) if provider == "anthropic" else f"{type(e).__name__}: {e}"
        await record(**row, status="ERROR", error=msg[:500], latencyMs=int((time.perf_counter() - t0) * 1000),
                     inputTokens=usage.input, outputTokens=usage.output, outputJson={"tools": [u.name for u in used]})
        raise AiError(msg) from e
    call_id = await record(**row, outputJson={"text": text, "tools": [{"name": u.name, "input": u.input} for u in used]},
                           latencyMs=int((time.perf_counter() - t0) * 1000), inputTokens=usage.input, outputTokens=usage.output)
    return Conversation(text, used, call_id)


async def drafting(provider_name: str, purpose: str, version: str, call: Callable[[Any], dict], *, partition: str, text: str,
                   user_id: str | None = None, ref: tuple[str, str] | None = None) -> dict:
    """Run one call of the older drafting interface (``ai_provider``: narratives
    and fact answers, which also work on Azure OpenAI) and log it like any other."""
    import asyncio

    from ..ai_provider import get_provider

    p, t0 = get_provider(provider_name), time.perf_counter()
    row = dict(partition=partition, purpose=purpose, provider=p.name, model=getattr(p, "model", "offline"), promptVersion=version,
               inputHash=hashlib.sha256(f"{purpose}@{version}\n{text}".encode()).hexdigest(), userId=user_id,
               refKind=ref[0] if ref else None, refId=ref[1] if ref else None)
    try:
        out = await asyncio.to_thread(call, p)
    except Exception as e:
        msg = _explain(e) if p.name == "anthropic" else type(e).__name__
        await record(**row, status="ERROR", error=msg[:500], latencyMs=int((time.perf_counter() - t0) * 1000))
        raise AiError(msg) from e
    u = getattr(p, "usage", None) or Usage()
    await record(**row, outputJson=out, latencyMs=int((time.perf_counter() - t0) * 1000), inputTokens=u.input, outputTokens=u.output)
    return out
