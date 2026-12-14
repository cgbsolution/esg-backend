"""ESG engine — activity ledger, factor library, calculation engine, framework
mapping, data quality, value chain, assurance and reporting.

Layout
------
models.py        SQLAlchemy tables (camelCase columns)
units.py         explicit, logged unit conversions
calc.py          deterministic calculation engine (pure functions + run persistence)
dq.py            data-quality rule engine
frameworks.py    disclosure catalogue + mapping engine (BRSR / Core / GRI / SASB / ISSB / CDP / ESRS)
xbrl.py          BRSR XBRL instance writer
ai_provider.py   single LLM interface (azure_openai / anthropic / mock)
access.py        role + site scope helpers, audit trail
routers/         FastAPI routers, all under /api/esg
"""
