# WS8. Cost curve, scenarios, Copilot v2, cited benchmarks

The company can see what each abatement project costs per tonne it cuts, carry its last final year forward under chosen assumptions, ask questions that are answered only from look-ups with a citation on every figure, and compare itself with published peer figures that name their source. The cost curve, scenarios and benchmarks are behind `ff_analytics`; the Copilot is behind `ff_copilot_v2`. Migration `0102_analytics`.

## Screens

| Screen | For |
|---|---|
| Improve › Abatement cost curve (`/analytics/macc`) | Bars run from cheapest to dearest; width is the yearly abatement, height the cost per unit. Filter by unit (tCO2e, GJ, kL), status and site. The project table shows capex, running-cost change, life, cost per unit, whether the savings are validated, and the linked mission objective. People with ESG.STRATEGY add and edit projects. |
| Improve › Scenarios (`/analytics/scenarios`) | Saved scenarios; pick two to four to compare side by side. "New scenario" opens the builder: horizon (2030 or 2035), production and turnover growth, grid factor (flat, % a year, or given values), renewable electricity targets by year, and the projects to switch on. The preview recomputes as you type. |
| A saved scenario (`/analytics/scenarios/{id}`) | Chart with and without the projects against the targets, the targets met or missed, the year table, the base run hash, and whether it still recomputes to the saved hashes. Download CSV. Include in the board pack (WS5 reads `inBoardPack`). Archive. |
| Report › Copilot (`/copilot`) | With `ff_copilot_v2` on: suggested questions, the conversation, a [C#] chip on each figure that opens its lineage, record, run or page, a "Could not verify" note when a figure was taken out, and the person's own conversations. The narrative drafting panel stays below. Assessors get the chat (as "Ask the data" in their menu), locked periods only and nothing about suppliers. |
| Board › Peer benchmarks (`/benchmarks`) | With `ff_analytics` on, only cited figures: value, statistic, period, peer set, publisher, title, year, link or page, and whether someone has checked it against the source. The page is out of the menu until the company has one cited figure (`/me` returns `hiddenPages`). Admins add figures; someone other than the person who entered a figure marks it checked. Without the flag the older demo-peer screen shows. |

## Design decisions

| # | Decision | Why |
|---|---|---|
| A1 | Cost per unit = net present cost ÷ lifetime abatement. Net present cost is capex plus the yearly running-cost change discounted at the company's `DISCOUNT_RATE` (Settings, default 10 %) over the life. Abatement is not discounted. Projects whose lifetime abatement is zero or less are listed as not on the curve. | The usual MACC definition; the rate is the company's own, and changing it is audited in Settings. |
| A2 | Bars sort by cost, then larger abatement first, then id. Dropped projects are left off. | Ties are ordered the same way every time. |
| A3 | A project's savings count only through the benefit register. The curve shows the benefit's status (validated, awaiting validation, rejected, not claimed); it never marks a saving as achieved by itself. | The "independently validated savings" rule. |
| A4 | The scenario base is the latest locked complete financial year with an issued run, else the latest complete year. Entity totals come from that run's results; electricity by source from the records behind them. The run id and hash are stored with the scenario. | "Baseline = latest final run". The scenario says which run it started from and warns when a newer run exists. |
| A5 | Each year scales the base by its drivers: Scope 1 and energy with production, Scope 2 with electricity × grid factor × non-renewable share, Scope 3 with turnover. Grid factor and renewable share follow straight lines between the given points. A project is active from its start year for its life. A cut larger than what is left stops at zero and the year is marked "capped". Water projects are listed but not modelled. | Simple, explainable, and with nothing changed every year equals the base exactly. |
| A6 | The engine is pure Decimal with a version number. Inputs (base figures, assumptions, project snapshot, targets) and outputs are stored with SHA-256 hashes of their canonical JSON. Opening a scenario recomputes it and checks both hashes and the stored outputs against their hash. | Determinism is checkable: a tampered or drifted scenario says so and should not go in a board paper. |
| A7 | Targets inside the horizon come from the climate target's near-term step (Scope 1+2) and mission objectives whose metric the engine projects. Each is met or missed in its year. | "Compared with mission targets". |
| A8 | Copilot v2 answers with tool calls only: `get_metric`, `get_lineage`, `get_decomposition` (Scope 2 by LMDI: electricity, renewable share, grid factor), `list_anomalies`, `get_mission_status`, `get_supplier_status`, `search_disclosures`. All read; none writes. Each figure a tool returns is registered as a citation C1, C2 … with its link, and the run hash where there is one. | Answers come only from data, and every number can be followed to its source. |
| A9 | After the model answers, the server checks every number. A number no tool returned is replaced by "—", citations nobody issued are dropped, and a note says how many figures were taken out. A number that matches exactly one cited figure gets its citation added if the model left it off. The model's own draft is kept on the turn when it was changed. | "Numbers not found in tool outputs are stripped." Tested with a planted figure. |
| A10 | Access: ESG.COPILOT, or ESG.ASSURE for assessors (locked periods only, no anomaly or supplier look-ups). Suppliers have no route to it. Site visibility applies to every look-up. A conversation is visible only to the person who had it. Every turn is a row in `EsgCopilotTurn`, an `ai_calls` row (purpose `copilot.answer`) and an audit entry. | Role-aware, read-only, logged. |
| A11 | A benchmark cannot be saved without a link or a page/table reference, a publisher, a title, a year and a peer-set description of at least 10 characters. It starts as "not yet checked against the source"; the person who entered it cannot mark it checked. No benchmark is seeded. | Each value carries its citation, and the tab stays hidden until a cited dataset exists. |
| A12 | Write routes commit before they answer (`@committed`). | A screen that reads straight after saving sees the save (found in WS7). |

## Demo data (`seed/gap/analytics.py`)

Thirteen projects per demo company: the four climate levers of the net-zero target and up to nine electricity and water savings from the benefit register (kWh turned into tCO2e at the published grid factor). Capex, running-cost change and life are planning assumptions with a fixed spread, every one marked `needsSourceCheck`. Two scenarios: "Approved plan to 2030" (in the board pack) and "Full lever set with PPA to 2035". Re-running the seed refreshes seeded projects nobody has edited and recomputes seeded scenarios whose inputs moved; anything a person saved is left alone.

## API

`/api/esg/analytics`: `GET setup`, `GET|POST projects`, `PUT projects/{id}`, `GET macc`, `POST scenarios/preview`, `GET|POST scenarios`, `GET scenarios/compare?ids=`, `GET|PATCH scenarios/{id}`, `GET scenarios/{id}/export.csv`, `GET|POST benchmarks`, `POST benchmarks/{id}/checked`.
`/api/esg/copilot/v2`: `GET suggestions`, `POST ask`, `GET conversations`, `GET conversations/{id}`.

## Acceptance

| Check | Where |
|---|---|
| The cost curve orders by cost | `test_analytics_macc.py`, `test_analytics_api.py::test_macc_orders_by_cost…`, e2e `analytics.spec.ts` (bars by `data-cost`) |
| A zero-project scenario equals the baseline exactly | `test_analytics_scenario.py`, `test_analytics_api.py` (equals the issued run's figures), e2e (every year equal in the builder) |
| Saved scenarios reproduce; tampering shows | `test_analytics_api.py` |
| "Why did Scope 2 at S05 rise" cites the run hash and records | `test_copilot_v2.py`, e2e |
| A planted figure is stripped | `test_copilot_v2.py` (`9,99,999.5` and a made-up citation) |
| Tenant and role isolation, flags off | `test_analytics_api.py`, `test_copilot_v2.py` |
| Benchmarks need a citation; hidden until one exists; creator cannot check | `test_analytics_api.py`, e2e |

## Known limits

- The live Anthropic path of the Copilot was not run here (it is billed); the demo uses the offline planner, which answers the four suggested questions and simple metric look-ups.
- Scenario drivers are company-wide. Site-level scenarios and Scope 3 by category are not modelled.
- Observed while testing: a connector file upload holds the API process for tens of seconds, and other requests wait behind it. The analytics browser test allows for that; the upload itself is outside WS8.
