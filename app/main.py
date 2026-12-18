"""ESG portal API. Only ESG lives here: sign-in plus the ESG routers.

    .venv/Scripts/python.exe -m uvicorn app.main:app --port 8021
"""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI
from sqlalchemy import text

from app.core.config import get_settings
from app.core.db import AsyncSessionLocal, engine
from app.esg import jobs
from app.esg.jobs import scheduler
from app.esg.api import router as esg_router
from app.esg.demo import router as demo_router
from app.routers.auth import router as auth_router
from app.services import modules

settings = get_settings()


@asynccontextmanager
async def lifespan(_: FastAPI):
    # Tables are never created at start-up. `python -m scripts.setup_db` does
    # that, on purpose and against a database you named.
    async with AsyncSessionLocal() as db:
        await modules.refresh(db)
    # Reminders, mail and the other scheduled jobs, when Inngest is not set up (ESG_SCHEDULER=off stops it).
    schedule = scheduler.start()
    yield
    await scheduler.stop(schedule)
    await engine.dispose()


app = FastAPI(
    title=f"{settings.portal_name} API",
    lifespan=lifespan,
    docs_url="/docs" if settings.is_local else None,
    redoc_url=None,
    openapi_url="/openapi.json" if settings.is_local else None,
)
app.include_router(auth_router)
app.include_router(esg_router)
# Answers 404 unless DEMO_MODE is on and the company is a demonstration company (app/esg/demo.py).
app.include_router(demo_router)
jobs.mount(app)


@app.get("/health")
async def health():
    async with AsyncSessionLocal() as db:
        await db.execute(text("SELECT 1"))
    return {"status": "ok", "service": settings.portal_name}
