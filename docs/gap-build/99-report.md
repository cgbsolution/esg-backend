# 99. Gap closure: final report

Status on 16-Dec-2026: all nine workstreams are built, seeded for both sample companies and covered by tests.
Nothing is pushed or deployed. The API and the web app are separate repositories, both on `main`.

| Check | Result |
|---|---|
| API tests (`pytest tests`, live API on a fresh copy of the seeded database) | 397 tests, all pass (full run 396 of 397; the last one, a test-only file location, fixed and its file re-run: 14 of 14) |
| Browser tests (`npx playwright test`, fresh database) | 114 tests, all pass: the 30 functional tests (one worker, 9.2 min) and the 84 route and accessibility tests (two workers, 5.4 min), each on a fresh database |
| Every-route sweep and accessibility (`routes.spec.ts`, `a11y.spec.ts`) | 84 of 84: every route and tab for an administrator, assessor and contributor of both companies; review-queue keyboard; chip contrast |
| Bill reading, golden set (`pnpm eval:ocr`, offline reader) | Units consumed 6/6 (100%), billing period 6/6 (100%); target 95% |
| Web type check and production build (`tsc --noEmit`, `next build`) | Clean |

How to run it locally:

```
cd api
python -m scripts.migrate          # forward-only steps, recorded in EsgSchemaMigration
python -m seed.gap.run             # both companies; --tenant ktw|page-demo, --only <step>
python -m pytest tests             # ESG_API points the live-API suites at a running server
cd ../web
pnpm eval:ocr                      # offline reader; --provider anthropic is billed
npx playwright test                # E2E_BASE_URL, ESG_API_URL
```

## What was built

Commit hashes are `api` / `web`. Some commits were made under short messages ("update the features",
"issue resolved"); the files they carry are listed against the workstream they belong to.

### Foundation (before WS1)

Commits: `ef9fb62` (calculation baseline frozen as test snapshots), `b50f23b`, `b6d9879`, `cd1ed1d` / `89d4996`, `1f22c02`.

- Forward-only migrations (`app/esg/migrations/`, `scripts/migrate.py`), every step re-runnable.
- Tenant scoping in the session (`app/esg/tenancy.py`): once the company is known, every read of a table with
  `partition` is filtered and every write checked, on top of the router filters.
- Append-only audit log (database trigger refuses UPDATE, DELETE and TRUNCATE), with role, before, after and reason.
  Activity record values are guarded by a second trigger; a change is a superseding record.
- Engine version and an input manifest on every run (`app/esg/calc_manifest.py`); "Verify reproducibility" rebuilds
  from the manifest. Run titles are sentences; a restatement needs a reason.
- Per-company feature flags (`app/esg/flags.py`), jobs with retries and India-time schedules (`app/esg/jobs/`), one AI
  client that logs every call in `EsgAiCall` (`app/esg/ai/client.py`), one formatting module (en-IN, INR, lakh/crore
  grouping, DD-MMM-YYYY, April-March FY, Asia/Kolkata: `app/esg/formatting.py`, `web/src/lib/esg/format.ts`).
- Company configuration (`seed/tenants/*/tenant.json`): name, branding and display rules. No company name is hard-coded.
  The second company `page-demo` has placeholder site names marked TODO.
- One period control for the whole portal (`web/src/lib/esg/period.tsx`); the pages' own year pickers are gone.
  Tamil joins Hindi and Kannada on contributor screens.

### WS1 Anomaly checks and gated approval (`ff_anomaly`)

`c40d596` / `ded402b`. Files: `app/esg/quality/anomaly.py` (pure rules), `quality/service.py`, `routers/quality.py`,
`models_quality.py`, `seed/gap/anomalies.py`; web `review/`, `components/esg/review.tsx`, `quality-anomalies.tsx`.

- Every entry is scored on submit and nightly: unit slips (MWh keyed as kWh, and the reverse, with a one-click fix),
  ten-times spikes, zero where the site always reports, negative and physical bounds, month-on-month and
  same-month-last-year changes, history z-score, peer sites per thousand pieces, missing evidence, unit mismatch, and
  bill-reading checks. Thresholds are per company, metric and site type, versioned and audited.
- The review queue sorts flagged entries first. Its side panel shows the 13-month history and peer sites. A blocking
  flag can only be approved with a reason code and a justification of at least 20 characters, in the screen and in the
  API; bulk approval is all-or-nothing. Open blocks count against month close.

