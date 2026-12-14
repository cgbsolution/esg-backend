"""Aggregates every ESG router under one module for main.py."""

from fastapi import APIRouter

from .routers import assurance, core, dashboards, reporting, strategy, value_chain

router = APIRouter()
for _m in (core, reporting, value_chain, strategy, assurance, dashboards):
    router.include_router(_m.router)
