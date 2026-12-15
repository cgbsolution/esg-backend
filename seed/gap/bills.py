"""Synthetic Indian bills and invoices: the OCR golden set and the demo uploads.

Every number is invented and every page says so. Layouts follow the usual
captions of each DISCOM and supplier type so the reader meets variety: Indian
digit grouping, four date styles, captions in tables, inline and two per row,
one bill with a scanning slip ("2O26") and one bi-monthly bill.

``python -m scripts.make_bill_fixtures`` writes them with their ground truth to
``tests/fixtures/bills``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from fpdf import FPDF

BANNER = "SYNTHETIC TEST DOCUMENT - generated for software testing; every number is invented."


@dataclass
class Bill:
    file: str
    doc_type: str
    issuer: str  # what the classifier should return
    header: list[str]
    rows: list  # (caption, printed value) or [(caption, value), (caption, value)] for two on a row
    truth: dict
    style: str = "table"  # table | inline
    tod: list[tuple[str, str]] = field(default_factory=list)  # (slot caption, printed kWh)
    tod_truth: list[float] = field(default_factory=list)
    extra: list[str] = field(default_factory=list)  # lines printed after the rows
    site_slot: str | None = None  # the demo site whose meter carries this account (S08 -> KTW-S08 / PAGE-S08)


def _ebill(file, issuer, header, rows, truth, **kw) -> Bill:
    return Bill(file, "ELECTRICITY_BILL", issuer, header, rows, truth, **kw)


BILLS: list[Bill] = [
    _ebill("bescom-ht-2026-04.pdf", "BESCOM",
           ["BANGALORE ELECTRICITY SUPPLY COMPANY LIMITED (BESCOM)", "HT ELECTRICITY BILL", "Sample layout - not issued by BESCOM."],
           [("RR No.", "HTB-58213"), ("Meter Sl. No.", "BM7731042"), ("Bill No.", "BS2605-118204"), ("Bill Date", "20-05-2026"),
            ("Billing Period", "16-04-2026 to 15-05-2026"), ("Sanctioned Demand (kVA)", "500"), ("Units Consumed (kWh)", "3,18,240"),
            ("kVAh Consumed", "3,34,990"), ("Recorded MD (kVA)", "462"), ("Average Power Factor", "0.95"),
            ("Energy Tariff (Rs./kWh)", "8.35"), ("Energy Charges (Rs.)", "26,57,304.00"), ("Demand Charges (Rs.)", "1,75,000.00"),
            ("Electricity Tax (Rs.)", "2,39,157.36"), ("Net Amount Payable (Rs.)", "30,71,461.36")],
           {"consumerNo": "HTB-58213", "meterNo": "BM7731042", "billNo": "BS2605-118204", "billDate": "2026-05-20",
            "periodStart": "2026-04-16", "periodEnd": "2026-05-15", "sanctionedDemandKva": 500, "unitsKwh": 318240, "kvah": 334990,
            "maxDemandKva": 462, "powerFactor": 0.95, "tariffInrPerKwh": 8.35, "energyChargesInr": 2657304, "taxInr": 239157.36,
            "amountInr": 3071461.36},
           tod=[("Peak (06:00-10:00, 18:00-22:00)", "79,560"), ("Normal (10:00-18:00)", "1,59,120"), ("Night (22:00-06:00)", "79,560")],
           tod_truth=[79560, 159120, 79560], site_slot="S08"),
    _ebill("bescom-ht-2026-05.pdf", "BESCOM",
           ["BANGALORE ELECTRICITY SUPPLY COMPANY LIMITED (BESCOM)", "HT ELECTRICITY BILL", "Sample layout - not issued by BESCOM."],
           [("RR No.", "HTB-58213"), ("Meter Sl. No.", "BM7731042"), ("Bill No.", "BS2606-121877"), ("Bill Date", "19-06-2026"),
            ("Billing Period", "16-05-2026 to 15-06-2O26"), ("Sanctioned Demand (kVA)", "500"), ("Units Consumed (kWh)", "3,30,150"),
            ("kVAh Consumed", "3,47,526"), ("Recorded MD (kVA)", "471"), ("Average Power Factor", "0.95"),
            ("Solar Export Units (kWh)", "4,820"), ("Energy Tariff (Rs./kWh)", "8.35"), ("Energy Charges (Rs.)", "27,56,752.50"),
            ("Demand Charges (Rs.)", "1,75,000.00"), ("Electricity Tax (Rs.)", "2,48,107.73"), ("Net Amount Payable (Rs.)", "31,79,860.23")],
           {"consumerNo": "HTB-58213", "meterNo": "BM7731042", "billNo": "BS2606-121877", "billDate": "2026-06-19",
            "periodStart": "2026-05-16", "periodEnd": "2026-06-15", "sanctionedDemandKva": 500, "unitsKwh": 330150, "kvah": 347526,
            "maxDemandKva": 471, "powerFactor": 0.95, "solarExportKwh": 4820, "tariffInrPerKwh": 8.35, "energyChargesInr": 2756752.5,
            "taxInr": 248107.73, "amountInr": 3179860.23},
           tod=[("Peak (06:00-10:00, 18:00-22:00)", "82,540"), ("Normal (10:00-18:00)", "1,65,070"), ("Night (22:00-06:00)", "82,540")],
           tod_truth=[82540, 165070, 82540], site_slot="S08"),
    _ebill("msedcl-lt-2026-05.pdf", "MSEDCL",
           ["MAHARASHTRA STATE ELECTRICITY DISTRIBUTION CO. LTD. (MSEDCL)", "LT INDUSTRIAL ELECTRICITY BILL", "Sample layout - not issued by MSEDCL."],
           [("Consumer No.", "170019284561"), ("Meter No.", "MH05227310"), ("Bill No.", "MS-2605-55821"), ("Bill Date", "05/06/2026"),
            ("Billing Period", "01/05/2026 to 31/05/2026"), ("Contract Demand (kVA)", "150"), ("Billed Units (kWh)", "48,212"),
            ("kVAh Consumed", "51,290"), ("Recorded Demand (kVA)", "118"), ("Power Factor", "0.94"), ("Rate per Unit (Rs.)", "9.12"),
            ("Energy Charges (Rs.)", "4,39,693.44"), ("Fixed Charges (Rs.)", "26,250.00"), ("Electricity Duty (Rs.)", "32,977.01"),
            ("Total Amount Payable (Rs.)", "4,98,920.45")],
           {"consumerNo": "170019284561", "meterNo": "MH05227310", "billNo": "MS-2605-55821", "billDate": "2026-06-05",
            "periodStart": "2026-05-01", "periodEnd": "2026-05-31", "sanctionedDemandKva": 150, "unitsKwh": 48212, "kvah": 51290,
            "maxDemandKva": 118, "powerFactor": 0.94, "tariffInrPerKwh": 9.12, "energyChargesInr": 439693.44, "taxInr": 32977.01,
            "amountInr": 498920.45}, style="inline"),
    _ebill("tangedco-lt-2026-04.pdf", "TANGEDCO",
           ["TAMIL NADU POWER DISTRIBUTION CORPORATION LTD (TNPDCL / TANGEDCO)", "BI-MONTHLY LT ELECTRICITY BILL", "Sample layout - not issued by TNPDCL."],
           [[("Service Connection No.", "SC-0912-3456"), ("Meter Serial No.", "TN8841207")],
            [("Bill No.", "TN2606-00931"), ("Bill Date", "08.06.2026")],
            ("Reading Period", "05.04.2026 to 02.06.2026"), ("Sanctioned Load (kW)", "98"), ("Consumption (Units)", "21,480"),
            ("Rate per Unit (Rs.)", "8.15"), ("Energy Charges (Rs.)", "1,75,062.00"), ("Electricity Tax (Rs.)", "8,753.10"),
            ("Net Amount Payable (Rs.)", "1,83,815.10")],
           {"consumerNo": "SC-0912-3456", "meterNo": "TN8841207", "billNo": "TN2606-00931", "billDate": "2026-06-08",
            "periodStart": "2026-04-05", "periodEnd": "2026-06-02", "sanctionedDemandKva": 98, "unitsKwh": 21480, "tariffInrPerKwh": 8.15,
            "energyChargesInr": 175062, "taxInr": 8753.10, "amountInr": 183815.10}),
    _ebill("uppcl-2026-05.pdf", "UPPCL",
           ["UTTAR PRADESH POWER CORPORATION LTD (UPPCL)", "ELECTRICITY BILL - HV-2 INDUSTRIAL", "Sample layout - not issued by UPPCL."],
           [("Account No.", "4471209931"), ("Meter No.", "UP7GX01182"), ("Bill No.", "UP260512-7781"), ("Bill Date", "12/06/2026"),
            ("Period From", "11/05/2026"), ("Period To", "10/06/2026"), ("Total Units (kWh)", "36,905"), ("kVAh Consumed", "38,850"),
            ("Maximum Demand (kVA)", "96"), ("Power Factor", "0.95"), ("Green Energy Units (kWh)", "5,000"), ("Tariff (Rs./kWh)", "7.60"),
            ("Energy Charges (Rs.)", "2,80,478.00"), ("Electricity Duty (Rs.)", "14,023.90"), ("Total Payable (Rs.)", "2,94,501.90")],
           {"consumerNo": "4471209931", "meterNo": "UP7GX01182", "billNo": "UP260512-7781", "billDate": "2026-06-12",
            "periodStart": "2026-05-11", "periodEnd": "2026-06-10", "unitsKwh": 36905, "kvah": 38850, "maxDemandKva": 96, "powerFactor": 0.95,
            "greenTariffKwh": 5000, "tariffInrPerKwh": 7.60, "energyChargesInr": 280478, "taxInr": 14023.90, "amountInr": 294501.90}, style="inline"),
    _ebill("dhbvn-2026-05.pdf", "DHBVN",
           ["DAKSHIN HARYANA BIJLI VITRAN NIGAM (DHBVN)", "ELECTRICITY BILL - NDS / INDUSTRIAL", "Sample layout - not issued by DHBVN."],
           [[("Account No.", "DH-77310942"), ("Meter Number", "HR4471093")],
            [("Bill No.", "DHB/2605/44812"), ("Bill Date", "04.06.2026")],
            ("Billing Period", "01.05.2026 - 31.05.2026"), ("Sanctioned Load (kVA)", "90"), ("Net Units (kWh)", "27,640"),
            ("kVAh Consumed", "29,100"), ("Recorded MD (kVA)", "74"), ("Avg. PF", "0.95"), ("Tariff (Rs./kWh)", "7.35"),
            ("Energy Charges (Rs.)", "2,03,154.00"), ("Electricity Duty (Rs.)", "2,764.00"), ("Net Amount Payable (Rs.)", "2,05,918.00")],
           {"consumerNo": "DH-77310942", "meterNo": "HR4471093", "billNo": "DHB/2605/44812", "billDate": "2026-06-04",
            "periodStart": "2026-05-01", "periodEnd": "2026-05-31", "sanctionedDemandKva": 90, "unitsKwh": 27640, "kvah": 29100,
            "maxDemandKva": 74, "powerFactor": 0.95, "tariffInrPerKwh": 7.35, "energyChargesInr": 203154, "taxInr": 2764,
            "amountInr": 205918}),
    Bill("solar-open-access-2026-05.pdf", "OPEN_ACCESS_INVOICE", "SAMPLE SOLAR DEVELOPER PVT LTD",
         ["SAMPLE SOLAR DEVELOPER PVT LTD", "OPEN ACCESS SOLAR ENERGY SUPPLY INVOICE"],
         [("Invoice No.", "SSD/OA/2605/118"), ("Invoice Date", "07-06-2026"), ("Consumer No.", "OA-KA-55102"),
          ("Supply Period", "01-05-2026 to 31-05-2026"), ("Energy Delivered (kWh)", "1,12,400"), ("Tariff (Rs./kWh)", "4.10"),
          ("Energy Charges (Rs.)", "4,60,840.00"), ("Total Invoice Amount (Rs.)", "4,60,840.00")],
         {"invoiceNo": "SSD/OA/2605/118", "invoiceDate": "2026-06-07", "consumerNo": "OA-KA-55102", "periodStart": "2026-05-01",
          "periodEnd": "2026-05-31", "unitsKwh": 112400, "tariffInrPerKwh": 4.10, "energyChargesInr": 460840, "amountInr": 460840}),
    Bill("diesel-hsd-2026-05.pdf", "DIESEL_INVOICE", "SAMPLE HSD SUPPLIERS",
         ["SAMPLE HSD SUPPLIERS", "TAX INVOICE - HIGH SPEED DIESEL"],
         [("Invoice No.", "SHS/26-27/0418"), ("Invoice Date", "14-05-2026"), ("Product", "High Speed Diesel (HSD) BS-VI"),
          ("Quantity (Litres)", "2,000"), ("Rate (Rs./Litre)", "90.12"), ("Total Amount (Rs.)", "1,80,240.00")],
         {"invoiceNo": "SHS/26-27/0418", "invoiceDate": "2026-05-14", "product": "High Speed Diesel (HSD) BS-VI", "quantityL": 2000,
          "rateInrPerL": 90.12, "amountInr": 180240}, style="inline"),
    Bill("dg-logbook-2026-05.pdf", "DG_LOGBOOK", "MONTHLY GENERATOR LOG BOOK",
         ["MONTHLY GENERATOR LOG BOOK", "Summary page"],
         [("DG Set", "DG-2 (500 kVA)"), ("Log Period", "01-05-2026 to 31-05-2026"), ("Opening HMR Reading", "12,418.5"),
          ("Closing HMR Reading", "12,436.0"), ("Total Run Hours", "17.5"), ("Diesel Consumed (L)", "1,240"), ("Units Generated (kWh)", "3,850")],
         {"dgSet": "DG-2 (500 kVA)", "periodStart": "2026-05-01", "periodEnd": "2026-05-31", "openingHours": 12418.5, "closingHours": 12436.0,
          "runHours": 17.5, "dieselConsumedL": 1240, "kwhGenerated": 3850}),
    Bill("lpg-commercial-2026-05.pdf", "LPG_INVOICE", "SAMPLE GAS AGENCIES",
         ["SAMPLE GAS AGENCIES", "TAX INVOICE - LPG (COMMERCIAL)"],
         [("Invoice No.", "SGA/2605/2291"), ("Invoice Date", "22-05-2026"), ("Cylinders Supplied", "12"), ("Cylinder Size (kg)", "19"),
          ("Total Net Weight (kg)", "228"), ("Total Invoice Amount (Rs.)", "22,800.00")],
         {"invoiceNo": "SGA/2605/2291", "invoiceDate": "2026-05-22", "cylinders": 12, "cylinderSizeKg": 19, "quantityKg": 228, "amountInr": 22800}),
    Bill("png-industrial-2026-05.pdf", "PNG_INVOICE", "SAMPLE CITY GAS DISTRIBUTION LTD",
         ["SAMPLE CITY GAS DISTRIBUTION LTD", "PIPED NATURAL GAS - INDUSTRIAL BILL"],
         [("BP No.", "BP-7712045"), ("Bill No.", "CGD-2606-10442"), ("Bill Date", "03-06-2026"), ("Billing Period", "01-05-2026 to 31-05-2026"),
          ("Gas Consumption (SCM)", "18,420"), ("Total Amount Payable (Rs.)", "10,31,520.00")],
         {"consumerNo": "BP-7712045", "billNo": "CGD-2606-10442", "billDate": "2026-06-03", "periodStart": "2026-05-01", "periodEnd": "2026-05-31",
          "volumeScm": 18420, "amountInr": 1031520}),
    Bill("water-tanker-2026-05.pdf", "WATER_TANKER_INVOICE", "SAMPLE WATER SUPPLIERS",
         ["SAMPLE WATER SUPPLIERS", "WATER TANKER SUPPLY INVOICE"],
         [("Invoice No.", "SWS-0526-77"), ("Invoice Date", "31-05-2026"), ("Supply Period", "01-05-2026 to 31-05-2026"), ("No. of Trips", "46"),
          ("Tanker Capacity (kL)", "12"), ("Total Quantity (kL)", "552"), ("Total Amount (Rs.)", "82,800.00")],
         {"invoiceNo": "SWS-0526-77", "invoiceDate": "2026-05-31", "periodStart": "2026-05-01", "periodEnd": "2026-05-31", "trips": 46,
          "tankerCapacityKl": 12, "volumeKl": 552, "amountInr": 82800}, style="inline"),
    Bill("water-municipal-2026-05.pdf", "WATER_BILL", "SAMPLE CITY WATER BOARD",
         ["SAMPLE CITY WATER BOARD", "WATER SUPPLY AND SEWERAGE BILL - NON-DOMESTIC"],
         [("RR No.", "WB-NDS-40917"), ("Bill No.", "WSB-2606-3318"), ("Bill Date", "06 Jun 2026"),
          ("Billing Period", "01 May 2026 to 31 May 2026"), ("Consumption (kL)", "1,284"), ("Total Amount Payable (Rs.)", "1,15,560.00")],
         {"consumerNo": "WB-NDS-40917", "billNo": "WSB-2606-3318", "billDate": "2026-06-06", "periodStart": "2026-05-01", "periodEnd": "2026-05-31",
          "volumeKl": 1284, "amountInr": 115560}),
    Bill("hazardous-form10-2026-05.pdf", "WASTE_MANIFEST", "FORM 10",
         ["FORM 10", "MANIFEST FOR HAZARDOUS AND OTHER WASTE", "[See rule 19(1)]"],
         [("Manifest No.", "KA/HW/2026/00418"), ("Date of Dispatch", "18-05-2026"), ("Waste Description", "ETP sludge (Schedule I, 35.3)"),
          ("Mode of Disposal", "Co-processing in cement kiln"), ("Quantity (MT)", "3.42")],
         {"documentNo": "KA/HW/2026/00418", "documentDate": "2026-05-18", "wasteDescription": "ETP sludge (Schedule I, 35.3)",
          "disposalRoute": "Co-processing in cement kiln", "quantityT": 3.42}),
    Bill("recycler-fabric-2026-05.pdf", "WASTE_MANIFEST", "SAMPLE TEXTILE RECYCLERS",
         ["SAMPLE TEXTILE RECYCLERS", "TAX INVOICE (AUTHORISED RECYCLER)"],
         [("Invoice No.", "STR/2605/0193"), ("Invoice Date", "26-05-2026"), ("Waste Category", "Fabric cuttings (cotton/poly blend)"),
          ("Treatment Method", "Recycling"), ("Net Weight (kg)", "2,460"), ("Total Amount (Rs.)", "29,520.00")],
         {"documentNo": "STR/2605/0193", "documentDate": "2026-05-26", "wasteDescription": "Fabric cuttings (cotton/poly blend)",
          "disposalRoute": "Recycling", "quantityKg": 2460, "amountInr": 29520}, style="inline"),
    Bill("refrigerant-topup-2026-05.pdf", "REFRIGERANT_INVOICE", "SAMPLE HVAC SERVICES",
         ["SAMPLE HVAC SERVICES", "TAX INVOICE - GAS CHARGING / TOP-UP OF REFRIGERANT"],
         [("Invoice No.", "SHV/26/0877"), ("Invoice Date", "09-05-2026"), ("Refrigerant Type", "R-410A"),
          ("Equipment Serviced", "VRF outdoor unit ODU-3, cutting floor"), ("Quantity (kg)", "6.5"), ("Total Amount (Rs.)", "14,632.00")],
         {"invoiceNo": "SHV/26/0877", "invoiceDate": "2026-05-09", "refrigerant": "R-410A", "equipment": "VRF outdoor unit ODU-3, cutting floor",
          "quantityKg": 6.5, "amountInr": 14632}),
    Bill("fuel-card-2026-05.pdf", "FUEL_CARD", "SAMPLE FLEET FUEL CARD",
         ["SAMPLE FLEET FUEL CARD", "MONTHLY FUEL CARD STATEMENT"],
         [("Statement No.", "FC-2605-33012"), ("Statement Period", "01-05-2026 to 31-05-2026"), ("Card No.", "XXXX XXXX XXXX 4417"),
          ("Vehicle Registration", "KA 01 AB 1234"), ("Total Quantity (Litres)", "418.6"), ("Total Amount (Rs.)", "39,560.00")],
         {"statementNo": "FC-2605-33012", "periodStart": "2026-05-01", "periodEnd": "2026-05-31", "cardNo": "XXXX XXXX XXXX 4417",
          "vehicleNo": "KA 01 AB 1234", "quantityL": 418.6, "amountInr": 39560}),
    Bill("irec-redemption-2026-q1.pdf", "REC_STATEMENT", "SAMPLE I-REC REDEMPTION STATEMENT",
         ["SAMPLE I-REC REDEMPTION STATEMENT", "Renewable energy certificates redeemed for the beneficiary"],
         [("Redemption ID", "IREC-RS-2026-000731"), ("Registry", "I-REC Standard (sample registry)"), ("Vintage From", "01-04-2026"),
          ("Vintage To", "30-06-2026"), ("Quantity (MWh)", "950"), ("Technology", "Solar PV")],
         {"certificateId": "IREC-RS-2026-000731", "registry": "I-REC Standard (sample registry)", "periodStart": "2026-04-01",
          "periodEnd": "2026-06-30", "quantityMwh": 950, "technology": "Solar PV"}, style="inline"),
]
BY_FILE = {b.file: b for b in BILLS}
FIXED = datetime(2026, 6, 1, tzinfo=timezone.utc)


def render(b: Bill) -> bytes:
    pdf = FPDF(format="A4")
    pdf.set_creation_date(FIXED)
    pdf.set_producer("ESG portal test fixtures")
    pdf.set_auto_page_break(True, 15)
    pdf.add_page()
    pdf.set_font("Helvetica", "B", 8)
    pdf.set_text_color(150, 30, 30)
    pdf.cell(0, 5, BANNER, new_x="LMARGIN", new_y="NEXT")
    pdf.set_text_color(0, 0, 0)
    pdf.ln(2)
    for i, line in enumerate(b.header):
        pdf.set_font("Helvetica", "B" if i == 0 else "", 13 if i == 0 else 10)
        pdf.cell(0, 7 if i == 0 else 6, line, new_x="LMARGIN", new_y="NEXT")
    pdf.ln(3)
    pdf.set_draw_color(180, 180, 180)
    pdf.set_font("Helvetica", "", 10)
    for row in b.rows:
        pairs = row if isinstance(row, list) else [row]
        if b.style == "inline":
            for cap, val in pairs:
                pdf.cell(0, 7, f"{cap}: {val}", new_x="LMARGIN", new_y="NEXT")
            continue
        width = 180 / len(pairs)
        for k, (cap, val) in enumerate(pairs):
            last = k == len(pairs) - 1
            pdf.cell(width * 0.55, 7, cap, border="B")
            pdf.cell(width * 0.45, 7, val, border="B", new_x="LMARGIN" if last else "RIGHT", new_y="NEXT" if last else "TOP")
    if b.tod:
        pdf.ln(4)
        pdf.set_font("Helvetica", "B", 10)
        pdf.cell(0, 7, "Time-of-day consumption", new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("Helvetica", "", 10)
        for slot, kwh in b.tod:
            pdf.cell(99, 6, slot)
            pdf.cell(81, 6, f"{kwh} kWh", new_x="LMARGIN", new_y="NEXT")
    for line in b.extra:
        pdf.cell(0, 6, line, new_x="LMARGIN", new_y="NEXT")
    pdf.ln(6)
    pdf.set_font("Helvetica", "I", 8)
    pdf.multi_cell(0, 4, "This page was produced by the ESG portal test suite. It is not a bill, invoice or certificate and was not issued by "
                         "any company named on it.")
    return bytes(pdf.output())


def truth(b: Bill) -> dict:
    return {"file": b.file, "docType": b.doc_type, "issuer": b.issuer, "fields": b.truth,
            "tod": b.tod_truth, "siteSlot": b.site_slot}
