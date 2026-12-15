"""The 15 GHG Protocol Scope 3 categories, the activities a factor can apply to,
and how the ledger's own Scope 3 entries become lines."""

from __future__ import annotations

CATEGORIES: dict[int, tuple[str, str]] = {
    1: ("Purchased goods and services", "UPSTREAM"),
    2: ("Capital goods", "UPSTREAM"),
    3: ("Fuel- and energy-related activities", "UPSTREAM"),
    4: ("Upstream transportation and distribution", "UPSTREAM"),
    5: ("Waste generated in operations", "UPSTREAM"),
    6: ("Business travel", "UPSTREAM"),
    7: ("Employee commuting", "UPSTREAM"),
    8: ("Upstream leased assets", "UPSTREAM"),
    9: ("Downstream transportation and distribution", "DOWNSTREAM"),
    10: ("Processing of sold products", "DOWNSTREAM"),
    11: ("Use of sold products", "DOWNSTREAM"),
    12: ("End-of-life treatment of sold products", "DOWNSTREAM"),
    13: ("Downstream leased assets", "DOWNSTREAM"),
    14: ("Franchises", "DOWNSTREAM"),
    15: ("Investments", "DOWNSTREAM"),
}

# activity type -> (label, unit, scope, categories it belongs to; empty = any)
ACTIVITIES: dict[str, tuple[str, str, str, tuple[int, ...]]] = {
    "spend.fabric": ("Spend on fabric", "INR", "S3", (1,)),
    "spend.yarn": ("Spend on yarn", "INR", "S3", (1,)),
    "spend.elastic_trims": ("Spend on elastic and trims", "INR", "S3", (1,)),
    "spend.packaging": ("Spend on packaging", "INR", "S3", (1,)),
    "spend.chemicals": ("Spend on dyes and chemicals", "INR", "S3", (1,)),
    "spend.services": ("Spend on services", "INR", "S3", (1,)),
    "material.cotton_fabric": ("Cotton fabric bought", "kg", "S3", (1,)),
    "material.synthetic_fabric": ("Synthetic fabric bought", "kg", "S3", (1,)),
    "material.yarn": ("Yarn bought", "kg", "S3", (1,)),
    "spend.capital_goods": ("Spend on machinery and buildings", "INR", "S3", (2,)),
    "wtt.diesel": ("Diesel: well-to-tank", "L", "S3", (3,)),
    "td_loss.grid_electricity": ("Grid electricity: transmission and distribution losses", "kWh", "S3", (3,)),
    "freight.road": ("Road freight", "tkm", "S3", (4, 9)),
    "freight.rail": ("Rail freight", "tkm", "S3", (4, 9)),
    "freight.sea": ("Sea freight", "tkm", "S3", (4, 9)),
    "freight.air": ("Air freight", "tkm", "S3", (4, 9)),
    "spend.freight": ("Spend on freight", "INR", "S3", (4, 9)),
    "waste.landfill": ("Waste to landfill", "t", "S3", (5, 12)),
    "waste.recycling": ("Waste recycled", "t", "S3", (5, 12)),
    "waste.coprocessing": ("Waste co-processed", "t", "S3", (5,)),
    "waste.incineration": ("Waste incinerated", "t", "S3", (5, 12)),
    "travel.air": ("Air travel", "pkm", "S3", (6,)),
    "travel.rail_road": ("Rail and road travel", "pkm", "S3", (6,)),
    "travel.hotel": ("Hotel nights", "night", "S3", (6,)),
    "spend.travel": ("Spend on travel", "INR", "S3", (6,)),
    "commute.mixed": ("Commuting, mixed modes", "pkm", "S3", (7,)),
    "commute.bus": ("Commuting by bus", "pkm", "S3", (7,)),
    "commute.two_wheeler": ("Commuting by two-wheeler", "pkm", "S3", (7,)),
    "commute.car": ("Commuting by car", "pkm", "S3", (7,)),
    "spend.leased_assets": ("Spend on leased warehouses and offices", "INR", "S3", (8, 13)),
    "eol.textile": ("Textiles sold: end of life", "t", "S3", (12,)),
    # Reference factors for Scope 1 and 2. Those scopes are calculated from the published factor set;
    # these entries are what a new set version is checked against.
    "electricity.grid": ("Grid electricity", "kWh", "S2", ()),
    "fuel.diesel": ("Diesel (gas/diesel oil), combustion", "TJ", "S1", ()),
    "fuel.lpg": ("LPG, combustion", "TJ", "S1", ()),
    "fuel.natural_gas": ("Natural gas, combustion", "TJ", "S1", ()),
    "fuel.petrol": ("Petrol (motor gasoline), combustion", "TJ", "S1", ()),
    "fuel.furnace_oil": ("Furnace oil (residual fuel oil), combustion", "TJ", "S1", ()),
    "fuel.diesel_road": ("Diesel in road vehicles", "TJ", "S1", ()),
    "refrigerant.R-410A": ("Refrigerant R-410A released", "kg", "S1", ()),
    "refrigerant.R-32": ("Refrigerant R-32 released", "kg", "S1", ()),
    "refrigerant.R-134a": ("Refrigerant R-134a released", "kg", "S1", ()),
    "refrigerant.R-22": ("Refrigerant R-22 released", "kg", "S1", ()),
    "refrigerant.R-404A": ("Refrigerant R-404A released", "kg", "S1", ()),
}

