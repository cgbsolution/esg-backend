"""Seed catalogues: metric definitions, the generic factor library and the
calculated result codes. Pure data — loaded by the demo generator and by
``scripts/create_esg_tables.py --catalogue``.

Factor values are a GENERIC DEMO SET in realistic ranges. Each row carries a
citation of the kind of source a real set would use (CEA grid baseline, IPCC
2006 default, DEFRA-style conversion), and every set is labelled "verify before
filing". They are not to be used for a statutory filing as-is.
"""

from __future__ import annotations

# (code, name, unit, dimension, category, frequency, siteScope, ownerFunction, evidenceRequired, sortOrder, hi, kn)
_M = [
    # energy & fuel — plant monthly
    ("ELEC_GRID_KWH", "Grid electricity", "kWh", "ENV", "ENERGY", "MONTHLY", "SITE", "PLANT", True, 10, "ग्रिड बिजली", "ಗ್ರಿಡ್ ವಿದ್ಯುತ್"),
    ("ELEC_SOLAR_KWH", "Rooftop solar generation", "kWh", "ENV", "ENERGY", "MONTHLY", "SITE", "PLANT", False, 11, "छत पर सौर उत्पादन", "ಮೇಲ್ಛಾವಣಿ ಸೌರ ಉತ್ಪಾದನೆ"),
    ("ELEC_PPA_KWH", "Green-power PPA electricity", "kWh", "ENV", "ENERGY", "MONTHLY", "SITE", "PLANT", True, 12, "हरित बिजली (PPA)", "ಹಸಿರು ವಿದ್ಯುತ್ (PPA)"),
    ("DG_DIESEL_L", "Diesel for DG sets", "L", "ENV", "FUEL", "MONTHLY", "SITE", "PLANT", True, 20, "डीजी सेट के लिए डीज़ल", "ಡಿಜಿ ಸೆಟ್‌ಗೆ ಡೀಸೆಲ್"),
    ("DG_RUN_HOURS", "DG set run-hours", "h", "ENV", "FUEL", "MONTHLY", "SITE", "PLANT", False, 21, "डीजी सेट चलने के घंटे", "ಡಿಜಿ ಸೆಟ್ ಚಾಲನೆಯ ಗಂಟೆಗಳು"),
    ("LPG_KG", "LPG (canteen / process)", "kg", "ENV", "FUEL", "MONTHLY", "SITE", "PLANT", True, 22, "एलपीजी", "ಎಲ್‌ಪಿಜಿ"),
    ("PNG_SCM", "Piped natural gas (boiler)", "scm", "ENV", "FUEL", "MONTHLY", "SITE", "PLANT", True, 23, "पाइप्ड प्राकृतिक गैस", "ಪೈಪ್ಡ್ ನೈಸರ್ಗಿಕ ಅನಿಲ"),
    ("FURNACE_OIL_L", "Furnace oil (thermic fluid heater)", "L", "ENV", "FUEL", "MONTHLY", "SITE", "PLANT", True, 24, "फर्नेस ऑयल", "ಫರ್ನೇಸ್ ಆಯಿಲ್"),
    ("REFRIGERANT_KG", "Refrigerant top-up (R-410A)", "kg", "ENV", "FUEL", "MONTHLY", "SITE", "PLANT", False, 25, "रेफ्रिजरेंट टॉप-अप", "ರೆಫ್ರಿಜರೆಂಟ್ ಟಾಪ್-ಅಪ್"),
    # water
    ("WATER_BOREWELL_KL", "Water withdrawal — borewell", "kL", "ENV", "WATER", "MONTHLY", "SITE", "PLANT", False, 30, "जल निकासी — बोरवेल", "ನೀರು — ಬೋರ್‌ವೆಲ್"),
    ("WATER_MUNICIPAL_KL", "Water withdrawal — municipal", "kL", "ENV", "WATER", "MONTHLY", "SITE", "PLANT", True, 31, "जल निकासी — नगरपालिका", "ನೀರು — ಪುರಸಭೆ"),
    ("WATER_TANKER_KL", "Water withdrawal — tanker", "kL", "ENV", "WATER", "MONTHLY", "SITE", "PLANT", True, 32, "जल निकासी — टैंकर", "ನೀರು — ಟ್ಯಾಂಕರ್"),
    ("WATER_RAINWATER_KL", "Rainwater harvested and used", "kL", "ENV", "WATER", "MONTHLY", "SITE", "PLANT", False, 33, "वर्षा जल उपयोग", "ಮಳೆ ನೀರಿನ ಬಳಕೆ"),
    ("WATER_DISCHARGE_KL", "Water discharged (treated)", "kL", "ENV", "WATER", "MONTHLY", "SITE", "PLANT", False, 34, "छोड़ा गया पानी", "ಹೊರಬಿಟ್ಟ ನೀರು"),
    ("WATER_ZLD_RECOVERED_KL", "ZLD water recovered and reused", "kL", "ENV", "WATER", "MONTHLY", "SITE", "PLANT", False, 35, "ZLD पुनः प्राप्त पानी", "ZLD ಮರುಬಳಕೆ ನೀರು"),
    # waste (tonnes)
    ("WASTE_FABRIC_T", "Fabric cuttings", "t", "ENV", "WASTE", "MONTHLY", "SITE", "PLANT", False, 40, "कपड़े की कतरन", "ಬಟ್ಟೆ ತುಂಡುಗಳು"),
    ("WASTE_PACKAGING_T", "Packaging waste", "t", "ENV", "WASTE", "MONTHLY", "SITE", "PLANT", False, 41, "पैकेजिंग अपशिष्ट", "ಪ್ಯಾಕೇಜಿಂಗ್ ತ್ಯಾಜ್ಯ"),
    ("WASTE_ETP_SLUDGE_T", "ETP sludge", "t", "ENV", "WASTE", "MONTHLY", "SITE", "PLANT", False, 42, "ईटीपी कीचड़", "ಇಟಿಪಿ ಕೆಸರು"),
    ("WASTE_EWASTE_T", "E-waste", "t", "ENV", "WASTE", "MONTHLY", "SITE", "PLANT", False, 43, "ई-कचरा", "ಇ-ತ್ಯಾಜ್ಯ"),
    ("WASTE_HAZARDOUS_T", "Other hazardous waste", "t", "ENV", "WASTE", "MONTHLY", "SITE", "PLANT", False, 44, "अन्य खतरनाक अपशिष्ट", "ಇತರ ಅಪಾಯಕಾರಿ ತ್ಯಾಜ್ಯ"),
    ("WASTE_RECYCLED_T", "Waste sent for recycling", "t", "ENV", "WASTE", "MONTHLY", "SITE", "PLANT", False, 45, "पुनर्चक्रण हेतु अपशिष्ट", "ಮರುಬಳಕೆಗೆ ತ್ಯಾಜ್ಯ"),
    ("WASTE_COPROCESSED_T", "Waste co-processed", "t", "ENV", "WASTE", "MONTHLY", "SITE", "PLANT", False, 46, "सह-प्रसंस्कृत अपशिष्ट", "ಸಹ-ಸಂಸ್ಕರಿಸಿದ ತ್ಯಾಜ್ಯ"),
    ("WASTE_LANDFILL_T", "Waste to landfill", "t", "ENV", "WASTE", "MONTHLY", "SITE", "PLANT", False, 47, "लैंडफिल अपशिष्ट", "ಭೂಭರ್ತಿ ತ್ಯಾಜ್ಯ"),
    ("WASTE_INCINERATED_T", "Waste incinerated", "t", "ENV", "WASTE", "MONTHLY", "SITE", "PLANT", False, 48, "भस्मीकृत अपशिष्ट", "ದಹಿಸಿದ ತ್ಯಾಜ್ಯ"),
    ("EPR_PLASTIC_T", "EPR plastic packaging placed on market", "t", "ENV", "WASTE", "MONTHLY", "SITE", "PLANT", False, 49, "ईपीआर प्लास्टिक", "ಇಪಿಆರ್ ಪ್ಲಾಸ್ಟಿಕ್"),
    # production
    ("PRODUCTION_PIECES", "Production (pieces)", "pcs", "ECON", "PRODUCTION", "MONTHLY", "SITE", "PLANT", False, 60, "उत्पादन (पीस)", "ಉತ್ಪಾದನೆ (ತುಂಡುಗಳು)"),
    # safety — from the monthly safety return
    ("MANHOURS_H", "Exposure hours (manhours)", "h", "SOCIAL", "SAFETY", "MONTHLY", "SITE", "SAFETY", False, 70, "मानव-घंटे", "ಮಾನವ-ಗಂಟೆಗಳು"),
    ("LTI_COUNT", "Lost-time injuries", "count", "SOCIAL", "SAFETY", "MONTHLY", "SITE", "SAFETY", False, 71, "लॉस्ट-टाइम चोटें", "ಕೆಲಸ ನಷ್ಟದ ಗಾಯಗಳು"),
    ("RECORDABLE_COUNT", "Recordable injuries", "count", "SOCIAL", "SAFETY", "MONTHLY", "SITE", "SAFETY", False, 72, "रिकॉर्ड योग्य चोटें", "ದಾಖಲಿಸಬಹುದಾದ ಗಾಯಗಳು"),
    ("FATALITY_COUNT", "Fatalities", "count", "SOCIAL", "SAFETY", "MONTHLY", "SITE", "SAFETY", False, 73, "मृत्यु", "ಸಾವು"),
    ("PERM_DISABILITY_COUNT", "Permanent disabilities", "count", "SOCIAL", "SAFETY", "MONTHLY", "SITE", "SAFETY", False, 74, "स्थायी विकलांगता", "ಶಾಶ್ವತ ಅಂಗವೈಕಲ್ಯ"),
    ("NEAR_MISS_COUNT", "Near misses reported", "count", "SOCIAL", "SAFETY", "MONTHLY", "SITE", "SAFETY", False, 75, "निकट चूक", "ಸಮೀಪ ತಪ್ಪುಗಳು"),
    ("TRAINING_HOURS_H", "Training hours delivered", "h", "SOCIAL", "HR", "MONTHLY", "SITE", "HR", False, 76, "प्रशिक्षण घंटे", "ತರಬೇತಿ ಗಂಟೆಗಳು"),
    # HR — corporate, annual (recorded in March of each FY)
    ("HC_EMP_PERM_M", "Permanent employees — male", "count", "SOCIAL", "HR", "ANNUAL", "CORPORATE", "HR", False, 100, None, None),
    ("HC_EMP_PERM_F", "Permanent employees — female", "count", "SOCIAL", "HR", "ANNUAL", "CORPORATE", "HR", False, 101, None, None),
    ("HC_WRK_PERM_M", "Permanent workers — male", "count", "SOCIAL", "HR", "ANNUAL", "CORPORATE", "HR", False, 102, None, None),
    ("HC_WRK_PERM_F", "Permanent workers — female", "count", "SOCIAL", "HR", "ANNUAL", "CORPORATE", "HR", False, 103, None, None),
    ("HC_WRK_CONTRACT_M", "Contract workers — male", "count", "SOCIAL", "HR", "ANNUAL", "CORPORATE", "HR", False, 104, None, None),
    ("HC_WRK_CONTRACT_F", "Contract workers — female", "count", "SOCIAL", "HR", "ANNUAL", "CORPORATE", "HR", False, 105, None, None),
    ("HC_AGE_U30", "Headcount under 30", "count", "SOCIAL", "HR", "ANNUAL", "CORPORATE", "HR", False, 106, None, None),
    ("HC_AGE_30_50", "Headcount 30–50", "count", "SOCIAL", "HR", "ANNUAL", "CORPORATE", "HR", False, 107, None, None),
    ("HC_AGE_O50", "Headcount over 50", "count", "SOCIAL", "HR", "ANNUAL", "CORPORATE", "HR", False, 108, None, None),
    ("WAGES_TOTAL_INR", "Gross wages paid — total", "INR", "SOCIAL", "HR", "ANNUAL", "CORPORATE", "HR", False, 110, None, None),
    ("WAGES_FEMALE_INR", "Gross wages paid — females", "INR", "SOCIAL", "HR", "ANNUAL", "CORPORATE", "HR", False, 111, None, None),
    ("WAGES_SMALL_TOWN_INR", "Wages paid in rural & semi-urban locations", "INR", "SOCIAL", "HR", "ANNUAL", "CORPORATE", "HR", False, 112, None, None),
    ("WELLBEING_SPEND_INR", "Spend on employee well-being measures", "INR", "SOCIAL", "HR", "ANNUAL", "CORPORATE", "HR", False, 113, None, None),
    ("LEAVERS_PERM", "Permanent employees who left", "count", "SOCIAL", "HR", "ANNUAL", "CORPORATE", "HR", False, 114, None, None),
    ("POSH_COMPLAINTS", "POSH complaints filed", "count", "SOCIAL", "HR", "ANNUAL", "CORPORATE", "HR", False, 115, None, None),
    ("POSH_UPHELD", "POSH complaints upheld", "count", "SOCIAL", "HR", "ANNUAL", "CORPORATE", "HR", False, 116, None, None),
    ("GRIEVANCES_FILED", "Worker grievances filed", "count", "SOCIAL", "HR", "ANNUAL", "CORPORATE", "HR", False, 117, None, None),
    ("GRIEVANCES_RESOLVED", "Worker grievances resolved", "count", "SOCIAL", "HR", "ANNUAL", "CORPORATE", "HR", False, 118, None, None),
    # finance / ERP — corporate
    ("REVENUE_INR", "Revenue from operations", "INR", "ECON", "FINANCE", "QUARTERLY", "CORPORATE", "FINANCE", False, 130, None, None),
    ("PURCHASES_TOTAL_INR", "Total purchases", "INR", "GOV", "FINANCE", "ANNUAL", "CORPORATE", "FINANCE", False, 131, None, None),
    ("PURCHASES_MSME_INR", "Purchases from MSMEs / small producers", "INR", "GOV", "FINANCE", "ANNUAL", "CORPORATE", "PROCUREMENT", False, 132, None, None),
    ("PURCHASES_INDIA_INR", "Purchases sourced within India", "INR", "GOV", "FINANCE", "ANNUAL", "CORPORATE", "PROCUREMENT", False, 133, None, None),
    ("PURCHASES_TRADING_INR", "Purchases from trading houses", "INR", "GOV", "FINANCE", "ANNUAL", "CORPORATE", "PROCUREMENT", False, 134, None, None),
    ("PURCHASES_TOP10_TRADING_INR", "Purchases from top-10 trading houses", "INR", "GOV", "FINANCE", "ANNUAL", "CORPORATE", "PROCUREMENT", False, 135, None, None),
    ("TRADING_HOUSES_COUNT", "Trading houses purchased from", "count", "GOV", "FINANCE", "ANNUAL", "CORPORATE", "PROCUREMENT", False, 136, None, None),
    ("SALES_DEALERS_INR", "Sales to dealers / distributors", "INR", "GOV", "FINANCE", "ANNUAL", "CORPORATE", "FINANCE", False, 137, None, None),
    ("SALES_TOP10_DEALERS_INR", "Sales to top-10 dealers / distributors", "INR", "GOV", "FINANCE", "ANNUAL", "CORPORATE", "FINANCE", False, 138, None, None),
    ("DEALERS_COUNT", "Dealers / distributors sold to", "count", "GOV", "FINANCE", "ANNUAL", "CORPORATE", "FINANCE", False, 139, None, None),
    ("RPT_PURCHASES_INR", "Related-party purchases", "INR", "GOV", "FINANCE", "ANNUAL", "CORPORATE", "FINANCE", False, 140, None, None),
    ("RPT_SALES_INR", "Related-party sales", "INR", "GOV", "FINANCE", "ANNUAL", "CORPORATE", "FINANCE", False, 141, None, None),
    ("ACCOUNTS_PAYABLE_INR", "Accounts payable (year end)", "INR", "GOV", "FINANCE", "ANNUAL", "CORPORATE", "FINANCE", False, 142, None, None),
    ("COGS_PROCURED_INR", "Cost of goods / services procured", "INR", "GOV", "FINANCE", "ANNUAL", "CORPORATE", "FINANCE", False, 143, None, None),
    ("DATA_BREACHES_COUNT", "Customer data breaches", "count", "GOV", "FINANCE", "ANNUAL", "CORPORATE", "FINANCE", False, 144, None, None),
    # scope 3 activity — corporate, annual
    ("S3_C1_FABRIC_INR", "Spend — fabric", "INR", "ENV", "SCOPE3", "ANNUAL", "CORPORATE", "PROCUREMENT", False, 160, None, None),
    ("S3_C1_YARN_INR", "Spend — yarn", "INR", "ENV", "SCOPE3", "ANNUAL", "CORPORATE", "PROCUREMENT", False, 161, None, None),
    ("S3_C1_ELASTIC_INR", "Spend — elastic & trims", "INR", "ENV", "SCOPE3", "ANNUAL", "CORPORATE", "PROCUREMENT", False, 162, None, None),
    ("S3_C1_PACKAGING_INR", "Spend — packaging", "INR", "ENV", "SCOPE3", "ANNUAL", "CORPORATE", "PROCUREMENT", False, 163, None, None),
    ("S3_C4_TKM", "Upstream transport", "tkm", "ENV", "SCOPE3", "ANNUAL", "CORPORATE", "PROCUREMENT", False, 164, None, None),
    ("S3_C6_AIR_PKM", "Business travel — air", "pkm", "ENV", "SCOPE3", "ANNUAL", "CORPORATE", "FINANCE", False, 165, None, None),
    ("S3_C6_RAIL_PKM", "Business travel — rail / road", "pkm", "ENV", "SCOPE3", "ANNUAL", "CORPORATE", "FINANCE", False, 166, None, None),
    ("S3_C7_COMMUTE_PKM", "Employee commuting", "pkm", "ENV", "SCOPE3", "ANNUAL", "CORPORATE", "HR", False, 167, None, None),
    ("S3_C9_TKM", "Downstream transport", "tkm", "ENV", "SCOPE3", "ANNUAL", "CORPORATE", "FINANCE", False, 168, None, None),
    ("S3_C12_PRODUCT_T", "Product sold (end-of-life mass)", "t", "ENV", "SCOPE3", "ANNUAL", "CORPORATE", "FINANCE", False, 169, None, None),
]

