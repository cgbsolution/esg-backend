"""Aggregates every ESG router under one module for main.py."""

from fastapi import APIRouter

from . import jobs
from .routers import admin, assurance, core, dashboards, intake, quality, reporting, strategy, value_chain

router = APIRouter()
for _m in (core, admin, reporting, value_chain, strategy, assurance, dashboards, quality, intake):
    router.include_router(_m.router)

jobs.load_all()
