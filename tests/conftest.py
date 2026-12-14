"""In-process API tests against a real database, undone after every test.

``api`` opens one connection, starts a transaction and runs the whole app on
it; commits inside the app become savepoints and the outer transaction is
rolled back. Tests can therefore approve, lock and restate without leaving a
trace. They need the seeded demo database named by ESG_DATABASE_URL, and skip
when it is not on this machine or not reachable.
"""

from __future__ import annotations

import os
from urllib.parse import urlparse

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core import db as core_db
from app.core.config import get_settings
from app.core.security import create_access_token

URL = get_settings().async_database_url
LOCAL = urlparse(URL.replace("+asyncpg", "")).hostname in ("127.0.0.1", "localhost", "::1")


class Api(httpx.AsyncClient):
    """Client that can act as any seeded user: ``await api.as_("lead").get(...)``."""

    db: AsyncSession
    maker: async_sessionmaker

    async def token(self, email: str) -> str:
        from app.models.user import User

        uid = (await self.db.execute(select(User.id).where(User.email == email))).scalar_one()
        return create_access_token(uid)

    async def login(self, email: str) -> "Api":
        self.headers["Authorization"] = f"Bearer {await self.token(email)}"
        return self


@pytest_asyncio.fixture
async def api(monkeypatch, tmp_path):
    if not LOCAL:
        pytest.skip("ESG_DATABASE_URL is not a local database")
    monkeypatch.setitem(os.environ, "ESG_TEST", "1")
    engine = create_async_engine(URL, poolclass=NullPool)
    try:
        conn = await engine.connect()
    except OSError:
        pytest.skip("the local demo database is not running")
    tx = await conn.begin()
    maker = async_sessionmaker(conn, class_=AsyncSession, expire_on_commit=False, autoflush=False, join_transaction_mode="create_savepoint")
    monkeypatch.setattr(core_db, "AsyncSessionLocal", maker)

    from app.main import app
    from app.services import modules

    async with maker() as s:
        await modules.refresh(s)
        client = Api(transport=httpx.ASGITransport(app=app), base_url="http://test", timeout=120)
        client.db, client.maker = s, maker
        async with client:
            yield client
    await tx.rollback()
    await conn.close()
    await engine.dispose()
