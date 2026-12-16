"""Pre-built mapping templates. They are starting points, not tied to any vendor's
system: a company copies one, then fits the column names, codes and units to
its own export in a new version.

Site maps are left empty here. ERP plant codes and HR location names differ by
company, so they are filled in per company (the demo seed fills placeholders).
"""

from __future__ import annotations

import csv
import io
from datetime import date

LIBRARY: dict[str, dict] = {
    "erp_fuel_grn": {
        "name": "ERP – fuel goods receipts (GRN)",
        "family": "ERP",
        "kind": "sftp_csv",
        "description": "Goods receipts or the purchase register for diesel, furnace oil and LPG: quantity, unit, plant and posting date. "
                       "Receipts stand in for consumption, as most plants do not meter fuel issued to DG sets.",
        "spec": {
            "columns": {"site": "Plant", "date": "Posting Date", "value": "Quantity", "unit": "UoM", "metric": ["Material"]},
            "metric": {"by": "map", "map": {"HSD": "DG_DIESEL_L", "High Speed Diesel": "DG_DIESEL_L", "Diesel": "DG_DIESEL_L",
                                            "Furnace Oil": "FURNACE_OIL_L", "FO": "FURNACE_OIL_L", "LPG": "LPG_KG", "Petrol": None}},
            "site": {"by": "code", "map": {}},
            "date": {"format": "DD.MM.YYYY"},
            "unit": {"map": {"LTR": "L", "L": "L", "KL": "kL", "KG": "kg"}},
            "sign": "as_is", "scale": 1, "aggregate": "sum",
            "filters": [],
        },
        "columns": ["GRN No", "Plant", "Posting Date", "Material", "Quantity", "UoM", "Vendor"],
    },
    "erp_spend": {
        "name": "ERP – purchase spend by vendor and material group",
        "family": "ERP",
        "kind": "sftp_csv",
        "description": "Invoice value by vendor and material group, for Scope 3 category 1 (purchased goods). Company-wide: filed for the "
                       "financial year against the corporate office.",
        "spec": {
            "columns": {"site": None, "date": "Posting Date", "value": "Amount", "unit": "Currency", "metric": ["Material Group"]},
            "metric": {"by": "map", "map": {"Fabric": "S3_C1_FABRIC_INR", "Yarn": "S3_C1_YARN_INR", "Elastic": "S3_C1_ELASTIC_INR",
                                            "Trims": "S3_C1_ELASTIC_INR", "Packaging": "S3_C1_PACKAGING_INR", "Capital goods": None,
                                            "Services": None}},
            "site": {"by": "code", "map": {}},
            "date": {"format": "DD.MM.YYYY"},
            "unit": {"map": {"INR": "INR", "Rs": "INR"}},
            "sign": "as_is", "scale": 1, "aggregate": "sum",
            "filters": [],
        },
        "columns": ["Invoice No", "Vendor", "Vendor Name", "Material Group", "Posting Date", "Amount", "Currency"],
    },
    "erp_sales": {
        "name": "ERP – sales by customer",
        "family": "ERP",
        "kind": "sftp_csv",
        "description": "Net sales by customer group, for the downstream value chain: sales through dealers and distributors. "
                       "Other customer groups are read and left out.",
        "spec": {
            "columns": {"site": None, "date": "Invoice Date", "value": "Net Value", "unit": "Currency", "metric": ["Customer Group"]},
            "metric": {"by": "map", "map": {"Dealer": "SALES_DEALERS_INR", "Distributor": "SALES_DEALERS_INR", "Retail": None,
                                            "E-commerce": None, "Export": None, "Institutional": None}},
            "site": {"by": "code", "map": {}},
            "date": {"format": "DD.MM.YYYY"},
            "unit": {"map": {"INR": "INR"}},
            "sign": "as_is", "scale": 1, "aggregate": "sum",
            "filters": [],
        },
        "columns": ["Invoice No", "Customer", "Customer Group", "Invoice Date", "Net Value", "Currency"],
    },
    "hrms_workforce": {
        "name": "HRMS – workforce summary",
        "family": "HRMS",
        "kind": "excel_template",
        "description": "One row per location, date and measure: headcount by gender, age and category, exits, wages and training "
                       "hours, and the BRSR social figures HR keeps (differently abled staff, turnover, well-being and retirement "
                       "benefits, parental leave, training and reviews, minimum wage, median remuneration), each named as the "
                       "social form names it. Annual figures are dated at the year end; they are added up across locations, as "
                       "the form adds them up. New hires and the generic 'benefits coverage' and 'parental leave taken' rows are "
                       "read and left out: the BRSR asks for them split, under the named measures.",
        "spec": {
            "columns": {"site": "Location", "date": "As of", "value": "Value", "unit": None, "metric": ["Measure"]},
            "metric": {"by": "map", "map": {
                "Permanent employees - male": "HC_EMP_PERM_M", "Permanent employees - female": "HC_EMP_PERM_F",
                "Permanent workers - male": "HC_WRK_PERM_M", "Permanent workers - female": "HC_WRK_PERM_F",
                "Contract workers - male": "HC_WRK_CONTRACT_M", "Contract workers - female": "HC_WRK_CONTRACT_F",
                "Headcount under 30": "HC_AGE_U30", "Headcount 30-50": "HC_AGE_30_50", "Headcount over 50": "HC_AGE_O50",
                "Exits - permanent employees": "LEAVERS_PERM", "Gross wages - total": "WAGES_TOTAL_INR",
                "Gross wages - female": "WAGES_FEMALE_INR", "Training hours": "TRAINING_HOURS_H",
                "New hires - male": None, "New hires - female": None, "Paid below minimum wage": None,
                "Benefits coverage": None, "Parental leave taken": None}},
            "site": {"by": "code", "map": {}},
            "date": {"format": "auto"},
            "unit": {"map": {}},
            "sign": "as_is", "scale": 1, "aggregate": "sum",
            # Headcount is a count on a date: a year of monthly rows keeps the last one. Exits, wages and hours add up.
            "aggregateBy": {c: "last" for c in ("HC_EMP_PERM_M", "HC_EMP_PERM_F", "HC_WRK_PERM_M", "HC_WRK_PERM_F", "HC_WRK_CONTRACT_M",
                                                "HC_WRK_CONTRACT_F", "HC_AGE_U30", "HC_AGE_30_50", "HC_AGE_O50")},
            "filters": [],
        },
        "columns": ["Location", "As of", "Measure", "Value"],
    },
    "meter_interval": {
        "name": "Meters / BMS – interval readings",
        "family": "METER",
        "kind": "webhook_push",
        "description": "Interval kWh or kL pushed by a meter gateway or BMS. The site and the metric come from the meter number, "
                       "as registered under Site meters. A month is filed after it ends; until then its readings are held.",
        "spec": {
            "columns": {"site": "meter", "date": "start", "value": "value", "unit": "unit", "metric": []},
            "metric": {"by": "meter"},
            "site": {"by": "meter", "map": {}},
            "date": {"format": "auto"},
            "unit": {"map": {}},
            "sign": "as_is", "scale": 1, "aggregate": "sum",
            "filters": [],
        },
        "columns": ["meter", "start", "end", "value", "unit"],
    },
}


