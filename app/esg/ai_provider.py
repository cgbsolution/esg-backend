"""Drafting interface: narratives and answers written from a list of facts.

Called through ``ai.client.drafting``, which logs the call. Three implementations:

* ``mock``          deterministic fixtures, no network — the demo runs on this.
* ``anthropic``     Claude through the official SDK.
* ``azure_openai``  Azure OpenAI chat completions in an India region
                    (AZURE_OPENAI_ENDPOINT / AZURE_OPENAI_KEY / AZURE_OPENAI_DEPLOYMENT).

Contract for every provider (enforced by the callers, not trusted to the model):
* AI never computes a reported number. It only (a) extracts fields from a
  document and (b) drafts narrative / answers that cite figures it was given.
* Every extracted field carries a confidence in [0, 1].
* Drafts and answers cite only the fact ids they were handed; a citation to
  anything else is stripped by ``validate_citations``.
* With no supporting facts, ``answer`` refuses.
"""

from __future__ import annotations

import io
import json
import os
import re
from dataclasses import dataclass
from typing import Protocol

import httpx

from .formatting import value

BILL_FIELDS = ("consumerNo", "billingPeriod", "unitsKwh", "demandKva", "amountInr")


@dataclass
class Fact:
    ref: str  # "R1", "R2", ...
    resultId: str
    code: str
    label: str
    fy: str
    value: float | None
    unit: str


class AiProvider(Protocol):
    name: str

    def extract_bill(self, content: bytes, filename: str, sha256: str) -> dict: ...
    def draft_narrative(self, slot: str, title: str, facts: list[Fact]) -> dict: ...
    def answer(self, question: str, facts: list[Fact]) -> dict: ...


def _pdf_text(content: bytes) -> str:
    try:
        from pypdf import PdfReader

        return "\n".join((p.extract_text() or "") for p in PdfReader(io.BytesIO(content)).pages)
    except Exception:
        return ""


def _fmt(v: float | None, unit: str) -> str:
    if v is None:
        return "cannot be computed"
    return value(v, unit)


def validate_citations(text: str, facts: list[Fact]) -> tuple[str, list[str]]:
    allowed = {f.ref for f in facts}
    used = []

    def repl(m: re.Match) -> str:
        ref = m.group(1)
        if ref in allowed:
            used.append(ref)
            return m.group(0)
        return ""

    clean = re.sub(r"\[(R\d+)\]", repl, text)
    return clean, sorted(set(used), key=lambda r: int(r[1:]))


# ── mock ────────────────────────────────────────────────────────────────────
class MockProvider:
    """Deterministic: same input bytes / facts → same output, no network."""

    name = "mock"

    def _fixtures(self) -> dict:
        path = os.path.join(os.environ.get("ESG_DATA_DIR", ""), "ai_fixtures.json")
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                return json.load(fh)
        return {}

    def extract_bill(self, content: bytes, filename: str, sha256: str) -> dict:
        fx = self._fixtures().get(sha256)
        if fx:
            return {"provider": self.name, "method": "fixture", "fields": fx}
        text = _pdf_text(content)
        fields: dict[str, dict] = {}
        pats = {
            "consumerNo": (r"Consumer\s*No\.?\s*[:\-]?\s*([A-Z0-9\-]+)", 0.93),
            "billingPeriod": (r"Billing\s*period\s*[:\-]?\s*([0-9]{2}-[A-Za-z]{3}-[0-9]{4}\s*to\s*[0-9]{2}-[A-Za-z]{3}-[0-9]{4})", 0.55),
            "unitsKwh": (r"Units\s*consumed\s*\(kWh\)\s*[:\-]?\s*([0-9,\.]+)", 0.91),
            "demandKva": (r"Recorded\s*demand\s*\(kVA\)\s*[:\-]?\s*([0-9,\.]+)", 0.86),
            "amountInr": (r"Amount\s*payable\s*\(INR\)\s*[:\-]?\s*([0-9,\.]+)", 0.95),
        }
        for k, (p, conf) in pats.items():
            m = re.search(p, text, re.I)
            if m:
                raw = m.group(1).strip()
                val: object = raw
                if k in ("unitsKwh", "demandKva", "amountInr"):
                    val = float(raw.replace(",", ""))
                fields[k] = {"value": val, "confidence": conf}
            else:
                fields[k] = {"value": None, "confidence": 0.0}
        return {"provider": self.name, "method": "pattern" if text else "none", "fields": fields}

    def draft_narrative(self, slot: str, title: str, facts: list[Fact]) -> dict:
        if not facts:
            return {"provider": self.name, "text": "", "citations": [], "refused": True,
                    "reason": "No locked figures are available for this disclosure, so no draft was produced."}
        fy = facts[0].fy
        lines = [f"During {fy}, the company's performance on {title.lower()} was as follows."]
        for f in facts:
            lines.append(f"{f.label} was {_fmt(f.value, f.unit)} [{f.ref}].")
        lines.append("All figures are drawn from the locked reporting period and are traceable to source records; "
                     "methodology and factor versions are described in the calculation notes.")
        text, used = validate_citations(" ".join(lines), facts)
        return {"provider": self.name, "text": text, "citations": used, "refused": False}

    def answer(self, question: str, facts: list[Fact]) -> dict:
        q = question.lower()
        words = {w for w in re.findall(r"[a-z0-9]+", q) if len(w) > 2}
        scored = []
        for f in facts:
            hay = set(re.findall(r"[a-z0-9]+", f"{f.label} {f.code}".lower()))
            s = len(words & hay)
            if s:
                scored.append((s, f))
        scored.sort(key=lambda x: (-x[0], x[1].ref))
        hits = [f for s, f in scored if s == scored[0][0]][:3] if scored else []
        if not hits:
            return {"provider": self.name, "text": "I can't answer that from this company's ESG data — no matching figures exist.",
                    "citations": [], "refused": True}
        text = " ".join(f"{f.label} for {f.fy} is {_fmt(f.value, f.unit)} [{f.ref}]." for f in hits)
        text, used = validate_citations(text, facts)
        return {"provider": self.name, "text": text, "citations": used, "refused": False}