UNITS = ("INR", "kg", "t", "tkm", "pkm", "kWh", "L", "kL", "night", "TJ")

# The published factor set's Scope 3 factors, as the last fallback: code -> (activity type, category)
SET_FACTORS: dict[str, tuple[str, int]] = {
    "S3_FABRIC_SPEND": ("spend.fabric", 1), "S3_YARN_SPEND": ("spend.yarn", 1), "S3_ELASTIC_SPEND": ("spend.elastic_trims", 1),
    "S3_PACKAGING_SPEND": ("spend.packaging", 1), "S3_WTT_DIESEL": ("wtt.diesel", 3), "S3_TD_LOSS": ("td_loss.grid_electricity", 3),
    "S3_ROAD_FREIGHT": ("freight.road", 4), "S3_DOWNSTREAM_FREIGHT": ("freight.road", 9),
    "S3_WASTE_LANDFILL": ("waste.landfill", 5), "S3_WASTE_RECYCLE": ("waste.recycling", 5),
    "S3_WASTE_COPROCESS": ("waste.coprocessing", 5), "S3_WASTE_INCINERATE": ("waste.incineration", 5),
    "S3_AIR_TRAVEL": ("travel.air", 6), "S3_RAIL_ROAD": ("travel.rail_road", 6), "S3_COMMUTE": ("commute.mixed", 7),
    "S3_EOL_TEXTILE": ("eol.textile", 12),
}

# Ledger metrics that are Scope 3 activity: metric -> (category, activity type, material group)
LEDGER_LINES: dict[str, tuple[int, str, str | None]] = {
    "S3_C1_FABRIC_INR": (1, "spend.fabric", "Fabric"),
    "S3_C1_YARN_INR": (1, "spend.yarn", "Yarn"),
    "S3_C1_ELASTIC_INR": (1, "spend.elastic_trims", "Elastic and trims"),
    "S3_C1_PACKAGING_INR": (1, "spend.packaging", "Packaging"),
    "DG_DIESEL_L": (3, "wtt.diesel", None),
    "ELEC_GRID_KWH": (3, "td_loss.grid_electricity", None),
    "S3_C4_TKM": (4, "freight.road", None),
    "WASTE_LANDFILL_T": (5, "waste.landfill", None),
    "WASTE_RECYCLED_T": (5, "waste.recycling", None),
    "WASTE_COPROCESSED_T": (5, "waste.coprocessing", None),
    "WASTE_INCINERATED_T": (5, "waste.incineration", None),
    "S3_C6_AIR_PKM": (6, "travel.air", None),
    "S3_C6_RAIL_PKM": (6, "travel.rail_road", None),
    "S3_C7_COMMUTE_PKM": (7, "commute.mixed", None),
    "S3_C9_TKM": (9, "freight.road", None),
    "S3_C12_PRODUCT_T": (12, "eol.textile", None),
}

# End-of-life routes for apparel (category 12) when the company sets its own split.
EOL_ROUTES = {"landfill": "waste.landfill", "incineration": "waste.incineration", "recycling": "waste.recycling"}

METHOD_LABEL = {"SUPPLIER_SPECIFIC": "Supplier-specific", "HYBRID": "Hybrid", "AVERAGE_DATA": "Average-data", "SPEND": "Spend-based"}
METHOD_KEYS = ("SUPPLIER_SPECIFIC", "HYBRID", "AVERAGE_DATA", "SPEND")
METHOD_SHORT = {"SUPPLIER_SPECIFIC": "SUPPLIER", "HYBRID": "HYBRID", "AVERAGE_DATA": "AVERAGE", "SPEND": "SPEND"}


def result_codes() -> dict[str, tuple[str, str, str]]:
    """Result codes engine 2 adds, with label, unit and group, for the results catalogue."""
    out: dict[str, tuple[str, str, str]] = {}
    for n, (name, _side) in CATEGORIES.items():
        out[f"GHG_S3_C{n}"] = (f"Scope 3 — Cat {n} {name}", "tCO2e", "SCOPE3")
        out[f"S3_DQI_C{n}"] = (f"Scope 3 — Cat {n} data quality score", "score", "SCOPE3")
        for m in METHOD_KEYS:
            out[f"S3_SHARE_{METHOD_SHORT[m]}_C{n}"] = (f"Scope 3 — Cat {n} share {METHOD_LABEL[m].lower()}", "%", "SCOPE3")
    out["S3_DQI_TOTAL"] = ("Scope 3 — data quality score", "score", "SCOPE3")
    for m in METHOD_KEYS:
        out[f"S3_SHARE_{METHOD_SHORT[m]}_TOTAL"] = (f"Scope 3 — share {METHOD_LABEL[m].lower()}", "%", "SCOPE3")
    return out
