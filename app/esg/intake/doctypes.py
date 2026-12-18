"""The documents the portal reads (v1), their fields, and the measures they fill.

``labels`` are the printed captions the offline reader looks for, most usual
first. They are not used with Claude, which reads the page itself.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

from .parse import to_date, to_number

NUMBER, DATE, TEXT = "number", "date", "text"


@dataclass(frozen=True)
class FieldSpec:
    name: str
    label: str
    kind: str
    unit: str | None = None
    key: bool = False  # the value, the period and the reference: low confidence on these needs a person
    labels: tuple[str, ...] = ()
    pattern: str | None = None  # what the value looks like, when not a plain number, date or reference


@dataclass(frozen=True)
class DocType:
    code: str
    label: str
    fields: tuple[FieldSpec, ...]
    keywords: str  # regex on the upper-cased page text, for the offline classifier
    period: str = "range"  # "range": periodStart..periodEnd; "date": one dated purchase; "either"
    date_field: str = "invoiceDate"
    tod: bool = False
    meter_kind: str | None = None  # the kind of site meter its account number is matched against
    account_field: str | None = None
    note: str | None = None  # shown when the document fills no measure

    def field(self, name: str) -> FieldSpec | None:
        return next((f for f in self.fields if f.name == name), None)


def F(name, label, kind, unit=None, *labels, key=False, pattern=None) -> FieldSpec:
    return FieldSpec(name, label, kind, unit, key, tuple(labels), pattern)


REST = r"[A-Za-z][A-Za-z0-9 ,()&./\-]{1,58}[A-Za-z0-9)]"  # a short description to the end of the line
_PERIOD = (r"(?:Billing|Reading|Bill|Supply|Log|Consumption)\s*Period(?:\s*From)?", r"Period\s*From", r"From\s*Date")
_PERIOD_END = (r"(?:Period\s*)?To\s*Date", r"Period\s*To", r"Present\s*Reading\s*Date", r"Current\s*Reading\s*Date")
_AMOUNT = (r"(?:Net\s*)?Amount\s*Payable", r"Total\s*Amount\s*Payable", r"Total\s*(?:Invoice\s*)?(?:Amount|Value)", r"Bill\s*Amount",
           r"Grand\s*Total", r"Total\s*Payable")
_INV_NO = (r"Invoice\s*(?:No\.?|Number)", r"Bill\s*(?:No\.?|Number)")
_INV_DATE = (r"Invoice\s*Date", r"Date\s*of\s*Invoice", r"Bill\s*Date")
_ACCOUNT = (r"RR\s*No\.?", r"Consumer\s*(?:No\.?|Number)", r"Account\s*(?:ID|No\.?|Number)", r"Service\s*(?:Connection\s*)?No\.?",
            r"CA\s*No\.?", r"BP\s*No\.?")


def _start(*extra):
    return F("periodStart", "Period from", DATE, None, *_PERIOD, *extra, key=True)


def _end(*extra):
    return F("periodEnd", "Period to", DATE, None, *_PERIOD_END, *extra, key=True)


DOC_TYPES: dict[str, DocType] = {d.code: d for d in [
    DocType("ELECTRICITY_BILL", "Electricity bill", (
        F("consumerNo", "Consumer / account number", TEXT, None, *_ACCOUNT, key=True),
        F("meterNo", "Meter number", TEXT, None, r"Meter\s*(?:Sl\.?\s*)?(?:No\.?|Number)", r"Meter\s*Serial(?:\s*No\.?)?"),
        F("billNo", "Bill number", TEXT, None, r"Bill\s*(?:No\.?|Number)", r"Invoice\s*No\.?", key=True),
        F("billDate", "Bill date", DATE, None, r"Bill\s*Date", r"Date\s*of\s*(?:Bill|Issue)", r"Issue\s*Date"),
        _start(r"Previous\s*Reading\s*Date"), _end(),
        F("sanctionedDemandKva", "Sanctioned / contract demand", NUMBER, "kVA", r"Sanctioned\s*(?:Load|Demand)", r"Contract\s*Demand"),
        F("unitsKwh", "Units consumed", NUMBER, "kWh", r"Units\s*Consumed", r"Billed\s*Units", r"Consumption\s*\(Units\)",
          r"Total\s*Units", r"Net\s*Units", r"Energy\s*Consumed", key=True),
        F("kvah", "kVAh", NUMBER, "kVAh", r"kVAh\s*Consumed", r"Units\s*\(kVAh\)", r"kVAh"),
        F("maxDemandKva", "Maximum demand", NUMBER, "kVA", r"(?:Recorded|Maximum)\s*(?:MD|Demand)", r"MD\s*\(kVA\)"),
        F("powerFactor", "Power factor", NUMBER, None, r"(?:Average\s*|Avg\.?\s*)?Power\s*Factor", r"Avg\.?\s*PF"),
        F("solarExportKwh", "Solar / net-metering export", NUMBER, "kWh", r"(?:Solar\s*)?Export(?:ed)?\s*(?:Units|kWh)", r"Net\s*Metering\s*Export"),
        F("greenTariffKwh", "Green tariff units", NUMBER, "kWh", r"Green\s*(?:Tariff|Energy)\s*Units", r"Renewable\s*(?:Energy\s*)?Units"),
        F("energyChargesInr", "Energy charges", NUMBER, "INR", r"Energy\s*Charges"),
        F("tariffInrPerKwh", "Energy tariff", NUMBER, "INR/kWh", r"(?:Energy\s*)?(?:Tariff|Rate)\s*\((?:Rs\.?|INR|₹)\s*/\s*(?:kWh|Unit)\)",
          r"Rate\s*per\s*(?:Unit|kWh)"),
        F("taxInr", "Tax / electricity duty", NUMBER, "INR", r"Electricity\s*(?:Tax|Duty)", r"Tax\s*on\s*Sale", r"Taxes?\s*\(Rs\.?\)"),
        F("amountInr", "Total amount", NUMBER, "INR", *_AMOUNT, key=True),
     ), r"ELECTRICITY|ENERGY BILL|DISCOM|POWER SUPPLY|KWH", tod=True, meter_kind="ELECTRICITY", account_field="consumerNo"),
    DocType("OPEN_ACCESS_INVOICE", "Open-access / captive solar invoice", (
        F("invoiceNo", "Invoice number", TEXT, None, *_INV_NO, key=True),
        F("invoiceDate", "Invoice date", DATE, None, *_INV_DATE),
        F("consumerNo", "Consumer / account number", TEXT, None, *_ACCOUNT),
        _start(), _end(),
        F("unitsKwh", "Energy delivered", NUMBER, "kWh", r"(?:Energy|Units)\s*(?:Supplied|Delivered|Billed|Adjusted)", r"Net\s*Energy", key=True),
        F("tariffInrPerKwh", "Tariff", NUMBER, "INR/kWh", r"(?:Tariff|Rate)\s*\((?:Rs\.?|INR|₹)\s*/\s*(?:kWh|Unit)\)"),
        F("energyChargesInr", "Energy charges", NUMBER, "INR", r"Energy\s*Charges"),
        F("amountInr", "Total amount", NUMBER, "INR", *_AMOUNT, key=True),
     ), r"OPEN ACCESS|CAPTIVE|SOLAR (?:POWER|ENERGY) (?:SUPPLY|PURCHASE)|POWER PURCHASE", meter_kind="OPEN_ACCESS", account_field="consumerNo"),
    DocType("DIESEL_INVOICE", "Diesel purchase invoice", (
        F("invoiceNo", "Invoice number", TEXT, None, *_INV_NO, key=True),
        F("invoiceDate", "Invoice date", DATE, None, *_INV_DATE, key=True),
        F("product", "Product", TEXT, None, r"Product", r"Description", pattern=REST),
        F("quantityL", "Quantity", NUMBER, "L", r"Quantity\s*\((?:Litres|Ltrs|L)\)", r"Qty\.?\s*\((?:Litres|Ltrs|L)\)", r"Litres\s*Supplied", key=True),
        F("rateInrPerL", "Rate", NUMBER, "INR/L", r"Rate\s*\((?:Rs\.?|INR|₹)\s*/\s*(?:Litre|Ltr|L)\)", r"Rate\s*per\s*Litre"),
        F("amountInr", "Total amount", NUMBER, "INR", *_AMOUNT, key=True),
     ), r"HIGH SPEED DIESEL|\bHSD\b|DIESEL", period="date"),
    DocType("DG_LOGBOOK", "DG logbook page", (
        F("dgSet", "DG set", TEXT, None, r"DG\s*Set(?:\s*(?:ID|No\.?))?", pattern=REST),
        _start(r"Log\s*Period"), _end(),
        F("openingHours", "Opening hour-meter reading", NUMBER, "h", r"Opening\s*(?:Hour\s*Meter|HMR)(?:\s*Reading)?"),
        F("closingHours", "Closing hour-meter reading", NUMBER, "h", r"Closing\s*(?:Hour\s*Meter|HMR)(?:\s*Reading)?"),
        F("runHours", "Run hours", NUMBER, "h", r"(?:Total\s*)?Run(?:ning)?\s*Hours", r"Hours\s*Run", key=True),
        F("dieselConsumedL", "Diesel consumed", NUMBER, "L", r"(?:Diesel|HSD)\s*(?:Consumed|Used)"),
        F("kwhGenerated", "Energy generated", NUMBER, "kWh", r"(?:Units|kWh|Energy)\s*Generated"),
     ), r"LOG\s*BOOK|LOGBOOK|HOUR METER|\bHMR\b"),
    DocType("LPG_INVOICE", "LPG invoice", (
        F("invoiceNo", "Invoice number", TEXT, None, *_INV_NO, key=True),
        F("invoiceDate", "Invoice date", DATE, None, *_INV_DATE, key=True),
        F("cylinders", "Cylinders", NUMBER, "count", r"(?:No\.?\s*of\s*)?Cylinders(?:\s*Supplied)?"),
        F("cylinderSizeKg", "Cylinder size", NUMBER, "kg", r"Cylinder\s*(?:Size|Capacity)(?:\s*\(kg\))?"),
        F("quantityKg", "Quantity", NUMBER, "kg", r"Total\s*(?:Quantity|Net\s*Weight|Weight)\s*\(kg\)", r"Quantity\s*\(kg\)", key=True),
        F("amountInr", "Total amount", NUMBER, "INR", *_AMOUNT, key=True),
     ), r"\bLPG\b|LIQUEFIED PETROLEUM|CYLINDER", period="date"),
    DocType("PNG_INVOICE", "Piped natural gas bill", (
        F("consumerNo", "Consumer / BP number", TEXT, None, *_ACCOUNT, key=True),
        F("billNo", "Bill number", TEXT, None, *_INV_NO, key=True),
        F("billDate", "Bill date", DATE, None, *_INV_DATE),
        _start(), _end(),
        F("volumeScm", "Gas consumed", NUMBER, "scm", r"(?:Gas\s*)?Consumption\s*\(SCM\)", r"Billed\s*(?:Volume|Quantity)\s*\(SCM\)", r"Volume\s*\(SCM\)", key=True),
        F("amountInr", "Total amount", NUMBER, "INR", *_AMOUNT, key=True),
     ), r"PIPED NATURAL GAS|\bPNG\b|\bSCM\b", meter_kind="GAS", account_field="consumerNo"),
    DocType("WATER_BILL", "Water bill", (
        F("consumerNo", "Consumer / RR number", TEXT, None, *_ACCOUNT, key=True),
        F("billNo", "Bill number", TEXT, None, *_INV_NO, key=True),
        F("billDate", "Bill date", DATE, None, *_INV_DATE),
        _start(), _end(),
        F("volumeKl", "Water consumed", NUMBER, "kL", r"Consumption\s*\((?:kL|KL|Kilo\s*Litres)\)", r"Water\s*Consumed(?:\s*\(kL\))?", r"Quantity\s*\(kL\)", key=True),
        F("amountInr", "Total amount", NUMBER, "INR", *_AMOUNT, key=True),
     ), r"WATER (?:SUPPLY|BILL|CHARGES)|SEWERAGE", meter_kind="WATER", account_field="consumerNo"),
    DocType("WATER_TANKER_INVOICE", "Water tanker invoice", (
        F("invoiceNo", "Invoice number", TEXT, None, *_INV_NO, key=True),
        F("invoiceDate", "Invoice date", DATE, None, *_INV_DATE, key=True),
        F("periodStart", "Supply from", DATE, None, r"Supply\s*Period(?:\s*From)?", r"Period\s*From"),
        F("periodEnd", "Supply to", DATE, None, *_PERIOD_END),
        F("trips", "Tanker trips", NUMBER, "count", r"(?:No\.?\s*of\s*)?(?:Trips|Loads)"),
        F("tankerCapacityKl", "Tanker capacity", NUMBER, "kL", r"Tanker\s*Capacity(?:\s*\(kL\))?"),
        F("volumeKl", "Water supplied", NUMBER, "kL", r"Total\s*(?:Quantity|Volume)\s*\(kL\)", r"Quantity\s*\(kL\)", key=True),
        F("amountInr", "Total amount", NUMBER, "INR", *_AMOUNT, key=True),
     ), r"TANKER", period="either"),
    DocType("WASTE_MANIFEST", "Waste manifest / Form 10 / recycler invoice", (
        F("documentNo", "Manifest / invoice number", TEXT, None, r"Manifest\s*(?:No\.?|Number)", r"Form\s*10\s*(?:Serial\s*)?No\.?", *_INV_NO, key=True),
        F("documentDate", "Date of dispatch", DATE, None, r"Date\s*of\s*(?:Dispatch|Transport)", r"Dispatch\s*Date", *_INV_DATE, key=True),
        F("wasteDescription", "Waste", TEXT, None, r"Waste\s*(?:Description|Category|Type)", r"Description\s*of\s*Waste", pattern=REST),
        F("disposalRoute", "Sent for", TEXT, None, r"(?:Mode\s*of\s*)?(?:Disposal|Treatment)(?:\s*(?:Route|Method))?", pattern=REST),
        F("quantityT", "Quantity (tonnes)", NUMBER, "t", r"(?:Net\s*)?(?:Quantity|Weight)\s*\((?:MT|Tonnes|t)\)", key=True),
        F("quantityKg", "Quantity (kg)", NUMBER, "kg", r"(?:Net\s*)?(?:Quantity|Weight)\s*\(kg\)"),
        F("amountInr", "Total amount", NUMBER, "INR", *_AMOUNT),
     ), r"FORM\s*-?\s*10|MANIFEST|HAZARDOUS WASTE|RECYCLER|WASTE", period="date", date_field="documentDate"),
    DocType("REFRIGERANT_INVOICE", "Refrigerant top-up invoice", (
        F("invoiceNo", "Invoice number", TEXT, None, *_INV_NO, key=True),
        F("invoiceDate", "Invoice date", DATE, None, *_INV_DATE, key=True),
        F("refrigerant", "Refrigerant", TEXT, None, r"Refrigerant(?:\s*Type)?", r"Gas\s*Type", pattern=r"R-?\d{2,3}[A-Za-z]?"),
        F("quantityKg", "Quantity charged", NUMBER, "kg", r"Quantity\s*\(kg\)", r"Qty\.?\s*\(kg\)", r"Gas\s*Charged\s*\(kg\)", key=True),
        F("equipment", "Equipment", TEXT, None, r"Equipment(?:\s*Serviced)?", r"Unit\s*Serviced", pattern=REST),
        F("amountInr", "Total amount", NUMBER, "INR", *_AMOUNT),
     ), r"REFRIGERANT|R-?410A|GAS CHARGING|TOP-?UP OF GAS", period="date"),
    DocType("FUEL_CARD", "Fuel card statement (owned vehicles)", (
        F("statementNo", "Statement number", TEXT, None, r"Statement\s*(?:No\.?|Number)", key=True),
        _start(r"Statement\s*Period"), _end(),
        F("cardNo", "Card number (last digits)", TEXT, None, r"Card\s*(?:No\.?|Number)", pattern=r"[X*\d ]{4,19}\d{4}"),
        F("vehicleNo", "Vehicle", TEXT, None, r"Vehicle\s*(?:No\.?|Number|Registration)", pattern=r"[A-Z]{2}[ -]?\d{1,2}[ -]?[A-Z]{1,3}[ -]?\d{1,4}"),
        F("quantityL", "Fuel drawn", NUMBER, "L", r"Total\s*(?:Quantity|Volume)\s*\((?:Litres|L)\)", r"Quantity\s*\((?:Litres|L)\)", key=True),
        F("amountInr", "Total amount", NUMBER, "INR", *_AMOUNT),
     ), r"FUEL CARD|FLEET CARD", note="Vehicle fuel has no measure in your catalogue yet, so this statement is kept as evidence and fills no entry."),
    DocType("REC_STATEMENT", "Renewable energy certificate / green tariff statement", (
        F("certificateId", "Certificate / statement ID", TEXT, None, r"Certificate\s*(?:ID|No\.?)", r"Redemption\s*(?:ID|No\.?)", r"Statement\s*No\.?", key=True),
        F("registry", "Registry", TEXT, None, r"Registry", r"Issued\s*(?:by|under)", pattern=REST),
        F("periodStart", "Vintage from", DATE, None, r"Vintage\s*(?:Period\s*)?From", r"Generation\s*Period\s*From"),
        F("periodEnd", "Vintage to", DATE, None, r"Vintage\s*(?:Period\s*)?To", r"Generation\s*Period\s*To"),
        F("quantityMwh", "Quantity", NUMBER, "MWh", r"Quantity\s*\(MWh\)", r"(?:Certificates|Volume)\s*\(MWh\)", key=True),
        F("technology", "Technology", TEXT, None, r"Technology", r"Energy\s*Source", pattern=REST),
     ), r"\bI-?REC\b|RENEWABLE ENERGY CERTIFICATE|GREEN TARIFF STATEMENT|REC REGISTRY",
     note="Certificates are not electricity used, so this statement is kept as evidence for market-based Scope 2 and fills no entry."),
]}

# How a field read from a document is named on screen, whatever the document. A name that
# means different things on different documents gets a neutral label here.
_NEUTRAL_LABELS = {
    "consumerNo": "Consumer number", "billingPeriod": "Billing period", "periodStart": "Period from", "periodEnd": "Period to",
    "unitsKwh": "Units (kWh)", "demandKva": "Recorded demand (kVA)", "amountInr": "Total amount (₹)", "quantityKg": "Quantity (kg)",
    "quantityL": "Quantity (litres)", "quantityKl": "Quantity (kL)", "quantityMwh": "Quantity (MWh)", "volumeKl": "Water (kL)",
    "metricValue": "Value for this month",
}
FIELD_LABELS: dict[str, str] = dict(_NEUTRAL_LABELS)
for _d in DOC_TYPES.values():
    for _f in _d.fields:
        FIELD_LABELS.setdefault(_f.name, _f.label)


def field_label(name: str) -> str:
    """Never the field's internal name: an unknown one is spelt out ("sanctionedDemandKva" -> "Sanctioned demand kva")."""
    return FIELD_LABELS.get(name) or re.sub(r"(?<=[a-z0-9])([A-Z])", r" \1", name).capitalize()


