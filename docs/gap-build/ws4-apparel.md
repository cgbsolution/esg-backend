# WS4. Apparel standards: Higg FEM and ZDHC chemistry

The company imports Higg FEM facility exports and keeps a ZDHC chemistry record for its suppliers. Higg data lands in a review queue and pre-fills the supplier's questionnaire. An accepted assessment becomes the supplier's own Scope 3 figure, and a verified one ranks above a self-assessed one. Chemical inventories are screened against the company's ZDHC conformance list. Wastewater tests are judged against the ZDHC limits. Problems from either become findings on the partner, and the existing contradiction check reads those findings. Everything is behind `ff_apparel`, so a company that does not make apparel sees none of it.

## What the company does

| Screen | For |
|---|---|
| Value chain › Higg imports | Upload a Higg FEM export (CSV or XLSX). Review each facility: its figures by source, its checks, and the share of output and tCO₂e that accepting would use. Accept, or return with a comment. A blocking check needs a reason code and a justification of at least 20 characters. Other tabs: the facility map (facility → partner, and the company's share of the facility's output), the import history, and the column template (administrators can change the headers and units to match their own export). The sample export is a synthetic file of five fictional facilities. |
| Chemistry › Suppliers | Per supplier: inventory lines (manual or spreadsheet upload), conformance per product, findings, and wastewater tests (enter a lab report parameter by parameter). "Screen inventory" screens one supplier. |
| Chemistry › ZDHC list & limits | Upload the ZDHC MRSL conformance list or a ZDHC Gateway export that the company maintains. Search the current list. See the wastewater limits with their citations; an administrator can tighten a limit, with a reason. |
| Chemistry (existing tabs) | Site screening now also checks each product against the current ZDHC list. A product not on it shows "Not on the ZDHC list". "Run screening" also screens every supplier inventory. |

## Design decisions

| # | Decision | Why |
|---|---|---|
| A1 | The import reads a file, not the Higg API. The columns are a per-company template (`settingsJson.higgColumns`): a header and a unit for each figure. The default matches the sample export. Changing it is admin-only and audited as a config change. | No API access is assumed. Real Higg exports differ between modules and versions and run to thousands of columns, so the headers cannot be hard-coded. |
| A2 | Each facility row is an `EsgHiggAssessment` with full provenance: `sourceType = higg_import`, `sourceRef` (file and row), the file as evidence (SHA-256), who imported it and when, and a hash of the row's content. A row already imported unchanged is skipped. A changed row replaces the one still waiting. The hash is taken over normalised values, so the same figures from a CSV and an XLSX are the same row. | "Everything flows through the review queue." Re-importing a file changes nothing. |
| A3 | Energy is read in energy units only (GJ, MWh, kWh). Litres of diesel or tonnes of coal are not converted. | A conversion needs a calorific value. The export states one; the portal does not guess. |
| A4 | Checks on each assessment: negative values (blocking), no Scope 1 or 2, no share of output, data more than a year older than the financial year, a year-on-year jump above 1.5×, and a note that self-assessed data ranks below verified. | The same rule as the WS1 and WS7 queues: a block needs a reason and a justification. |
| A5 | Accepting sets the partner's supplier-specific Scope 3 figure. The figure is the sum over the partner's accepted facilities for the year of (Scope 1 + 2) × the company's share of output. The share is the facility map's, else the supplier's accepted questionnaire answer. A verified figure is never replaced by an unverified one from another source. The WS3/WS7 rule then applies: in an issued year every figure that moves gets a `SCOPE3_DATA` flag, and a final run waits for a restatement. | Only human-approved records are calculation inputs. |
| A6 | In the Scope 3 engine, a supplier's own figure scores reliability 1 when verified and 3 when not. Verified means the Higg verification status reads as verified, for every facility counted. The line's factor label names its source ("Supplier's Higg FEM, accepted in review (verified)"). | Verified Higg data ranks above self-assessed in the method ladder. |
| A7 | Determinism: an override carries its source and verification only when it is not a plain survey figure. Untagged overrides hash exactly as before, so every run made before WS4 still verifies. Tagged ones are packed into the run manifest and reproduce. | Old hashes must not change. |
| A8 | Waiting and accepted assessments pre-fill the supplier's questionnaire (`EsgSupplierPrefill`, source `HIGG_FEM`): Scope 1 + 2, energy, water, waste, renewable share, and "verified" when every facility is verified. The supplier confirms with "Use this". A returned assessment withdraws its figures. | Suppliers confirm rather than re-type, and nothing is filled in silently. |
| A9 | The ZDHC list is a reference file the company uploads and maintains. A new upload becomes current and the old one is kept. Matching is by product name, plus the formulator when both sides give one (legal suffixes such as Pvt Ltd are ignored). Conformance per product: on the list at level 1–3 (conformant), on the list as not conformant or past its validity (non-conformant), not on the list (`NOT_FOUND`). A CAS number on the MRSL or RSL is non-conformant whatever the list says. | ZDHC data is licensed and changes, so the portal ships no list. |
| A10 | Supplier problems become findings on the partner (`auditFindingSummary.findings`, source `ZDHC` or `ZDHC_WASTEWATER`, with who recorded them). Chemistry findings (area "Chemical management") go on the partner's latest year. A failed wastewater test (area "Wastewater") goes on the year the sample was taken. Each sync replaces the ZDHC findings and keeps the site-audit ones, is audited with before and after, and re-scores the partner's questionnaires waiting for review. | The existing contradiction check then flags a "Yes" to MRSL conformance or wastewater compliance, with no new rule. |
| A11 | Wastewater limits are ZDHC Wastewater Guidelines V2.2 (September 2024) foundational limits for textiles: Table 3 for conventional parameters and anions, Table 2 for heavy metals. Each is seeded `verified` with its citation. A result in a unit other than the limit's is refused, not converted. A parameter with no limit is kept, but not judged. | A wrong unit must not pass silently. |
| A12 | `ff_apparel` off: every Higg and Chemistry route answers 404, the menu hides Chemistry and Higg imports, the questionnaire drops its chemistry and wastewater questions, and the BRSR block drops the apparel conformance metrics. | One flag hides the apparel features for non-apparel customers. |