# ── real providers (not used by the demo) ───────────────────────────────────
_SYSTEM = (
    "You assist with ESG reporting. You never calculate or invent numbers. Use only the facts provided, "
    "cite each figure with its [R#] reference, and if the facts do not answer the request, say so. "
    "Respond as JSON: {\"text\": str, \"refused\": bool}."
)


def _facts_block(facts: list[Fact]) -> str:
    return "\n".join(f"[{f.ref}] {f.label} ({f.fy}) = {_fmt(f.value, f.unit)}" for f in facts)


class _HttpProvider:
    name = "base"

    def _chat(self, user: str) -> str:  # pragma: no cover - network
        raise NotImplementedError

    def extract_bill(self, content: bytes, filename: str, sha256: str) -> dict:
        text = _pdf_text(content)[:6000]
        prompt = ("Extract these fields from the utility bill text as JSON {field: {value, confidence}} for fields "
                  f"{', '.join(BILL_FIELDS)}. Use null when absent.\n\n{text}")
        try:
            data = json.loads(self._chat(prompt))
        except Exception:
            data = {}
        fields = {k: {"value": (data.get(k) or {}).get("value"), "confidence": float((data.get(k) or {}).get("confidence") or 0)} for k in BILL_FIELDS}
        return {"provider": self.name, "method": "llm", "fields": fields}

    def draft_narrative(self, slot: str, title: str, facts: list[Fact]) -> dict:
        if not facts:
            return MockProvider().draft_narrative(slot, title, facts) | {"provider": self.name}
        raw = self._chat(f"Draft a BRSR narrative for '{title}' using only these facts:\n{_facts_block(facts)}")
        try:
            data = json.loads(raw)
        except Exception:
            data = {"text": raw, "refused": False}
        text, used = validate_citations(data.get("text", ""), facts)
        return {"provider": self.name, "text": text, "citations": used, "refused": bool(data.get("refused"))}

    def answer(self, question: str, facts: list[Fact]) -> dict:
        if not facts:
            return {"provider": self.name, "text": "No company data is available to answer this.", "citations": [], "refused": True}
        raw = self._chat(f"Question: {question}\nFacts:\n{_facts_block(facts)}")
        try:
            data = json.loads(raw)
        except Exception:
            data = {"text": raw, "refused": False}
        text, used = validate_citations(data.get("text", ""), facts)
        refused = bool(data.get("refused")) or not used
        return {"provider": self.name, "text": text if not refused else "I can't answer that from this company's data.",
                "citations": used, "refused": refused}


class AnthropicProvider(_HttpProvider):
    name = "anthropic"

    def __init__(self) -> None:
        self.model = os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-5-5")
        self.usage = None

    def _chat(self, user: str) -> str:  # pragma: no cover - network
        import anthropic

        from .ai.client import AiError, Usage

        r = anthropic.Anthropic(timeout=120.0).beta.messages.create(
            model=self.model, max_tokens=8000, system=_SYSTEM, messages=[{"role": "user", "content": user}],
            output_config={"effort": "medium", "format": {"type": "json_schema", "schema": {
                "type": "object", "properties": {"text": {"type": "string"}, "refused": {"type": "boolean"}},
                "required": ["text", "refused"], "additionalProperties": False}}},
            fallbacks="default", betas=["server-side-fallback-2026-07-01"])
        self.usage = Usage()
        self.usage.add(r.usage)
        if r.stop_reason in ("refusal", "max_tokens"):
            raise AiError("The AI service gave no complete answer.")
        return next(b.text for b in r.content if b.type == "text")


class AzureOpenAIProvider(_HttpProvider):
    name = "azure_openai"

    def __init__(self) -> None:
        self.model = os.environ.get("AZURE_OPENAI_DEPLOYMENT", "azure")

    def _chat(self, user: str) -> str:  # pragma: no cover - network
        ep, key, dep = (os.environ.get("AZURE_OPENAI_ENDPOINT"), os.environ.get("AZURE_OPENAI_KEY"),
                        os.environ.get("AZURE_OPENAI_DEPLOYMENT"))
        if not (ep and key and dep):
            raise RuntimeError("Azure OpenAI is not configured (AZURE_OPENAI_ENDPOINT / _KEY / _DEPLOYMENT)")
        r = httpx.post(f"{ep.rstrip('/')}/openai/deployments/{dep}/chat/completions?api-version=2024-10-21", timeout=60,
                       headers={"api-key": key, "content-type": "application/json"},
                       json={"messages": [{"role": "system", "content": _SYSTEM}, {"role": "user", "content": user}],
                             "response_format": {"type": "json_object"}})
        r.raise_for_status()
        return r.json()["choices"][0]["message"]["content"]


_PROVIDERS = {"mock": MockProvider, "anthropic": AnthropicProvider, "azure_openai": AzureOpenAIProvider}


def get_provider(name: str | None = None) -> AiProvider:
    key = name or os.environ.get("ESG_AI_PROVIDER", "mock")
    if key not in _PROVIDERS:
        raise ValueError(f"Unknown ai_provider '{key}'")
    return _PROVIDERS[key]()
