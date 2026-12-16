# WS5. Board paper

The board dashboard explains why each headline figure moved, not only that it moved. Every tile shows where its mission's glide path stands, and a board pack PDF footnotes every figure with the outputs hash of the calculation run it came from. The headline is written by a template from a small set of facts. An AI may reword it, but the rewording is shown only when every number in it is one of the facts'. Behind `ff_board_v2`. Migration `0103_board`.

## Screens

| Screen | For |
|---|---|
| Board › Board dashboard (`/dashboard`) | With `ff_board_v2` on, the board paper replaces the old headline KPI row; mission status, close readiness, assurance and the mission cards stay below it. It has: the **headline** (marked "Template" or "AI-reworded, numbers checked", with a "Reword with AI" button for ESG.EXEC when AI is on, and a note when a rewording was rejected and why); **four KPI tiles** (Scope 1+2, energy, water consumption, waste), each with its year-on-year change, its intensity (per ₹ crore, per USD mn PPP with the factor's citation and set version, or per piece) and its target line; **Why it moved**, a waterfall and table for the chosen figure, split by turnover or by production site by site; **seven more tiles** (Scope 3 with % supplier-specific, renewable electricity share, water withdrawal by source with the water-stress flag, waste recovered vs disposed, LTIFR at 2 dp with the SafeOps360 feed, women in workforce, share paid at least minimum wage); the **scenarios** marked for the pack, each recomputed; and the **packs** exported for the year with their hashes. |
| Board › Site dashboard (`/dashboard/plant`) | With the flag on, a "Why it moved at this site" card: the same split for the site, against its own production. A site without production in both years says so. |
| Board pack (`GET /api/esg/board/pack.pdf`) | A4 PDF: cover with the runs used, headline and its facts, key figures with glide path and status, intensity three ways, a waterfall per KPI, the other tiles, missions, value chain, open assurance queries, the close, and the scenarios in the pack. Each page ends with footnotes naming the run (kind, title, date, engine version) and its full outputs hash. |

## Design decisions

| # | Decision | Why |
|---|---|---|
| B1 | **Decomposition.** LMDI-I over the issued run's results (`board/decompose.py`, pure `Decimal`). By turnover: KPI = turnover (₹ crore) × KPI per ₹ crore, the BRSR intensity, giving activity and intensity effects. By production: KPI = Σ pieces × site share of pieces × site KPI per piece over the sites that produced in both years, giving activity, mix and intensity effects. What other sites carry (offices, warehouses, a site that started or stopped) is one "other" effect, so the effects always add up to the company's change. The rounded effects add up to the rounded change; any rounding gap goes to the largest effect. | The prompt's activity / intensity / mix split. A board can see that emissions rose because the business grew while each rupee or piece got cleaner. |
| B2 | Site figures are the per-site FY results of the run (Scope 1 + Scope 2 location-based, energy, waste). Production per site comes from the records behind the run's `PRODUCTION_PIECES` result. Water consumption has no site results, so on the production basis it is split at company level against total production, and the screen says so. | Every input is a figure of the run being explained. |
| B3 | **Targets on every tile.** The objective whose metric is the tile's figure gives the glide path for the paper's year: baseline + (target − baseline) × share of the time passed. The status uses the mission pages' rule on the tile's own figure: on track when progress ≥ time passed, at risk when ≥ half of it, off track below. Where no objective tracks a figure the tile says "No target set for this figure". Renewable electricity shows the renewable-energy objective, and the waste split shows the waste-to-landfill (disposed) objective, each labelled. | The same rule as `/missions`, so the two pages never disagree. |
| B4 | **Intensity three ways.** Per ₹ crore and per USD mn PPP are results of the run. The PPP factor is `PPP_INR_PER_USD` in the published factor set, shown with its citation and set version (configurable, cited, versioned). Per piece is the run's result where one exists (Scope 1+2, water). Energy and waste per piece are the run's figure ÷ its pieces, marked "worked out" with the formula. | |
| B5 | **New tiles.** Renewable electricity = (PPA + on-site solar kWh) ÷ all electricity kWh, from the records behind the run's Scope 2 and renewable-energy results. Water by source: borewell = groundwater; municipal and tanker = third-party; rainwater = rain; no surface source is recorded, and the tile says so. Water stress: sites with exposure ≥ 4 of 5 under SSP2-4.5 for 2030 in the climate-risk register, with their share of withdrawal and the rule printed. Minimum wage: (paid equal to + more than minimum wage) ÷ headcount over the BRSR P5 E2 rows. LTIFR: the run's figure at 2 dp, how many of its records came through SafeOps360, the last sync, and the year in progress from the feed. | Each is a figure of the run or two figures of the same run side by side, never a new estimate. |
| B6 | **Headline.** `narrative.template` writes three to five sentences from facts only: the Scope 1+2 decomposition, mission counts, the earliest open close month and open assurance queries. Same facts, same words. | "Deterministic template first." |
| B7 | **AI rewording.** `board.polish` (fast model, offline stand-in in the demo) gets the facts and the draft as JSON and is told to use only the facts' numbers exactly as written. The server then reads every number in the answer, Indian or western grouping. One that is not a fact or a number of the template, or an answer that is not three to five sentences, is rejected: the template is shown, and the rejection, the AI's text and the unknown numbers are kept in `EsgBoardNarrative`. A rewording is shown only while the facts it was checked against (by SHA-256) still hold, and it is checked again when shown. Every request is an `ai_calls` row (purpose `board.polish`) and an audit entry. | The prompt's "validate every number; reject and fall back to the template". |
| B8 | **Pack.** Helvetica only, with ₹ written as "Rs", as in the BRSR export, so no new font. Written uncompressed so its text can be searched. Waterfalls are drawn as rectangles; the axis starts above zero and the page says where. Each export is a row in `EsgBoardPack` (SHA-256, size, pages, runs, scenarios, which headline was shown) and an audit entry; the hash is also sent as `X-Board-Pack-Sha256`. | "Every figure footnoted with its calculation run hash." |
| B9 | **Colours.** Waterfall totals are slate; added is clay and removed is river. That pair passed the palette check for lightness, chroma and colour-blind separation (pine was too grey). The sign is printed on every step, so colour is never the only cue. Statuses carry an icon and a word. | Existing tokens only. |
| B10 | Access: reading needs ESG.EXEC or ESG.READ, like the board dashboard. Rewording needs ESG.EXEC and AI switched on (mock or Claude provider). The site split follows ESG site scope. Every query is scoped to the company. | |

## API

`/api/esg/board`: `GET paper?fy=&compare=&basis=TURNOVER|PRODUCTION`, `POST narrative/polish` (`{fy, compare, basis}`), `GET pack.pdf?fy=&compare=&basis=`, `GET site?plantId=&fy=&compare=`.

## Demo figures (KTW, FY 2024-25 → FY 2025-26, from the seeded run)

Scope 1+2 rose 3.6 % to 55,156.1 tCO2e, while intensity per ₹ crore fell 5.3 %. Turnover growth added 4,875.9 tCO2e and lower intensity removed 2,971.8 tCO2e. By production, site by site: production added 1,345.7, the mix took off 14.6, intensity added 561.4 and the three sites without production added 11.5.

## Acceptance

| Check | Where |
|---|---|
| Seed data: absolute up, intensity down; activity + intensity = change within 0.01 % | `test_board_decompose.py` (seed figures, 300 random cases), `test_board_api.py::test_the_seed_year_reads…`, e2e `board.spec.ts` |
| A made-up number in a mocked AI answer is rejected and the template shown | `test_board_decompose.py` (`4,900`, a `17 %` forecast), `test_board_api.py::test_a_made_up_number…` (answer replaced with `4,999.9`: template shown, rejection stored, `ai_calls` logged, audited) |
| A rewording that keeps every number is shown | `test_board_api.py`, e2e |
| Every tile has its target or says it has none | `test_board_api.py`, e2e |
| The pack names its runs' hashes and is kept with its SHA-256 | `test_board_api.py::test_the_pack…`, e2e (download) |
| Site split; site scope; the other company; flag off | `test_board_api.py` |

## Known limits

- The live Anthropic path of `board.polish` was not run (it is billed). The demo uses the offline rewording, which swaps a few words and keeps every number.
- Water consumption is split at company level on the production basis (no site results). Scope 3 is not decomposed.
- The KTW year in progress (FY 2026-27) shows LTIFR as not yet computable: two site-months of manhours are missing in the seed. The tile and the pack print the engine's own reason.
