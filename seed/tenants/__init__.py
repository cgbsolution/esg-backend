"""Demo companies. Each folder holds ``tenant.json`` (names, branding) and
``sites.json`` (the site register). Nothing about a company lives in code."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).parent
SLUGS = ("ktw", "page-demo")


@dataclass(frozen=True)
class Tenant:
    slug: str
    partition: str
    companyName: str
    shortName: str
    cin: str | None
    codePrefix: str
    emailDomain: str
    assessorEmail: str
    fyStartMonth: int
    defaultLocale: str
    seed: int
    tokenPrefix: str  # of the fixed survey and questionnaire links used in demos
    apparel: bool
    sites: list[dict] = field(default_factory=list)

    def code(self, short: str) -> str:
        return f"{self.codePrefix}-{short}"

    def email(self, local: str) -> str:
        return f"{local}@{self.emailDomain}"


def load(slug: str) -> Tenant:
    if slug not in SLUGS:
        raise SystemExit(f"Unknown demo tenant '{slug}'. Choose one of: {', '.join(SLUGS)}.")
    cfg = json.loads((ROOT / slug / "tenant.json").read_text(encoding="utf-8"))
    sites = json.loads((ROOT / slug / "sites.json").read_text(encoding="utf-8"))["sites"]
    return Tenant(slug=slug, sites=sites, **{k: v for k, v in cfg.items() if not k.startswith("_")})