# Tamil names for the metrics plant contributors enter. Machine-drafted, like the
# Hindi and Kannada names above, and flagged for native-speaker review before go-live.
NAME_TA = {
    "ELEC_GRID_KWH": "கிரிட் மின்சாரம்",
    "ELEC_SOLAR_KWH": "கூரை சூரிய மின் உற்பத்தி",
    "ELEC_PPA_KWH": "பசுமை மின்சாரம் (PPA)",
    "DG_DIESEL_L": "டிஜி செட்டுக்கான டீசல்",
    "DG_RUN_HOURS": "டிஜி செட் இயங்கிய மணிநேரம்",
    "LPG_KG": "எல்பிஜி",
    "PNG_SCM": "குழாய் இயற்கை எரிவாயு",
    "FURNACE_OIL_L": "ஃபர்னஸ் ஆயில்",
    "REFRIGERANT_KG": "குளிர்பதன வாயு நிரப்புதல்",
    "WATER_BOREWELL_KL": "நீர் எடுப்பு — ஆழ்துளைக் கிணறு",
    "WATER_MUNICIPAL_KL": "நீர் எடுப்பு — நகராட்சி",
    "WATER_TANKER_KL": "நீர் எடுப்பு — டேங்கர்",
    "WATER_RAINWATER_KL": "சேகரித்துப் பயன்படுத்திய மழைநீர்",
    "WATER_DISCHARGE_KL": "வெளியேற்றிய நீர் (சுத்திகரிக்கப்பட்டது)",
    "WATER_ZLD_RECOVERED_KL": "ZLD மூலம் மீட்டு மறுபயன்படுத்திய நீர்",
    "WASTE_FABRIC_T": "துணி வெட்டுக் கழிவு",
    "WASTE_PACKAGING_T": "பேக்கேஜிங் கழிவு",
    "WASTE_ETP_SLUDGE_T": "ETP கசடு",
    "WASTE_EWASTE_T": "மின்னணுக் கழிவு",
    "WASTE_HAZARDOUS_T": "பிற அபாயகரமான கழிவு",
    "WASTE_RECYCLED_T": "மறுசுழற்சிக்கு அனுப்பிய கழிவு",
    "WASTE_COPROCESSED_T": "இணைச் செயலாக்கத்துக்கு அனுப்பிய கழிவு",
    "WASTE_LANDFILL_T": "நிலநிரப்புக்குச் சென்ற கழிவு",
    "WASTE_INCINERATED_T": "எரிக்கப்பட்ட கழிவு",
    "EPR_PLASTIC_T": "சந்தையில் விடப்பட்ட EPR பிளாஸ்டிக் பேக்கேஜிங்",
    "PRODUCTION_PIECES": "உற்பத்தி (துண்டுகள்)",
    "MANHOURS_H": "வேலை நேரம் (மனித மணிநேரம்)",
    "LTI_COUNT": "வேலை நேர இழப்புக் காயங்கள்",
    "RECORDABLE_COUNT": "பதிவு செய்ய வேண்டிய காயங்கள்",
    "FATALITY_COUNT": "உயிரிழப்புகள்",
    "PERM_DISABILITY_COUNT": "நிரந்தர இயலாமைகள்",
    "NEAR_MISS_COUNT": "பதிவான நூலிழை விபத்துகள் (நியர் மிஸ்)",
    "TRAINING_HOURS_H": "வழங்கிய பயிற்சி மணிநேரம்",
}

