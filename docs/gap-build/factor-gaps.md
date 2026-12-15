# Factor gaps: values not checked against their source

Rule for WS3: where a number could not be checked against its published source while building, the library row is seeded with
`status = NEEDS_SOURCE_CHECK`, **no value**, and a citation that starts with `TODO:`. Such a row is listed in the library with a
"Needs source check" badge and is **never selected by a calculation**. To use it:

1. Someone with ESG.FACTOR_MANAGE opens it, enters the value from the source, and replaces the TODO citation with the exact
   table and row. Saving it with a real citation turns it into a draft.
2. They send it for approval. The impact preview is stored with it.
3. A different person with ESG.FACTOR_APPROVE approves it. If it moves any figure, those figures are flagged and the next
   calculation has to be a restatement run, with a reason.

The library is seeded per company by `python -m seed.gap.run` (step `scope3`, file `seed/gap/scope3.py`).

## Checked and approved at setup

These come from the cited tables and were checked while building. They are Scope 1 reference entries: Scope 1 and 2 are still
calculated from the published factor set (`IN-GENERIC`), and these are what a new set version is compared with.

| Code | Values (kg per TJ unless stated) | Source |
|---|---|---|
| IPCC_STAT_DIESEL | CO2 74,100 · CH4 3 · N2O 0.6 | IPCC 2006 Vol. 2 Ch. 1 Table 1.4; Ch. 2 Table 2.3 |
| IPCC_STAT_LPG | CO2 63,100 · CH4 1 · N2O 0.1 | as above |
| IPCC_STAT_NATURAL_GAS (PNG) | CO2 56,100 · CH4 1 · N2O 0.1 | as above |
| IPCC_STAT_PETROL | CO2 69,300 · CH4 3 · N2O 0.6 | as above |
| IPCC_STAT_FURNACE_OIL | CO2 77,400 · CH4 3 · N2O 0.6 | as above |
| IPCC_ROAD_DIESEL | CO2 74,100 · CH4 3.9 · N2O 3.9 | IPCC 2006 Vol. 2 Ch. 3 Tables 3.2.1, 3.2.2 |
| REFRIGERANT_R410A, R32, R134A, R22, R404A | kg of each gas per kg of blend | ASHRAE 34 composition; CO2e from the company's GWP set |

GWP values (`app/esg/scope3/gwp.py`): AR5 for CO2, CH4, N2O, HFC-32, HFC-125, HFC-134a, HFC-143a and HCFC-22 (IPCC AR5 WG I Ch. 8
Table 8.A.1). AR6 for CO2, CH4 (fossil and non-fossil) and N2O (IPCC AR6 WG I Ch. 7 Table 7.15).

## Needs a source check (seeded without a value)

| Code | What is missing | Where to look |
|---|---|---|
| CEA_GRID_IN v1, v2, v3 | All-India weighted average grid factor for data years FY 2022-23, FY 2023-24, FY 2024-25; the CEA database **version number** and publication date of each. Each row is set to apply to the reporting year after its data year (v1 → FY 2023-24, v2 → FY 2024-25, v3 → FY 2025-26). Change the validity if the company applies versions differently. | CEA, CO2 Baseline Database for the Indian Power Sector, user guide: https://cea.nic.in/cdm-co2-baseline-database/ |
| IPCC_ROAD_PETROL | CH4 and N2O for motor gasoline depend on the vehicles' emission-control technology; the row for the company's vehicles has to be chosen. | IPCC 2006 Vol. 2 Ch. 3 Table 3.2.2 |
| DESNZ_FREIGHT_ROAD, _RAIL, _SEA, _AIR | kg CO2e per tonne-km, the edition for the year | UK Government GHG Conversion Factors for Company Reporting (DESNZ): https://www.gov.uk/government/collections/government-conversion-factors-for-company-reporting |
| DESNZ_TRAVEL_AIR, _RAIL_ROAD, _HOTEL | kg CO2e per passenger-km (air with radiative forcing), per room night | as above |
| DESNZ_COMMUTE_BUS, _CAR, _TWO_WHEELER | kg CO2e per passenger-km | as above |
| DESNZ_WASTE_LANDFILL, _INCINERATION | kg CO2e per tonne | as above |
| EEIO_IN_FABRIC, _YARN, _ELASTIC_TRIMS, _PACKAGING, _CHEMICALS, _SERVICES, _CAPITAL_GOODS, _FREIGHT, _TRAVEL | kg CO2e per rupee at the year's prices, and the sector mapping | An India environmentally-extended input-output model, for example one derived from Exiobase |
| GWP, AR6, for HFC-32, HFC-125, HFC-134a, HFC-143a, HCFC-22 | Not in the AR6 table in `gwp.py`. A refrigerant factor under AR6 reports "No AR6 GWP for …" and cannot be calculated until they are added. | IPCC AR6 WG I Ch. 7 Table 7.SM.7; GHG Protocol "Global Warming Potential Values" (August 2024): https://ghgprotocol.org/sites/default/files/2024-08/Global-Warming-Potential-Values%20%28August%202024%29.pdf |

## Values already in use that are demo values

The published factor set `IN-GENERIC` (versions 1 and 2, seeded by `seed.esg_demo`) holds generic demo values in realistic ranges.
Each of its rows says "Generic demo value — verify against the current published source before filing." Engine 2 uses its
Scope 3 rows as the lowest fallback (below supplier, site, national and default library factors; data-quality geography score 3,
reliability score 4) until library factors for the same activity are approved. Before any real filing, replace that set with a checked one (a new set version, previewed,
approved by a second person, then a restatement run).

## Generated demo data (not real)

- The category 1 purchase register for FY 2025-26 (one line per supplier) is generated from the demo value-chain register.
- The three supplier-specific factors left for approval (`SUP_VCP_002_C1`, `SUP_VCP_037_C1`, `SUP_VCP_076_C1`) are generated. Their
  citations say so.
- For the PAGE_DEMO company, every relevance justification ends with "TODO: business team to confirm for the company."