# Most specific first: a DG logbook mentions diesel; a manifest may mention an invoice.
CLASSIFY_ORDER = ["REC_STATEMENT", "FUEL_CARD", "WASTE_MANIFEST", "REFRIGERANT_INVOICE", "DG_LOGBOOK", "DIESEL_INVOICE",
                  "LPG_INVOICE", "PNG_INVOICE", "WATER_TANKER_INVOICE", "WATER_BILL", "OPEN_ACCESS_INVOICE", "ELECTRICITY_BILL"]
assert set(CLASSIFY_ORDER) == set(DOC_TYPES)

DISCOMS = {"BESCOM": r"BESCOM|BANGALORE ELECTRICITY", "MSEDCL": r"MSEDCL|MAHAVITARAN|MAHARASHTRA STATE ELECTRICITY",
           "TANGEDCO": r"TANGEDCO|TNPDCL|TAMIL NADU (?:GENERATION|POWER DISTRIBUTION)", "UPPCL": r"UPPCL|UTTAR PRADESH POWER",
           "DHBVN": r"DHBVN|DAKSHIN HARYANA"}

TOD_ROW = re.compile(r"(?im)^[^\S\r\n]*((?:Peak|Off[- ]?peak|Normal|Night|Morning\s*peak|Evening\s*peak|Zone\s*[A-D]|TOD\s*[1-4])"
                     r"[^\r\n]*?)[^\S\r\n]+(\d{1,3}(?:,\d{2,3})+|\d+)(?:\.\d+)?[^\S\r\n]*kWh")

