"""Aggregates every ESG router under one module for main.py."""

from fastapi import APIRouter

from . import jobs
from .routers import (admin, assurance, connectors, core, dashboards, factors, intake, quality, reporting, scope3, social,
                      strategy, supplier_portal, suppliers, value_chain)

router = APIRouter()
for _m in (core, admin, reporting, value_chain, strategy, assurance, dashboards, quality, intake, connectors, factors, scope3,
           suppliers, supplier_portal, social):
    router.include_router(_m.router)

jobs.load_all()