### WS2A Bills read into checked drafts (`ff_ocr`)

`fd84eb3` / `5f1e11b`. Files: `app/esg/intake/` (classify, read, parse, checks, offline reader), `routers/intake.py`,
`models_intake.py`, `scripts/eval_ocr.py`, `tests/fixtures/bills/` (synthetic bills and their golden answers); web
`intake/`, `components/esg/bills.tsx`, `scripts/eval-ocr.mjs`.

- Upload or email a bill; it is classified, read into a draft with boxes per field and split by month, and checked
  against what was typed. Confirming files submitted entries with the bill as evidence; they go through the review
  queue like any other entry. The same file twice is refused; page caps and unreadable photos fail with a reason.
- Per-field accuracy and site meters for administrators.

### WS2B Connectors (`ff_connectors`)

`5debaea`, `8d2c98b` / `6a77390`, `1a7c504`. Files: `app/esg/connectors/` (library, mapping, service, transports),
`routers/connectors.py`, `models_connectors.py`, `seed/gap/connectors.py`; web `connectors/`.

- ERP CSV, HRMS and meter connectors with versioned mapping templates (preview, then publish; a run pins its version).
- A run files accepted rows as submitted entries and keeps a rejected-rows file with the reason per row. Months not
  over are held. A connector never overwrites approved or personally entered values. Meter webhooks are signed and
  idempotent; a source that is down is retried; a failed run tells the lead without any secret in the message or log.

### WS3 Factor library and Scope 3 by line item (`ff_scope3_v2`)

`9adf61f`, `7e6b40f`, `dcdb1b9` / `cbba3b0`. Files: `app/esg/scope3/` (catalogue, engine, GWP, service), `calc_v2.py`,
`routers/factors.py`, `routers/scope3.py`, `models_scope3.py`, `seed/gap/scope3.py`, `docs/gap-build/factor-gaps.md`;
web `factors/`, `scope3/`, `components/esg/factor-library.tsx`, `scope3-v2.tsx`.

- Versioned factor library with maker-checker approval by a different person. A factor change shows its impact
  preview and flags the figures it moves; the next calculation has to be a restatement with a reason. Approving a
  factor set no longer runs a calculation by itself, so a final run never changes silently.
- All 15 Scope 3 categories with relevance (excluding one needs a reason), line-item imports with maker-checker,
  method mix (supplier-specific, average, spend) and a data-quality score per line, and supplier hotspots.

### WS4 Apparel: Higg and ZDHC (`ff_apparel`)

`b3988b2`, `30230cd` / `20c1ebf`. Files: `app/esg/apparel/higg.py`, `zdhc.py`, `routers/apparel.py`, `models_apparel.py`,
`seed/gap/apparel.py`, `docs/gap-build/ws4-apparel.md`; web `value-chain/higg/`, `chemistry/`.

- Higg FEM import: facilities mapped to partners, assessments wait for review, accepted ones pre-fill the supplier
  questionnaires and raise category 1's supplier-specific share; verified data outranks self-assessed.
- ZDHC MRSL conformance list; chemical inventories are screened against it and each failure raises a CAPA.

### WS5 Board paper (`ff_board_v2`)

`f41cdae`, `902922a` / `83a6507`, `24411ac`. Files: `app/esg/board/` (decompose, narrative, pack, service),
`routers/board.py`, `models_board.py`, `docs/gap-build/ws5-board.md`; web `dashboard/board-paper.tsx`.

- LMDI decomposition of the change in emissions into activity, mix and intensity effects, by site; the effects always
  add up to the total change. The headline is written from the facts; a reworded headline containing a number that is
  not in the facts is rejected and the template shown. The board pack names the runs and hashes behind its figures.

### WS6 Social, governance and SafeOps360 (`ff_social`)

`4f2da25`, `155422e` / `a5e91b0`, `919fc02`. Files: `app/esg/social/`, `app/esg/safeops360/` (client, mock, sync),
`routers/social.py`, `models_social.py`, `seed/gap/social.py`; web `social/`, `governance/`, `safeops360/`.

- BRSR social and governance forms with cross-table totals, a policy register with owners and documents.
- Safety figures come from the SafeOps360 feed (signed, per company). LTIFR is calculated with lineage to each
  incident and shown at 2 dp. A changed incident in a closed month raises a restatement instead of changing a figure.

### WS7 Supplier portal (`ff_supplier_portal`)