# What fills which measure.
WASTE_TYPE = [("WASTE_ETP_SLUDGE_T", r"sludge"), ("WASTE_EWASTE_T", r"e-?waste|electronic"), ("WASTE_FABRIC_T", r"fabric|cutting|textile"),
              ("WASTE_PACKAGING_T", r"packag|carton|corrugat"), ("WASTE_HAZARDOUS_T", r"hazardous|used oil|spent|schedule")]
WASTE_ROUTE = [("WASTE_RECYCLED_T", r"recycl"), ("WASTE_COPROCESSED_T", r"co-?process"), ("WASTE_LANDFILL_T", r"landfill"),
               ("WASTE_INCINERATED_T", r"incinerat")]


@dataclass(frozen=True)
class Target:
    metric_code: str
    value: float
    unit: str
    start: date
    end: date
    value_field: str  # the field the value comes from
    fields: tuple[str, ...]  # every field that went into it, for its confidence


def _val(fields: dict, name: str) -> float | None:
    v = (fields.get(name) or {}).get("value")
    return to_number(v) if v is not None else None


def _day(fields: dict, name: str) -> date | None:
    v = (fields.get(name) or {}).get("value")
    return to_date(str(v)) if v else None


def period_of(dt: DocType, fields: dict) -> tuple[date | None, date | None, tuple[str, ...]]:
    """The days the document covers: its period, or the day of a purchase."""
    if dt.period in ("range", "either"):
        a, b = _day(fields, "periodStart"), _day(fields, "periodEnd")
        if a and b or dt.period == "range":
            return a, b, ("periodStart", "periodEnd")
    d = _day(fields, dt.date_field)
    return d, d, (dt.date_field,)


