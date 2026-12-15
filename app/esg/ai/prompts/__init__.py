"""Versioned prompts. Change the text, change the version: it is stored on every call."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Prompt:
    name: str
    version: str
    system: str
    schema: dict | None = None  # JSON schema of the answer; None for free text or tool use
    fast: bool = False  # classification work goes to ANTHROPIC_MODEL_FAST
    max_tokens: int = 16000
    effort: str = "medium"

    @property
    def id(self) -> str:
        return f"{self.name}@{self.version}"


def obj(props: dict, required: list[str] | None = None) -> dict:
    """A closed JSON-schema object; every property required unless told otherwise."""
    return {"type": "object", "properties": props, "required": required if required is not None else list(props), "additionalProperties": False}


def nullable(t: str) -> dict:
    return {"anyOf": [{"type": t}, {"type": "null"}]}