`cf2c705`, `d21df1c` / `ae585a9`. Files: `app/esg/suppliers/` (auth, checks, glossary, service, templates, translate),
`routers/suppliers.py`, `routers/supplier_portal.py`, `models_supplier.py`, `seed/gap/suppliers.py`,
`docs/gap-build/ws7-supplier-portal.md`; web `(public)/esg-supplier/`, `value-chain/campaigns/`, `supplier-answers/`.

- Sign-in by emailed link (and a one-time code), phone-first screens in English, Hindi, Kannada and Tamil, partial
  save, evidence upload and attestation. Suppliers see only their own requests.
- Campaigns with reminders on a schedule and a stop-reminders link. Answers are reviewed before use: accept (with a
  reason when a check blocks) or send back with comments per question. Only accepted answers count in BRSR figures.

### WS8 Cost curve, scenarios, Copilot and benchmarks (`ff_analytics`, `ff_copilot_v2`)

`2cb21be` / `8b6534d`. Files: `app/esg/analytics/` (macc, scenario, service), `app/esg/copilot/` (facts, tools,
offline), `routers/analytics.py`, `routers/copilot_v2.py`, `models_analytics.py`, `seed/gap/analytics.py`,
`docs/gap-build/ws8-analytics.md`; web `analytics/`, `copilot/`, `benchmarks/`.

- Abatement cost curve (NPV and cost per tonne, deterministic ordering) and scenarios with input and output hashes;
  a scenario with no projects equals the baseline.
- Copilot answers from lineage look-ups and cites the run hash and records; a number no look-up returned is removed.
  Benchmarks are shown only with a citation.

### WS9 Polish

`58b2633`, `8809e13`, `12c44aa` and the commit that finishes this report / `b3d062e`, `69231a0` and the commit with the proxy retry. Files: `app/esg/access.py`, `xbrl.py`,
`routers/assurance.py`, `routers/reporting.py`, `models.py`, `migrations/steps.py`, `seed/gap/polish.py`,
`tests/esg/test_ws9_polish.py`, `tests/esg/test_value_chain.py`, `tests/esg/test_supplier_portal.py`; web `assessor/`,
`brsr/`, `review/`, `quality/`, `benchmarks/`, `climate/`, `safeops360/`, `analytics/`, `materiality/`,
`components/esg/ui.tsx`, `components/esg/review.tsx`, `e2e/specs/routes.spec.ts`, `e2e/specs/a11y.spec.ts`.

