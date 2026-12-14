# 00. Recon: what the ESG portal is today

Read from the code on `main` (API `983262e`, web `a60f121`) before any gap-closure change.

## The stack is not the one the build prompt assumes

The prompt prefers TypeScript, Inngest, Zod and the JS Anthropic SDK "where nothing exists". The portal already has a Python API, so the work is adapted to that.

| Prompt | Portal | What we do |
|---|---|---|
| Next.js app with its own database access | Two repos. `api`: Python 3.12, FastAPI 0.141, async SQLAlchemy 2.0, asyncpg, PostgreSQL 16. `web`: Next.js 15.5 app router, React 19, TypeScript strict. The web app has no database access and proxies `/api/esg/*`. | All logic, schema and jobs go in `api`. `web` stays a thin client. |
| Zod | Pydantic 2 | Pydantic |
| `lib/quality/anomaly`, `lib/ai/client.ts`, `lib/ai/prompts` | `app/esg/` packages | `app/esg/quality/`, `app/esg/ai/client.py`, `app/esg/ai/prompts/` |
| `pnpm eval:ocr` | npm with a lock file, Python API | `python -m scripts.eval_ocr`, plus `npm run eval:ocr` in `web` that calls it |
| Inngest | No job runner | One job registry of plain async handlers. Served to Inngest through its Python SDK when configured, run in process when not (see below) |
| `tenant_id` | `partition` (string) on every ESG table | `partition` on every new table. One name for one concept. |

## Facts

| Topic | Finding |
|---|---|
| Framework and router | API routers under `app/esg/routers/`, all at `/api/esg`. Web pages under `src/app/(portal)`; token pages for outsiders under `src/app/(public)`. |
| ORM and migrations | SQLAlchemy models in `app/esg/models.py`. **No migration tool.** `python -m scripts.setup_db` runs `create_all`, which never alters an existing table. |
| Database | PostgreSQL. Local demo: Docker `esg-demo-pg`, port 55439. |
| Auth and roles | Email and password, JWT in an httpOnly cookie set by the web app. 8 roles mapped to 24 `ESG.*` codes in `app/esg/access.py`. Site scope through `EsgUserSite`. `require_esg(permission, module)` guards every route. |
| Tenancy | `resolve_partition()` finds the tenant from the user's site. **When it cannot, it returns the first tenant in the table.** Harmless with one tenant, a data leak with two. |
| Job runner | None. No schedules, no retries. |
| File storage | `store_bytes()`: content-addressed files on disk, SHA-256 key, under `ESG_EVIDENCE_DIR`. Downloads are logged in `EsgEvidenceAccess`. |
| i18n | `web/src/lib/esg/i18n.ts`, typed keys, `en`, `hi`, `kn`. Used only by the contributor and checker screens. No `ta`. Supplier portal is English only. |
| Design tokens | `web/tailwind.config.ts`: Hanken Grotesk, own `primary`, `river`, `slate` and status ramps. Components in `src/components/ui` (Radix) and `src/components/esg`. Charts: recharts 2. |
| Tests | pytest. Most suites call a **running API** and write to its database. No Playwright config or specs, only two tools in `e2e/tools`. |
| Calculation entry point | `app/esg/calc.py`: `compute()` is pure; `run_calculation()` loads, computes, hashes and stores. |
| Metric store | `EsgActivityRecord`, append-only. A correction inserts a row with `supersedesId` and flips `isCurrent`. `METRICS` in `catalog.py` is the metric catalogue. |
| Disclosure catalogue | `app/esg/frameworks.py`: 7 frameworks, mapped to result codes and narrative slots. |
| Factor model | `EmissionFactorSet` (versioned, effective from and to, maker-checker) holding `EmissionFactor` rows. Published rows are never edited. All values are labelled generic demo values. |
| Period and lock model | `EsgReportingPeriod`, one per month: OPEN, IN_REVIEW, LOCKED, RESTATED. Writes to a locked month return 423. |
| Value-chain model | `ValueChainPartner` per partner and year, with share, 2% flag and audit summary; `SupplierQuestionnaire` (hashed token) and `SupplierResponse`. |
| Demo seed | `seed/esg_demo/generate.py`, partition `KAVERI`, 19 sites, 39 months. Refuses any database that is not local. |

## Calculation invariants

A run already issued must reproduce. These are the rules that make that true.

1. **Only approved, current records** are loaded, and only published factor sets.
2. **Input hash.** SHA-256 over records sorted by id (`id|plant|month|metric|repr(value)`), then factor sets sorted by id with their effective dates and every factor, then supplier overrides sorted by partner id.
3. **Output hash.** SHA-256 over results sorted by code, plant, month and year, using `repr(value)`.
4. **Row order does not matter.** Nothing in the result may depend on the order the database returns rows.
5. **Rounding.** Results are rounded to 6 decimals, rates to 4, percentages to 1. Rounding happens once, at the result.
6. **Factor version per month.** `resolve_set()` takes the set in force in that month: latest effective date, then highest version, effective-to exclusive. Annual results use the set in force in the last month of the year.
7. **Missing is not zero.** A missing factor, denominator or month gives no value and a reason, never 0.
8. **No clock, randomness or AI** in `compute()`.

Anything that adds a result code, changes a formula or re-dates a factor set changes the hashes. New results therefore need a new engine version, pinned on the run, with version 1 left as it is.

`tests/esg/test_determinism.py` freezes the inputs of the two runs that existed before this work and asserts their stored hashes. It passed on the untouched engine:

| Run | Inputs hash | Outputs hash |
|---|---|---|
| Final | `8446c380…bcef` | `7b1d6cbd…cfad` |
| Restatement | `b0ba62fe…92b9` | `24df185d…e870` |

## Problems found that the build has to solve

1. **"Verify reproducibility" fails for an original run once a restatement exists.** It recomputes from current data, not from the data the run used. Runs must pin their inputs.
2. **Tenant fallback**, above.
3. **The safety sync can change a locked month.** `sync_safety()` writes approved rows without looking at the period status.
4. **Publishing a factor set runs a new FINAL run at once.** The prompt requires a restatement instead.
5. **Two entries of the same bill are recorded, not rejected.**
6. **The audit log can be edited.** It is hash-chained, but nothing stops an UPDATE or DELETE, and it has no role, before, after or reason.
7. **A `.env` in the original `api` checkout points at a hosted database.** Any script run from there without overrides would use it. All work for this build ran in separate worktrees without that file, against a local copy.
