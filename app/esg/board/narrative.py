"""The board headline: three to five sentences written from structured facts only.

The template is the narrative. An AI may reword it (behind ``ff_board_v2``), but only with the
facts it was given: every number in the reworded text must be one of the facts' numbers, written
the same way. If any is not, or the text is not three to five plain sentences, the reworded text
is rejected, the template is shown, and the rejection is kept with the numbers that failed.
"""

from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation

from ..ai.client import offline
from ..ai.prompts import Prompt, obj
from ..copilot.facts import NUM
from ..formatting import num

POLISH = Prompt(
    "board.polish", "1",
    system=(
        "You reword the headline of a company's sustainability board paper for its directors.\n"
        "You get FACTS (JSON) and a DRAFT written from them. Rewrite the draft as three to five short, plain sentences.\n"
        "Rules:\n"
        "- Use only the facts. Every number you write must appear in the facts exactly as it is written there, "
        "with the same digits, grouping and decimals. Do not round, add, subtract, average or convert.\n"
        "- Do not add a figure, a cause, a forecast, advice or an opinion that is not in the facts.\n"
        "- Keep units and financial-year labels as given. Write in British English.\n"
        'Answer as JSON: {"text": "..."}.'
    ),
    schema=obj({"text": {"type": "string"}}), fast=True, max_tokens=1200, effort="low",
)

VERB = {1: "rose", -1: "fell", 0: "held steady"}


def _sign(v: float | None) -> int:
    return 0 if not v else (1 if v > 0 else -1)


def _plural(n: int, one: str, many: str) -> str:
    return one if n == 1 else many


def template(f: dict) -> str:
    """The headline from the facts. Deterministic: same facts, same words."""
    out: list[str] = []
    h = f.get("headline")
    if h:
        s, si = _sign(h["changePct"]), _sign(h["intensityChangePct"])
        first = f"{h['kpi']} {VERB[s]}" + (f" {num(abs(h['changePct']), 1)} %" if s else "") + f" to {num(h['after'], 1)} {h['unit']} in {f['fy']}"
        if h.get("intensityChangePct") is not None:
            joiner = "while" if s and si and s != si else "and"
            first += f", {joiner} intensity {h['intensityLabel']} {VERB[si]}" + (f" {num(abs(h['intensityChangePct']), 1)} %" if si else "")
        out.append(first + ".")
        e, u = h["effects"], h["unit"]
        parts = []
        if e.get("activity"):
            parts.append(f"{'growth in' if e['activity'] > 0 else 'lower'} {h['activityLabel']} {'added' if e['activity'] > 0 else 'took off'} {num(abs(e['activity']), 1)} {u}")
        if e.get("mix"):
            parts.append(f"production moving between sites {'added' if e['mix'] > 0 else 'took off'} {num(abs(e['mix']), 1)} {u}")
        if e.get("intensity"):
            parts.append(f"{'lower' if e['intensity'] < 0 else 'higher'} intensity {'removed' if e['intensity'] < 0 else 'added'} {num(abs(e['intensity']), 1)} {u}")
        if e.get("other"):
            parts.append(f"sites without production in both years {'added' if e['other'] > 0 else 'took off'} {num(abs(e['other']), 1)} {u}")
        if parts:
            body = parts[0] if len(parts) == 1 else ", ".join(parts[:-1]) + " and " + parts[-1]
            out.append(body[0].upper() + body[1:] + ".")
    m = f.get("missions")
    if m and m["total"]:
        line = (f"Of {m['total']} {_plural(m['total'], 'mission', 'missions')}{(' as of ' + m['asOf']) if m.get('asOf') else ''}, {m['GREEN']} {_plural(m['GREEN'], 'is', 'are')} on track, "
                f"{m['AMBER']} at risk and {m['RED']} off track")
        out.append(line + (f"; {m['NOT_TRACKED']} not yet tracked." if m["NOT_TRACKED"] else "."))
    c = f.get("close")
    if c:
        out.append(f"The {c['label']} close is {num(c['completenessPct'], 0)} % approved with {c['openBlockers']} "
                   f"{_plural(c['openBlockers'], 'blocker', 'blockers')} open.")
    elif "close" in f:
        out.append("Every month with data is locked.")
    a = f.get("assurance")
    if a is not None:
        n = a["openQueries"]
        out.append(f"{n} assurance {_plural(n, 'query is', 'queries are')} open." if n else "No assurance query is open.")
    return " ".join(out[:5])


# ── the number check ────────────────────────────────────────────────────────
def _dec(token: str) -> Decimal | None:
    try:
        return Decimal(token.replace(",", "").replace("−", "-")).normalize()
    except InvalidOperation:
        return None


def numbers(text: str) -> list[tuple[str, Decimal]]:
    out = []
    for m in NUM.finditer(text or ""):
        d = _dec(m.group(1))
        if d is not None:
            out.append((m.group(1), d))
    return out


def allowed(facts) -> set[Decimal]:
    """Every number the facts hold, as a value and as written in their text, signed and unsigned."""
    seen: set[Decimal] = set()

    def walk(x):
        if isinstance(x, bool) or x is None:
            return
        if isinstance(x, (int, float)):
            d = Decimal(str(x)).normalize()
            seen.update({d, abs(d)})
        elif isinstance(x, str):
            for _, d in numbers(x):
                seen.update({d, abs(d)})
        elif isinstance(x, dict):
            for v in x.values():
                walk(v)
        elif isinstance(x, (list, tuple)):
            for v in x:
                walk(v)

    walk(facts)
    return seen


SENTENCE = re.compile(r"[^.!?]+[.!?]")


def check(text: str, facts: dict, *, template_text: str | None = None) -> tuple[bool, list[str], str | None]:
    """(passes, numbers not in the facts, reason). Numbers of the template count as facts too."""
    if not text or not text.strip():
        return False, [], "The reworded text is empty."
    ok_set = allowed(facts) | ({d for _, d in numbers(template_text)} if template_text else set())
    unknown = [tok for tok, d in numbers(text) if d not in ok_set and abs(d) not in ok_set]
    if unknown:
        return False, unknown, f"{len(unknown)} {_plural(len(unknown), 'number is', 'numbers are')} not in the facts."
    n = len(SENTENCE.findall(re.sub(r"(\d)\.(\d)", r"\1,\2", text)))
    if not 3 <= n <= 5 or len(text) > 1500:
        return False, [], "The reworded text is not three to five sentences."
    return True, [], None


def prompt_text(facts: dict, draft: str) -> str:
    return json.dumps({"facts": facts, "draft": draft}, ensure_ascii=False, sort_keys=True)


# ── offline stand-in (demo, tests) ──────────────────────────────────────────
SWAPS = [("rose", "went up"), ("fell", "came down"), ("took off", "removed"), ("Of ", "Across ")]


@offline("board.polish")
def _offline(ctx: dict) -> dict:
    """A rewording that keeps every number: swaps a few words of the draft."""
    text = ctx.get("draft") or ""
    for a, b in SWAPS:
        text = text.replace(f" {a} ", f" {b} ") if not a.endswith(" ") else text.replace(a, b, 1)
    return {"text": text}