## Data

Migration `0104_apparel`. New tables: `EsgHiggImport`, `EsgHiggFacility`, `EsgHiggAssessment`, `EsgZdhcList`, `EsgZdhcProduct`, `EsgZdhcWwLimit`, `EsgSupplierChemical`, `EsgSupplierWwTest`. Each has `partition`, and the record tables carry the provenance columns. New columns:
- `ValueChainPartner`: `scope3Source`, `scope3Verified`, `scope3SourceRef`. Existing figures are back-filled as `supplier_portal`.
- `EsgSiteChemical`: `zdhcLevel`, `zdhcProductId`, `screenNote`.

The demo seed (`seed/gap/apparel.py`, safe to run again) adds the following per company:
- The ZDHC limits.
- The five fictional Higg facilities of the sample, mapped to five flagged FY 2025-26 partners with a share of output.
- The sample import: five assessments waiting for review, with the questionnaires pre-filled. None is accepted, because FY 2025-26 is issued and accepting asks for a restatement.
- A synthetic conformance list. It is generated, not a ZDHC Gateway export, and holds every site product and most supplier products.
- Inventories for three suppliers. One product is not on the list, which gives a finding and a contradiction on that mill's "Yes" to MRSL conformance.
- Wastewater tests for two suppliers, with one COD result above the limit.

## Known limits

- The Higg export's real column names have not been checked against a live export. The template exists for that reason.
- FDM files are read like FEM. FSLM is not read.
- The sample's Scope 1 and 2 are worked out from its energy columns with IPCC defaults and one grid factor, for the sample only.
- The Higg and Chemistry screens are in English only. They are manager screens; the supplier sees the pre-filled figures in the portal in all four languages.

## Tests

- `tests/esg/test_apparel.py` (12, in-process, rolled back):
  - The sample files 5 assessments with provenance, pre-fills the 5 partners' questionnaires, and once accepted raises category 1's supplier-specific share and improves its DQI (calculated without saving a run).
  - Verified against self-assessed reliability: 1 against 3, in the engine and in a restated run's lines. A self-assessed figure does not replace a verified one.
  - Duplicates are skipped; an unmapped facility waits until it is mapped; returning an assessment withdraws the pre-fill.
  - A blocking check needs a reason and a justification.
  - The template is admin-only and audited.
  - A product not on the list is `NOT_FOUND`, becomes a Chemical management finding and an `AUDIT_CONTRADICTION` on the MRSL answer, and clears when it is removed.
  - An inventory upload replaces the last one.
  - A failed wastewater test becomes a finding in the year it was sampled; a wrong unit and a future date are refused.
  - Limit changes are admin-only and audited.
  - Flag off: 404s and the questions are hidden.
  - Nothing crosses companies.
  - Earlier runs still verify, and a restatement with Higg data reproduces.
- `web/e2e/specs/apparel.spec.ts`:
  - The five facilities wait for review, and re-importing the sample changes nothing. Accepting a verified facility sets Scope 3 and asks for a restatement.
  - A supplier product not on the list is flagged and becomes a finding. A COD result above the limit fails. The reviewer of that supplier's answers sees both contradictions.
