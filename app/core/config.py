"""Portal settings. Everything has a safe local default; a hosted install must
set ESG_ENV, ESG_DATABASE_URL and ESG_JWT_SECRET explicitly."""

from __future__ import annotations

import os
import secrets
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv
from pydantic_settings import BaseSettings, SettingsConfigDict

API_ROOT = Path(__file__).resolve().parents[2]
RUNTIME = API_ROOT / ".runtime"

# Loaded into the environment, not just into Settings, because the AI providers
# and the XBRL writer read os.environ directly. Real variables win over the file.
load_dotenv(API_ROOT / ".env", override=False)


class Settings(BaseSettings):
    # Only ESG_* variables are read, so a stray DATABASE_URL belonging to another
    # application on the same machine can never be picked up by this portal.
    model_config = SettingsConfigDict(env_prefix="ESG_", env_file=None, extra="ignore")

    env: str = "local"
    portal_name: str = "ESG Portal"
    database_url: str = "postgresql+asyncpg://esg_portal:esg_portal_local@127.0.0.1:55439/esg_portal"
    jwt_secret: str = ""
    access_token_ttl_minutes: int = 480
    # Lists the demo sign-ins on the login page. Never on outside ESG_ENV=local.
    demo_accounts: bool = True
    data_dir: str = str(RUNTIME / "data")

    @property
    def is_local(self) -> bool:
        return self.env == "local"

    @property
    def show_demo_accounts(self) -> bool:
        return self.is_local and self.demo_accounts

    @property
    def async_database_url(self) -> str:
        u = self.database_url
        for old in ("postgres://", "postgresql://"):
            if u.startswith(old):
                return "postgresql+asyncpg://" + u[len(old):]
        return u


def _local_secret() -> str:
    """A per-machine signing secret, created once and kept out of git."""
    f = RUNTIME / "jwt_secret"
    if not f.exists():
        RUNTIME.mkdir(parents=True, exist_ok=True)
        f.write_text(secrets.token_urlsafe(48), encoding="utf-8")
    return f.read_text(encoding="utf-8").strip()


@lru_cache
def get_settings() -> Settings:
    s = Settings()
    if not s.jwt_secret:
        if not s.is_local:
            raise RuntimeError("ESG_JWT_SECRET must be set when ESG_ENV is not 'local'.")
        s.jwt_secret = _local_secret()
    # The ESG engine reads its data folders from the environment.
    os.environ.setdefault("ESG_DATA_DIR", s.data_dir)
    os.environ.setdefault("ESG_EVIDENCE_DIR", os.path.join(os.environ["ESG_DATA_DIR"], "evidence"))
    return s