- Company branding from configuration; no company name in code. Run descriptions are sentences.
- "Demo seed" wording removed from screens. Fictional peers and sample scenarios carry a "Sample data" badge.
- The XBRL note is now a "Filing readiness" panel for administrators: year locked, CIN, taxonomy entry point (a
  company setting, falling back to the server's) and the element map, with what is missing. An export is "official"
  only with an entry point and an element map.
- Assessor role: read-only across the ESG API (enforced once in `require_esg`, tested against every write route);
  raises and tracks queries on any figure; sees every value approved over a flag with the reason and justification,
  and every restatement with its reason; cannot reach Copilot drafting, connector settings or internal queues.
- Review queue keyboard: ArrowDown/j and ArrowUp/k move between rows, x selects, Enter opens, Escape closes.
  Severity chips meet WCAG AA contrast (checked by `a11y.spec.ts`).
- Seeded content for the sections that were empty: assessor queries (one answered), the locked year's year-end review
  (one outlier per site signed off with a reason), a Copilot draft and answer, a validated legacy import batch, the
  chemistry screen and its CAPAs, sample supplier documents and one answer sent back.
- `routes.spec.ts` visits every route and tab for an administrator, an assessor and a contributor of each company,
  and fails on console errors, empty tables, untranslated keys, "demo seed" text and the other company's name.
- Fixed on the way: CAPA numbers were unique across companies, so the second company's first CAPA failed. They are now
  unique per company (migration `0106`). The web app's API proxy retries a read once when a pooled connection to the
  API has just been closed (it showed as a rare "service cannot be reached" on a tab); writes are never retried.

## Migrations

Applied in this order by `python -m scripts.migrate`; each is recorded in `EsgSchemaMigration`.

| Id | Adds |
|---|---|
| 0001_foundation | flags, job runs, AI calls, notifications; audit role, before, after, reason; append-only audit trigger; record value guard; provenance on records; engine version, manifest, title and reason on runs |
| 0002_tenant_config | branding and display rules per company; sentence titles for existing runs |
| 0003_tamil | Tamil on contributor screens |
| 0004_quality | anomaly thresholds, findings, approval reasons |
| 0005_intake | documents, extractions, site meters |
| 0006_connectors | mapping templates and versions, connectors, runs, source rows |
| 0007_scope3 | factor library, Scope 3 relevance, mapping, import batches, lines, per-run line results |
| 0101_supplier_portal | supplier contacts and sign-in, questionnaire versions and translations, campaigns, review state |
| 0008_social | social and governance form fields, policy register, SafeOps360 feed |
| 0102_analytics | abatement projects, scenarios, cited benchmarks, Copilot turns |
| 0103_board | checked headlines, board packs |
| 0104_apparel | Higg imports, ZDHC list, findings |
| 0105_xbrl_label | rewords the stored taxonomy label (no "demo") |
| 0106_capa_ref_per_company | CAPA numbers unique per company instead of across companies |

## Feature flags

Stored per company in `EsgFeatureFlag`. A company without a row has the flag **off**: its pages are hidden and its API
refuses. The seed switches all ten **on** for the two sample companies (KTW and Page Demo). Administrators change them
in Settings; every change is audited.

| Flag | Covers | Default | Sample companies |
|---|---|---|---|
| ff_anomaly | anomaly checks in the review queue | off | on |
| ff_ocr | reading bills and invoices | off | on |
| ff_connectors | ERP, HR and meter connectors | off | on |
| ff_scope3_v2 | Scope 3 by line item, all 15 categories | off | on |
| ff_apparel | Higg and ZDHC | off | on |
| ff_board_v2 | board paper | off | on |
| ff_social | social and governance forms, SafeOps360 feed | off | on |
| ff_supplier_portal | supplier portal and campaigns | off | on |
| ff_analytics | cost curve, scenarios, cited benchmarks | off | on |
| ff_copilot_v2 | Copilot that answers from lineage | off | on |

## Definition of done

| # | Item | Status | Evidence |
|---|---|---|---|
| 1 | Original final run hashes unchanged; "Verify reproducibility" passes on all runs, restatements included | Met | `test_determinism.py` (snapshots frozen in `ef9fb62`), `test_foundation.py::test_every_issued_run_is_reproducible`, `::test_run_still_verifies_after_the_ledger_moves_on` |
| 2 | 382.4 kWh and 0 h flagged as block with explanations; no approval without justification in UI or API | Met | `test_quality.py::test_seeded_cases_are_flagged_and_sorted_first`, `::test_blocked_value_needs_a_reason_to_approve`, `review.spec.ts` |
| 3 | Bill → draft → confirm → review → approve → lineage with evidence link | Met | `test_intake.py::test_confirm_files_submitted_entries_for_the_review_queue` (through approval, a calculation run, the result's lineage and the bill's download), `intake.spec.ts` |
| 4 | `pnpm eval:ocr` ≥ 95% on units and billing period | Met (offline reader) | 100% and 100% on the golden set; the live Claude reader was not evaluated (billed) |
| 5 | Duplicate bill blocked | Met | `test_intake.py::test_same_file_twice_is_blocked` |
| 6 | ERP CSV run gives accepted entries and a rejected-rows file | Met | `test_connectors.py::test_erp_file_with_a_bad_unit_row`, `connectors.spec.ts` |
| 7 | Factor change shows impact preview and forces restatement; final runs never change silently | Met | `test_scope3.py::test_factor_change_previews_and_waits_for_a_restatement`, `::test_factor_set_approval_no_longer_runs_a_calculation` |
| 8 | Cat 1 method mix and DQI; Higg import raises supplier-specific share | Met | `test_scope3.py::test_overview_lists_all_15_categories_with_relevance_methods_and_dqi`, `test_apparel.py`, `apparel.spec.ts` |
| 9 | Board decomposition sums to the total; hallucination guard | Met | `test_board_decompose.py::test_effects_always_add_up_to_the_rounded_change`, `::test_a_reworded_headline_with_a_number_not_in_the_facts_is_rejected`, `test_board_api.py` |
| 10 | LTIFR from the SafeOps360 feed with incident lineage, at 2 dp | Met | `test_safeops360.py::test_closed_month_incident_change_restates_ltifr_with_lineage_to_the_incident`, `board.spec.ts` (tile matches `0.00 per mn h`) |
| 11 | Supplier portal e2e in Kannada on a phone; reminders fire | Met | `supplier-portal.spec.ts` (phone viewport, Kannada, partial save, return, resubmit), `test_supplier_portal.py::test_reminders_fire_on_schedule` |
| 12 | MACC and scenarios deterministic; no projects equals baseline | Met | `test_analytics_macc.py`, `test_analytics_scenario.py::test_no_projects_is_the_baseline_and_no_change_is_the_issued_year`, `::test_same_inputs_same_hashes` |
| 13 | Copilot cites; unverifiable numbers stripped | Met | `test_copilot_v2.py::test_why_scope2_rose_cites_the_run_hash_and_its_records`, `::test_a_number_no_lookup_returned_is_taken_out` |
| 14 | No "Kaveri", "demo seed", hash-only descriptions or duplicate FY controls; every route green, no console errors | Met | `routes.spec.ts` (84 of 84), `test_foundation.py::test_run_titles_read_like_sentences`, `period.spec.ts` |
| 15 | Cross-tenant access fails closed | Met | `test_foundation.py::test_other_tenants_rows_are_invisible`, `::test_writing_another_tenants_row_is_refused`, a `nothing_crosses_companies` test per module, `test_ws9_polish.py::test_overrides_are_tenant_scoped_and_engagement_bound` |
| 16 | All AI calls logged; no secrets in logs or repo | Met | `test_platform.py::test_every_ai_call_is_logged_even_when_it_fails`, `::test_copilot_answers_are_logged`, `test_intake.py::test_inbound_secret_is_never_logged`, `test_connectors.py::test_a_failed_run_tells_the_lead_and_keeps_secrets_out`; `.env` is not tracked; the local-only `.runtime/jwt_secret` is no longer tracked (`12c44aa`) but is still in earlier history |

The table of AI calls is `EsgAiCall` (the brief calls it `ai_calls`).

## Known limitations

- The live Anthropic paths (bill reading, board rewording, Copilot) were not run here because they are billed. The
  offline reader and planners were used, and the OCR figure above is for the offline reader.
- SafeOps360 is an in-process sandbox until API credentials are supplied. The older `sync_safety` path writes approved
  rows without checking the month lock.
- Turnover uses year-end headcount. The policy matrix ignores retire dates. Social forms for the year in progress
  (FY 2026-27) are dated to its year end. The English note on P3 E11 prints "1,000,000" instead of Indian grouping.
- Governance, SafeOps360, Chemistry and Higg screens are English only (manager screens). Hindi, Kannada and Tamil
  strings were machine-assisted and need a native speaker.
- Higg export column names are not checked against a real export; FDM is read like FEM and FSLM is not read.
- The sample's Scope 1 and 2 use illustrative factors, and the published factor set `IN-GENERIC` still carries
  "Generic demo value" citations. Published rows are never edited; replace them with a checked set version, approved
  by a second person, then a restatement run.
- Fictional entities keep a visible marker: "Page Demo (sample data)", "(demo)" after assurance firm, lab and RSL
  list names. These are the sample companies' own records, not product text.
- The locked year (FY 2025-26) predates the anomaly checks. Its "approved over a flag" list comes from a seeded
  year-end review: one real outlier per site, signed off by the sustainability lead.
- Downstream customers (Value chain › Disclosures) are empty; they need business input.
- The assessor works through its workspace for the locked year; the internal module screens and their APIs refuse it.
- Board paper: water is split at company level only; Scope 3 is not decomposed. KTW's FY 2026-27 LTIFR is "not yet
  computable" because two site-months of hours are missing in the sample.
- Scenarios are company-wide. SMS codes are held in an outbox (no SMS provider). Behind a proxy, the API must be
  told which proxies to trust (`ESG_TRUSTED_PROXIES`).
- A connector file upload, a calculation run or a restatement holds the single local API process for tens of seconds.
  Run the functional specs and the route sweep as two runs: together with three workers on one machine they time
  each other out (pages left loading, not wrong content).

## Factors marked `needs_source_check`

25 rows per company, seeded with no value and a `TODO:` citation; never used by a calculation until filled in,
approved by a second person and restated (details and where to look: `factor-gaps.md`).

- CEA_GRID_IN v1, v2, v3 (grid factor and CEA database version for FY 2022-23 to FY 2024-25 data)
- IPCC_ROAD_PETROL (CH4 and N2O by vehicle technology)
- DESNZ_FREIGHT_ROAD, _RAIL, _SEA, _AIR; DESNZ_TRAVEL_AIR, _RAIL_ROAD, _HOTEL; DESNZ_COMMUTE_BUS, _CAR, _TWO_WHEELER;
  DESNZ_WASTE_LANDFILL, _INCINERATION
- EEIO_IN_FABRIC, _YARN, _ELASTIC_TRIMS, _PACKAGING, _CHEMICALS, _SERVICES, _CAPITAL_GOODS, _FREIGHT, _TRAVEL
- AR6 GWPs for HFC-32, HFC-125, HFC-134a, HFC-143a and HCFC-22 (a refrigerant under AR6 reports "No AR6 GWP" until added)

## Needs business input

| Item | Where it goes |
|---|---|
| Page site names, codes and types (the `page-demo` sites are placeholders marked TODO) | `seed/tenants/page-demo/sites.json` |
| Legal name, CIN and logo for the real company | Settings, or `seed/tenants/<slug>/tenant.json` |
| PPP conversion factor source (for intensity per revenue in PPP terms) | Parameters, with its citation |
| A real Higg FEM/FDM export from Page | to confirm column names (`app/esg/apparel/higg.py`) |
| ERP system, export format and delivery (file drop, SFTP or API) | a connector template |
| SafeOps360 API base URL and credentials | server secret store, read by `app/esg/safeops360/client.py`; never in the repository |
| BRSR taxonomy entry point and element map | Settings (entry point) and `ESG_BRSR_TAXONOMY_ELEMENT_MAP` |
| Downstream customers and concentration | Value chain › Disclosures |
| Native-speaker review of Hindi, Kannada and Tamil | `web/src/components/esg/*` message files |

## Ten-minute demo

Locally, with `ESG_DEMO_ACCOUNTS=true`; the sign-in page lists the sample accounts per company.

1. **0:00 Overview** (sustainability.lead@ktw.demo). One period control in the header; the Overview shows one
   month strip and the count of entries blocked by a flag.
2. **0:45 WS1 Review queue**, April 2026. The 382.4 kWh grid entry is blocked ("looks like MWh keyed as kWh", with a
   ×1000 fix) and the 0 h entry is blocked as a missed reading. Open one: 13-month history and peer sites. Approve
   without a reason: refused. Move with j/k, select with x.
3. **1:45 WS2A Bills.** Upload `api/tests/fixtures/bills/bescom-ht-2026-05.pdf`: a draft with each field boxed on the
   bill, split by month. Confirm; the entries appear in the review queue with the bill attached. Upload it again:
   refused as a duplicate. After approval, the figure's lineage links the bill.
4. **2:45 WS2B Connectors.** Run the ERP CSV connector on a file with a bad unit: accepted rows go to review, the
   rejected-rows file names the reason per row.
5. **3:30 WS3 Factor library.** A grid row marked "Needs source check" (never used). Draft a factor change: the
   impact preview lists the figures it moves; approval by a second person flags them for a restatement. Scope 3 ›
   Category 1: method mix and data-quality score.
6. **4:30 WS4 Higg imports.** Import the sample, accept an assessment: category 1's supplier-specific share rises.
   Chemistry: the screen against the ZDHC list and the CAPAs it raised.
7. **5:15 WS5 Board dashboard.** The board paper: absolute emissions up, intensity down; activity, mix and intensity
   effects add up to the total; export the board pack with its run hashes.
8. **6:00 WS6 SafeOps360 feed.** LTIFR at 2 dp; open it to the incidents behind it. Social forms and the policy register.
9. **6:45 WS7 Supplier campaigns.** Open a supplier link in a phone-sized window, switch to Kannada, save part of the
   answers, submit. Back in Supplier answers: one is sent back with a comment; accept another.
10. **7:45 WS8.** Abatement cost curve; a scenario with no projects equals the baseline (same hash). Copilot: "Why did
    Scope 2 rise?" answers with the run hash and records cited.
11. **8:45 WS9.** Sign in as esg.admin@page.demo: the second company's branding and placeholder sites, no other
    company's name. BRSR › Filing readiness lists what is missing. Sign in as assessor@northgate-assurance.demo:
    the locked year, "Approved over a flag" with each reason and justification, restatements with reasons, raise a
    query; any change elsewhere is refused as read-only.