METRICS = [
    {
        "code": c, "name": n, "unit": u, "dimension": d, "category": cat, "frequency": f,
        "siteScope": ss, "ownerFunction": of, "evidenceRequired": ev, "sortOrder": so,
        "nameHi": hi, "nameKn": kn, "nameTa": NAME_TA.get(c),
        "aggregation": "SUM",
    }
    for (c, n, u, d, cat, f, ss, of, ev, so, hi, kn) in _M
]
METRIC_BY_CODE = {m["code"]: m for m in METRICS}

# Monthly plant metrics in the contributor's task list (F1). Site-type
# availability is decided by the generator (no solar task at a site with no solar).
PLANT_TASK_METRICS = [
    "ELEC_GRID_KWH", "ELEC_SOLAR_KWH", "ELEC_PPA_KWH", "DG_DIESEL_L", "DG_RUN_HOURS", "LPG_KG",
    "PNG_SCM", "FURNACE_OIL_L", "WATER_BOREWELL_KL", "WATER_MUNICIPAL_KL", "WATER_TANKER_KL",
    "WATER_DISCHARGE_KL", "WATER_ZLD_RECOVERED_KL", "WASTE_FABRIC_T", "WASTE_PACKAGING_T",
    "WASTE_ETP_SLUDGE_T", "PRODUCTION_PIECES",
]