# BRSR social tables HR keeps, from the social catalogue (WS6): the measure is the form's own name for the cell.
HRMS_SOCIAL_TABLES = ("A18A", "A18B", "A20", "P3E1A", "P3E1B", "P3E2", "P3E5", "P3E8", "P3E9", "P5E2", "P5E3A", "P5E3B")


def _hrms_social() -> None:
    from app.esg.social.catalog import INPUTS, pick

    spec = LIBRARY["hrms_workforce"]["spec"]
    mapped = {v for v in spec["metric"]["map"].values() if v}
    for i in INPUTS.values():
        if i.table in HRMS_SOCIAL_TABLES and i.code not in mapped:
            spec["metric"]["map"][pick(i.name, "en")] = i.code
            if i.agg == "LAST":  # a rate, a median, a yes / no: the latest row of the year
                spec["aggregateBy"][i.code] = "last"


_hrms_social()


def hrms_measure(code: str) -> str:
    """The HRMS template's measure name for a metric."""
    return next(k for k, v in LIBRARY["hrms_workforce"]["spec"]["metric"]["map"].items() if v == code)


def sample_rows(key: str, site_codes: list[str], month: date) -> list[dict]:
    """A few rows in the template's own layout, with the company's site codes, to try a template on."""
    d = lambda day: date(month.year, month.month, day).strftime("%d.%m.%Y")  # noqa: E731
    codes = site_codes or ["SITE-1"]
    if key == "erp_fuel_grn":
        return [{"GRN No": f"50001{i:03d}", "Plant": codes[i % len(codes)], "Posting Date": d(3 + i), "Material": "HSD",
                 "Quantity": f"{1800 + 150 * i:,}", "UoM": "LTR", "Vendor": "SAMPLE FUELS"} for i in range(4)]
    if key == "erp_spend":
        groups = ["Fabric", "Yarn", "Elastic", "Packaging", "Services"]
        return [{"Invoice No": f"INV{i:05d}", "Vendor": f"V{100 + i}", "Vendor Name": f"Sample vendor {i + 1}", "Material Group": g,
                 "Posting Date": d(5 + i), "Amount": f"{(i + 2) * 125000:.2f}", "Currency": "INR"} for i, g in enumerate(groups)]
    if key == "erp_sales":
        groups = ["Dealer", "Distributor", "Retail", "E-commerce"]
        return [{"Invoice No": f"SI{i:05d}", "Customer": f"C{200 + i}", "Customer Group": g, "Invoice Date": d(10 + i),
                 "Net Value": f"{(i + 3) * 410000:.2f}", "Currency": "INR"} for i, g in enumerate(groups)]
    if key == "hrms_workforce":
        as_of = date(month.year, month.month, 1).isoformat()
        return [{"Location": codes[0], "As of": as_of, "Measure": m, "Value": v} for m, v in
                (("Permanent employees - male", "120"), ("Permanent employees - female", "310"), ("Training hours", "1460"),
                 ("New hires - female", "18"), (hrms_measure("S_P3E8_EMP_F_HS"), "296"))]
    if key == "meter_interval":
        return [{"meter": "METER-NO", "start": f"{month:%Y-%m}-01T{h:02d}:00:00+05:30", "end": f"{month:%Y-%m}-01T{h + 1:02d}:00:00+05:30",
                 "value": f"{410 + 7 * h}", "unit": "kWh"} for h in range(3)]
    return []


def to_csv(rows: list[dict]) -> bytes:
    if not rows:
        return b""
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=list(rows[0]), lineterminator="\n")
    w.writeheader()
    w.writerows(rows)
    return buf.getvalue().encode("utf-8")
