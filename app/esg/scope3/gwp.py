"""100-year global warming potentials, per IPCC assessment report.

Only values checked against a published table are listed. A factor given per
gas needs every one of its gases here for the company's chosen set; when one is
missing, lines using the factor cannot be calculated and say why. AR6 values
for HFCs are not listed yet (see docs/gap-build/factor-gaps.md).
"""

from __future__ import annotations

GWP_SETS = ("AR5", "AR6")

# AR5: IPCC Fifth Assessment Report, WG I, Chapter 8, Table 8.A.1 (100-year, without climate-carbon feedbacks).
# AR6: IPCC Sixth Assessment Report, WG I, Chapter 7, Table 7.15, as tabulated by the GHG Protocol
#      "Global Warming Potential Values" (August 2024). Fossil methane is used for fugitive fossil methane only;
#      methane from combustion uses the non-fossil value.
GWP: dict[str, dict[str, float]] = {
    "AR5": {"CO2": 1.0, "CH4": 28.0, "CH4_FOSSIL": 30.0, "N2O": 265.0,
            "HFC-32": 677.0, "HFC-125": 3170.0, "HFC-134a": 1300.0, "HFC-143a": 4800.0, "HCFC-22": 1760.0},
    "AR6": {"CO2": 1.0, "CH4": 27.0, "CH4_FOSSIL": 29.8, "N2O": 273.0},
}

CITATION = {
    "AR5": "IPCC AR5 WG I (2013), Chapter 8, Table 8.A.1, GWP100",
    "AR6": "IPCC AR6 WG I (2021), Chapter 7, Table 7.15; GHG Protocol, Global Warming Potential Values (August 2024)",
}

# Refrigerant blends by mass fraction (ASHRAE 34 designations).
BLENDS: dict[str, dict[str, float]] = {
    "R-410A": {"HFC-32": 0.5, "HFC-125": 0.5},
    "R-32": {"HFC-32": 1.0},
    "R-134a": {"HFC-134a": 1.0},
    "R-22": {"HCFC-22": 1.0},
    "R-404A": {"HFC-125": 0.44, "HFC-143a": 0.52, "HFC-134a": 0.04},
}


def co2e(gases: dict[str, float], gwp_set: str) -> tuple[float | None, str | None]:
    """kg CO2e from kg of each gas. (None, reason) when a gas has no value in the set."""
    table = GWP.get(gwp_set) or {}
    missing = sorted(g for g in gases if g not in table)
    if missing:
        return None, f"No {gwp_set} GWP for {', '.join(missing)}."
    return sum(kg * table[g] for g, kg in sorted(gases.items())), None