# ── factor library ──────────────────────────────────────────────────────────
_VERIFY = "Generic demo value — verify against the current published source before filing."

# factorCode, activityMetricCode, scope, value, unit, citation, scope3Category
_FACTORS_V1 = [
    ("GRID_ELEC_IN", "ELEC_GRID_KWH", "S2", 0.716, "kgCO2e/kWh", "CEA CO2 Baseline Database — weighted average grid EF (v19 style)", None),
    ("PPA_RENEWABLE", "ELEC_PPA_KWH", "S2", 0.0, "kgCO2e/kWh", "Contractual instrument — renewable PPA with certificates retired", None),
    ("SOLAR_ONSITE", "ELEC_SOLAR_KWH", "S2", 0.0, "kgCO2e/kWh", "On-site renewable generation", None),
    ("DIESEL", "DG_DIESEL_L", "S1", 2.68, "kgCO2e/L", "IPCC 2006 default (stationary combustion), DEFRA-style per-litre conversion", None),
    ("LPG", "LPG_KG", "S1", 2.94, "kgCO2e/kg", "IPCC 2006 default for LPG", None),
    ("PNG", "PNG_SCM", "S1", 2.02, "kgCO2e/scm", "IPCC 2006 default for natural gas", None),
    ("FURNACE_OIL", "FURNACE_OIL_L", "S1", 3.0, "kgCO2e/L", "IPCC 2006 default for residual fuel oil", None),
    ("R410A", "REFRIGERANT_KG", "S1", 2088.0, "kgCO2e/kg", "IPCC AR5 GWP100 for R-410A blend", None),
    ("NCV_ELEC", "ELEC_GRID_KWH", "ENERGY", 0.0036, "GJ/kWh", "Definition: 1 kWh = 3.6 MJ", None),
    ("NCV_DIESEL", "DG_DIESEL_L", "ENERGY", 0.0359, "GJ/L", "IPCC 2006 NCV × typical density", None),
    ("NCV_LPG", "LPG_KG", "ENERGY", 0.0473, "GJ/kg", "IPCC 2006 NCV", None),
    ("NCV_PNG", "PNG_SCM", "ENERGY", 0.0360, "GJ/scm", "Typical NCV for Indian PNG", None),
    ("NCV_FURNACE_OIL", "FURNACE_OIL_L", "ENERGY", 0.0384, "GJ/L", "IPCC 2006 NCV × typical density", None),
    ("S3_FABRIC_SPEND", "S3_C1_FABRIC_INR", "S3", 0.0095, "kgCO2e/INR", "Generic EEIO spend factor — textiles", 1),
    ("S3_YARN_SPEND", "S3_C1_YARN_INR", "S3", 0.0085, "kgCO2e/INR", "Generic EEIO spend factor — yarn", 1),
    ("S3_ELASTIC_SPEND", "S3_C1_ELASTIC_INR", "S3", 0.0070, "kgCO2e/INR", "Generic EEIO spend factor — synthetic trims", 1),
    ("S3_PACKAGING_SPEND", "S3_C1_PACKAGING_INR", "S3", 0.0060, "kgCO2e/INR", "Generic EEIO spend factor — paper & plastic packaging", 1),
    ("S3_WTT_DIESEL", "DG_DIESEL_L", "S3", 0.61, "kgCO2e/L", "Well-to-tank, DEFRA-style", 3),
    ("S3_TD_LOSS", "ELEC_GRID_KWH", "S3", 0.12, "kgCO2e/kWh", "Grid T&D losses share × grid EF", 3),
    ("S3_ROAD_FREIGHT", "S3_C4_TKM", "S3", 0.105, "kgCO2e/tkm", "Road freight, average HGV", 4),
    ("S3_WASTE_LANDFILL", "WASTE_LANDFILL_T", "S3", 450.0, "kgCO2e/t", "Mixed waste to landfill", 5),
    ("S3_WASTE_RECYCLE", "WASTE_RECYCLED_T", "S3", 21.0, "kgCO2e/t", "Closed-loop recycling processing", 5),
    ("S3_WASTE_COPROCESS", "WASTE_COPROCESSED_T", "S3", 30.0, "kgCO2e/t", "Cement kiln co-processing", 5),
    ("S3_WASTE_INCINERATE", "WASTE_INCINERATED_T", "S3", 900.0, "kgCO2e/t", "Incineration without energy recovery", 5),
    ("S3_AIR_TRAVEL", "S3_C6_AIR_PKM", "S3", 0.15, "kgCO2e/pkm", "Domestic flight, average", 6),
    ("S3_RAIL_ROAD", "S3_C6_RAIL_PKM", "S3", 0.035, "kgCO2e/pkm", "Rail / road mix", 6),
    ("S3_COMMUTE", "S3_C7_COMMUTE_PKM", "S3", 0.08, "kgCO2e/pkm", "Bus / two-wheeler mix", 7),
    ("S3_DOWNSTREAM_FREIGHT", "S3_C9_TKM", "S3", 0.105, "kgCO2e/tkm", "Road freight, average HGV", 9),
    ("S3_EOL_TEXTILE", "S3_C12_PRODUCT_T", "S3", 1200.0, "kgCO2e/t", "End-of-life textiles, landfill / incineration mix", 12),
    ("PPP_INR_PER_USD", None, "ECON", 22.4, "INR/intl$", "IMF PPP conversion rate (for BRSR Core PPP-adjusted intensity)", None),
]