def targets(code: str, fields: dict) -> list[Target]:
    """The measures this document fills, with the whole value for its whole period (not yet split by month)."""
    dt = DOC_TYPES.get(code)
    if dt is None:
        return []
    start, end, pf = period_of(dt, fields)
    if start is None or end is None:
        return []
    out: list[Target] = []

    def add(metric: str, field: str, unit: str, value: float | None = None):
        v = _val(fields, field) if value is None else value
        if v is not None:
            out.append(Target(metric, v, unit, start, end, field, (field, *pf)))

    if code == "ELECTRICITY_BILL":
        add("ELEC_GRID_KWH", "unitsKwh", "kWh")
    elif code == "OPEN_ACCESS_INVOICE":
        add("ELEC_PPA_KWH", "unitsKwh", "kWh")
    elif code == "DIESEL_INVOICE":
        add("DG_DIESEL_L", "quantityL", "L")
    elif code == "DG_LOGBOOK":
        add("DG_RUN_HOURS", "runHours", "h")
    elif code == "LPG_INVOICE":
        add("LPG_KG", "quantityKg", "kg")
    elif code == "PNG_INVOICE":
        add("PNG_SCM", "volumeScm", "scm")
    elif code == "WATER_BILL":
        add("WATER_MUNICIPAL_KL", "volumeKl", "kL")
    elif code == "WATER_TANKER_INVOICE":
        add("WATER_TANKER_KL", "volumeKl", "kL")
    elif code == "REFRIGERANT_INVOICE":
        add("REFRIGERANT_KG", "quantityKg", "kg")
    elif code == "WASTE_MANIFEST":
        field, t = ("quantityT", _val(fields, "quantityT")) if _val(fields, "quantityT") is not None else ("quantityKg", None)
        if t is None and _val(fields, "quantityKg") is not None:
            t = _val(fields, "quantityKg") / 1000
        if t is not None:
            what = str((fields.get("wasteDescription") or {}).get("value") or "")
            route = str((fields.get("disposalRoute") or {}).get("value") or "")
            for metric, rx in WASTE_TYPE:
                if re.search(rx, what, re.I):
                    add(metric, field, "t", t)
                    break
            for metric, rx in WASTE_ROUTE:
                if re.search(rx, route, re.I):
                    add(metric, field, "t", t)
                    break
    return out
