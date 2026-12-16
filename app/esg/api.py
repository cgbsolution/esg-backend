"""Aggregates every ESG router under one module for main.py."""

from fastapi import APIRouter

from . import jobs
from .routers import (admin, analytics, apparel, assurance, board, connectors, copilot_v2, core, dashboards, factors, intake, quality, reporting, scope3, social,
                      strategy, supplier_portal, suppliers, value_chain)

router = APIRouter()
for _m in (core, admin, reporting, value_chain, strategy, assurance, dashboards, quality, intake, connectors, factors, scope3,
           suppliers, supplier_portal, social, analytics, copilot_v2, board, apparel):
    router.include_router(_m.router)

jobs.load_all()