FACTOR_SET_CODE = "IN-GENERIC"


def factor_rows(version: int) -> list[dict]:
    """Version 2 (effective 1 Oct) updates the grid factor and diesel factor —
    the mid-year change injected as defect #6."""
    rows = []
    for code, metric, scope, value, unit, cite, s3 in _FACTORS_V1:
        if version >= 2 and code == "GRID_ELEC_IN":
            value, cite = 0.727, "CEA CO2 Baseline Database — weighted average grid EF (v20 style)"
        if version >= 2 and code == "DIESEL":
            value = 2.70
        rows.append({
            "factorCode": code, "activityMetricCode": metric, "scope": scope, "value": value,
            "unit": unit, "citation": f"{cite}. {_VERIFY}", "scope3Category": s3,
        })
    return rows


# ── calculated results ──────────────────────────────────────────────────────
# code -> (label, unit, group)
RESULTS = {
    "GHG_S1_TCO2E": ("Scope 1 emissions", "tCO2e", "GHG"),
    "GHG_S2_LB_TCO2E": ("Scope 2 emissions — location-based", "tCO2e", "GHG"),
    "GHG_S2_MB_TCO2E": ("Scope 2 emissions — market-based", "tCO2e", "GHG"),
    "GHG_S12_LB_TCO2E": ("Scope 1 + 2 (location-based)", "tCO2e", "GHG"),
    "GHG_INTENSITY_REV": ("Scope 1+2 intensity per ₹ crore revenue", "tCO2e/₹ crore", "GHG"),
    "GHG_INTENSITY_PPP": ("Scope 1+2 intensity per USD million revenue (PPP)", "tCO2e/USD mn PPP", "GHG"),
    "GHG_PER_PIECE": ("Scope 1+2 per piece produced", "kgCO2e/piece", "GHG"),
    "ENERGY_TOTAL_GJ": ("Total energy consumed", "GJ", "ENERGY"),
    "ENERGY_RENEWABLE_GJ": ("Energy from renewable sources", "GJ", "ENERGY"),
    "ENERGY_NONRENEWABLE_GJ": ("Energy from non-renewable sources", "GJ", "ENERGY"),
    "ENERGY_RENEWABLE_PCT": ("Renewable share of energy", "%", "ENERGY"),
    "ENERGY_INTENSITY_REV": ("Energy intensity per ₹ crore revenue", "GJ/₹ crore", "ENERGY"),
    "ENERGY_INTENSITY_PPP": ("Energy intensity per USD million revenue (PPP)", "GJ/USD mn PPP", "ENERGY"),
    "WATER_WITHDRAWAL_KL": ("Total water withdrawal", "kL", "WATER"),
    "WATER_DISCHARGE_KL": ("Total water discharged", "kL", "WATER"),
    "WATER_CONSUMPTION_KL": ("Total water consumption", "kL", "WATER"),
    "WATER_INTENSITY_REV": ("Water intensity per ₹ crore revenue", "kL/₹ crore", "WATER"),
    "WATER_INTENSITY_PPP": ("Water intensity per USD million revenue (PPP)", "kL/USD mn PPP", "WATER"),
    "WATER_PER_PIECE": ("Water per piece produced", "L/piece", "WATER"),
    "WASTE_TOTAL_T": ("Total waste generated", "t", "WASTE"),
    "WASTE_RECOVERED_T": ("Waste recovered (recycled + co-processed)", "t", "WASTE"),
    "WASTE_DISPOSED_T": ("Waste disposed (landfill + incineration)", "t", "WASTE"),
    "WASTE_INTENSITY_REV": ("Waste intensity per ₹ crore revenue", "t/₹ crore", "WASTE"),
    "WASTE_INTENSITY_PPP": ("Waste intensity per USD million revenue (PPP)", "t/USD mn PPP", "WASTE"),
    "LTIFR": ("LTIFR (per million hours)", "per mn h", "SAFETY"),
    "FATALITIES": ("Fatalities", "count", "SAFETY"),
    "PERM_DISABILITIES": ("Permanent disabilities", "count", "SAFETY"),
    "MANHOURS": ("Exposure hours", "h", "SAFETY"),
    "WELLBEING_SPEND_PCT_REV": ("Well-being spend as % of revenue", "%", "SOCIAL"),
    "WAGES_FEMALE_PCT": ("Gross wages paid to females (% of total)", "%", "SOCIAL"),
    "POSH_COMPLAINTS": ("POSH complaints filed", "count", "SOCIAL"),
    "POSH_PCT_FEMALE": ("POSH complaints as % of female employees & workers", "%", "SOCIAL"),
    "POSH_UPHELD": ("POSH complaints upheld", "count", "SOCIAL"),
    "WOMEN_PCT": ("Women in workforce", "%", "SOCIAL"),
    "HEADCOUNT_TOTAL": ("Total workforce", "count", "SOCIAL"),
    "TURNOVER_RATE_PCT": ("Permanent employee turnover", "%", "SOCIAL"),
    "MSME_SOURCING_PCT": ("Input material sourced from MSMEs / small producers", "%", "GOV"),
    "INDIA_SOURCING_PCT": ("Input material sourced within India", "%", "GOV"),
    "WAGES_SMALL_TOWN_PCT": ("Wages paid in smaller towns (% of total)", "%", "SOCIAL"),
    "DAYS_PAYABLE": ("Days of accounts payable", "days", "GOV"),
    "DATA_BREACHES": ("Customer data breaches", "count", "GOV"),
    "PURCHASE_TRADING_PCT": ("Purchases from trading houses (% of total)", "%", "GOV"),
    "PURCHASE_TOP10_TRADING_PCT": ("Purchases from top-10 trading houses (% of trading)", "%", "GOV"),
    "TRADING_HOUSES": ("Number of trading houses", "count", "GOV"),
    "SALES_DEALERS_PCT": ("Sales to dealers / distributors (% of total)", "%", "GOV"),
    "SALES_TOP10_DEALERS_PCT": ("Sales to top-10 dealers (% of dealer sales)", "%", "GOV"),
    "DEALERS": ("Number of dealers / distributors", "count", "GOV"),
    "RPT_PURCHASES_PCT": ("Related-party purchases (% of total purchases)", "%", "GOV"),
    "RPT_SALES_PCT": ("Related-party sales (% of total sales)", "%", "GOV"),
    "REVENUE_INR": ("Revenue from operations", "INR", "ECON"),
    "PRODUCTION_PIECES": ("Production", "pcs", "ECON"),
    "GHG_S3_C1": ("Scope 3 — Cat 1 Purchased goods & services", "tCO2e", "SCOPE3"),
    "GHG_S3_C3": ("Scope 3 — Cat 3 Fuel- & energy-related", "tCO2e", "SCOPE3"),
    "GHG_S3_C4": ("Scope 3 — Cat 4 Upstream transport", "tCO2e", "SCOPE3"),
    "GHG_S3_C5": ("Scope 3 — Cat 5 Waste in operations", "tCO2e", "SCOPE3"),
    "GHG_S3_C6": ("Scope 3 — Cat 6 Business travel", "tCO2e", "SCOPE3"),
    "GHG_S3_C7": ("Scope 3 — Cat 7 Employee commuting", "tCO2e", "SCOPE3"),
    "GHG_S3_C9": ("Scope 3 — Cat 9 Downstream transport", "tCO2e", "SCOPE3"),
    "GHG_S3_C12": ("Scope 3 — Cat 12 End-of-life of sold products", "tCO2e", "SCOPE3"),
    "GHG_S3_TOTAL": ("Scope 3 — total of categories covered", "tCO2e", "SCOPE3"),
}

