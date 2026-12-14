# 01. Plan

## Decisions

| # | Decision | Why |
|---|---|---|
| P1 | Forward-only migrations in `app/esg/migrations/`, recorded in `EsgSchemaMigration`, run by `python -m scripts.migrate`. | No tool exists. Every step is `IF NOT EXISTS`, so it can be re-run and needs no second ORM model set, which Alembic autogenerate would. |
| P2 | **Engine version on every run.** Version 1 is today's engine, unchanged. Version 2 is version 1 plus extra results and extra hashed inputs. | Old runs keep their hashes; new results go through the same hashing. |
| P3 | **Every new run stores a manifest of its inputs** (record ids, factor set windows, overrides, extra lines). Verify rebuilds from the manifest. Existing runs get one by reconstruction, stored only if the hash matches. | Fixes problem 1. |
| P4 | Tenant scoping in the session: once the tenant is known, every ORM read of a table with `partition` is filtered, and every write checked. Router-level filters stay. | A forgotten filter then returns nothing instead of another tenant's rows. |
| P5 | Jobs are async functions in `app/esg/jobs/`, taking the current time as an argument. Inngest serves them when `INNGEST_*` is set. Otherwise they run in process and `python -m scripts.run_due_jobs` runs schedules. | The demo must work offline. The clock argument is what makes reminder schedules testable. |
| P6 | One AI client, `app/esg/ai/client.py`. The provider is `mock`, `anthropic` or `azure_openai`. Every call writes a row in `EsgAiCall`. | Offline by default, one place to log. |
| P7 | Flags are stored per tenant in `EsgFeatureFlag`. A flag that is off hides the pages and refuses the API. | |
| P8 | Unverified numbers are never shown as facts. Factors without a checked source are `needs_source_check` and cannot be published into a set. | |

## Migrations

| Id | Adds |
|---|---|
| 0001_foundation | flags, job runs, AI calls, notifications; audit role, before, after, reason; audit table made append-only; provenance on records; engine version, manifest, title and reason on runs |
| 0002_tenant_config | branding and display rules on the tenant row |
| 0003_quality | rules, entry anomalies, approval decisions |
| 0004_intake | documents, extractions, site meters, connectors, mapping templates, connector runs, rejected rows |
| 0005_scope3 | factor library, Scope 3 relevance, lines, material map |
| 0006_social | disclosure form fields, policy register, safety incidents |
| 0007_supplier | contacts, sign-in links, questionnaire versions, campaigns, messages |
| 0008_apparel | Higg imports, MRSL list, findings |
| 0009_analytics | parameters, projects, scenarios, benchmarks, copilot conversations |

## Build order and files

| Step | API | Web | Flag |
|---|---|---|---|
| 1. Baseline | `tests/esg/test_determinism.py`, `docs/gap-build/` | | |
| 2. Foundation and WS9 period and tenant config | `migrations/`, `flags.py`, `tenancy.py`, `formatting.py`, `jobs/`, `ai/`, `calc_manifest.py`, `routers/admin.py`, `seed/tenants/` | `lib/esg/period.tsx`, `components/shell/period-control.tsx`, `lib/esg/format.ts`, every page with its own year picker | |
| 3. WS1 | `quality/rules.py` (pure), `quality/service.py`, `routers/quality.py` | `review/` | `ff_anomaly` |
| 4. WS2A, 2B | `intake/`, `connectors/`, `routers/intake.py`, `routers/connectors.py` | `intake/`, `connectors/` | `ff_ocr`, `ff_connectors` |
| 5. WS3 | `factors/`, `scope3/`, `calc_v2.py` | `factors/`, `scope3/` | `ff_scope3_v2` |
| 6. WS6 | `social/`, `safeops/` | `social/`, `governance/` | `ff_social` |
| 7. WS7, WS4 | `suppliers/`, `apparel/` | `(public)/supplier/`, `value-chain/`, `chemistry/` | `ff_supplier_portal`, `ff_apparel` |
| 8. WS5 | `analytics/lmdi.py`, `analytics/narrative.py`, `routers/board.py` | `dashboard/` | `ff_board_v2` |
| 9. WS8 | `analytics/macc.py`, `analytics/scenario.py`, `copilot/` | `macc/`, `scenarios/`, `copilot/`, `benchmarks/` | `ff_analytics`, `ff_copilot_v2` |
| 10. Polish | docs | `e2e/` | |

Flags start **on** for the two demo tenants and **off** for any other tenant.