# BRSR Core attributes (SEBI BRSR Core, Annexure I) -> result codes
CORE_ATTRIBUTES = {
    1: ("Green-house gas (GHG) footprint", ["GHG_S1_TCO2E", "GHG_S2_LB_TCO2E", "GHG_INTENSITY_REV", "GHG_INTENSITY_PPP"]),
    2: ("Water footprint", ["WATER_WITHDRAWAL_KL", "WATER_CONSUMPTION_KL", "WATER_INTENSITY_REV", "WATER_INTENSITY_PPP", "WATER_DISCHARGE_KL"]),
    3: ("Energy footprint", ["ENERGY_TOTAL_GJ", "ENERGY_RENEWABLE_PCT", "ENERGY_INTENSITY_REV", "ENERGY_INTENSITY_PPP"]),
    4: ("Embracing circularity — waste management", ["WASTE_TOTAL_T", "WASTE_INTENSITY_REV", "WASTE_INTENSITY_PPP", "WASTE_RECOVERED_T", "WASTE_DISPOSED_T"]),
    5: ("Enhancing employee well-being and safety", ["WELLBEING_SPEND_PCT_REV", "LTIFR", "FATALITIES", "PERM_DISABILITIES"]),
    6: ("Enabling gender diversity in business", ["WAGES_FEMALE_PCT", "POSH_COMPLAINTS", "POSH_PCT_FEMALE", "POSH_UPHELD"]),
    7: ("Enabling inclusive development", ["MSME_SOURCING_PCT", "INDIA_SOURCING_PCT", "WAGES_SMALL_TOWN_PCT"]),
    8: ("Fairness in engaging with customers and suppliers", ["DATA_BREACHES", "DAYS_PAYABLE"]),
    9: ("Open-ness of business", ["PURCHASE_TRADING_PCT", "TRADING_HOUSES", "PURCHASE_TOP10_TRADING_PCT", "SALES_DEALERS_PCT", "DEALERS", "SALES_TOP10_DEALERS_PCT", "RPT_PURCHASES_PCT", "RPT_SALES_PCT"]),
}


def _scope3_codes() -> None:
    """Results added by Scope 3 by line item (engine 2). Existing labels stay as they are."""
    from .scope3.catalog import result_codes

    for k, v in result_codes().items():
        RESULTS.setdefault(k, v)


_scope3_codes()


def _social_codes() -> None:
    """The BRSR social and governance forms (WS6): their new metrics and every figure they show."""
    from .social.catalog import metric_rows, result_codes

    for m in metric_rows():
        if m["code"] not in METRIC_BY_CODE:
            METRICS.append(m)
            METRIC_BY_CODE[m["code"]] = m
    for k, v in result_codes().items():
        RESULTS.setdefault(k, v)


_social_codes()
