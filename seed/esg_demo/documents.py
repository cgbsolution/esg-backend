"""Bills and invoices of the sample company: one per billed value, as the site would have filed it.

Every issuer is fictional and every page says, in its footer, that it is a sample for a fictional
company. The captions are the ones Indian bills use, so the portal's own reader reads these PDFs the
same way it reads a real e-bill. Deterministic: the same inputs give the same bytes.
"""

from __future__ import annotations

import hashlib
import random
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

from fpdf import FPDF

FOOTER = "Sample document for a fictional company. Not issued by any real supplier."

# Fictional issuers by state: (electricity, water board, city gas)
ISSUERS = {
    "Karnataka": ("SOUTHERN PLATEAU POWER DISTRIBUTION COMPANY LIMITED", "TOWN MUNICIPAL COUNCIL - WATER SUPPLY SECTION",
                  "DECCAN CITY GAS DISTRIBUTION LIMITED"),
    "Tamil Nadu": ("COROMANDEL POWER DISTRIBUTION CORPORATION LIMITED", "TOWN PANCHAYAT - WATER SUPPLY AND DRAINAGE",
                   "COROMANDEL CITY GAS LIMITED"),
}
DIESEL_DEALER = "SRI VENKATESHWARA FUELS (DEALER, HSD)"
LPG_AGENCY = "ANNAPOORNA GAS AGENCIES"
TANKER = "GANGA WATER TANKER SERVICES"
FO_SUPPLIER = "COASTAL PETRO PRODUCTS"
SOLAR_DEVELOPER = "SUNFIELD RENEWABLES PRIVATE LIMITED"


def site_accounts(code: str, site_type: str, state: str) -> tuple[dict[str, str], str]:
    """The account numbers printed on a site's bills and its electricity meter's serial number, fixed by the site code,
    so the bills (seed.esg_demo.generate) and the site's registered meters (seed.gap.intake) agree."""
    r = random.Random(int(hashlib.sha256(code.encode()).hexdigest()[:12], 16))
    accounts = {"ELEC": f"{'HT' if site_type == 'MANUFACTURING' else 'LT'}-{r.randint(10, 99)}{r.randint(1000, 9999)}",
                "WATER": f"WS-{r.randint(10000, 99999)}", "GAS": f"BP-{r.randint(1000000, 9999999)}",
                "OA": f"OA-{state[:2].upper()}-{r.randint(10000, 99999)}"}
    return accounts, f"MTR{r.randint(1000000, 9999999)}"


def electricity_issuer(state: str) -> str:
    return ISSUERS.get(state, ISSUERS["Karnataka"])[0]


def inr(v: float, dp: int = 0) -> str:
    """Indian digit grouping: 3,34,082 and 26,57,304.00."""
    neg, v = v < 0, abs(v)
    whole, frac = f"{v:.{dp}f}".split(".") if dp else (f"{v:.0f}", "")
    head, tail = whole[:-3], whole[-3:]
    groups = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    if head:
        groups.insert(0, head)
    out = ",".join(groups + [tail]) if groups else tail
    return ("-" if neg else "") + out + (f".{frac}" if dp else "")


def _d(d: date) -> str:
    return d.strftime("%d-%m-%Y")


def month_end(m: date) -> date:
    return (date(m.year + (m.month == 12), m.month % 12 + 1, 1)) - timedelta(days=1)


@dataclass
class Doc:
    name: str  # file name as uploaded
    title: str  # what the portal shows as the document's title
    content: bytes
    ref: str  # bill / invoice number
    account: str | None


def _pdf(header: list[str], rows: list[tuple[str, str]], made: date, extra: list[str] | None = None) -> bytes:
    pdf = FPDF(format="A4")
    pdf.set_creation_date(datetime(made.year, made.month, made.day, tzinfo=timezone.utc))
    pdf.set_producer("Issuer billing system")
    pdf.set_auto_page_break(True, 15)
    pdf.add_page()
    for i, line in enumerate(header):
        pdf.set_font("Helvetica", "B" if i == 0 else "", 13 if i == 0 else 10)
        pdf.cell(0, 7 if i == 0 else 6, line, new_x="LMARGIN", new_y="NEXT")
    pdf.ln(3)
    pdf.set_draw_color(180, 180, 180)
    pdf.set_font("Helvetica", "", 10)
    for cap, val in rows:
        pdf.cell(99, 7, cap, border="B")
        pdf.cell(81, 7, val, border="B", new_x="LMARGIN", new_y="NEXT")
    for line in extra or []:
        pdf.cell(0, 6, line, new_x="LMARGIN", new_y="NEXT")
    pdf.ln(8)
    pdf.set_font("Helvetica", "I", 7)
    pdf.set_text_color(110, 110, 110)
    pdf.multi_cell(0, 3.5, FOOTER)
    return bytes(pdf.output())


def electricity(state: str, company: str, site: str, account: str, meter: str, m: date, kwh: float, seq: int) -> Doc:
    issuer = ISSUERS.get(state, ISSUERS["Karnataka"])[0]
    end, bill_date = month_end(m), month_end(m) + timedelta(days=5)
    tariff, kvah = 8.35, round(kwh * 1.052)
    md = max(round(kwh / 640), 40)
    energy = round(kwh * tariff, 2)
    demand = round(md * 350.0, 2)
    tax = round(energy * 0.09, 2)
    ref = f"HT{m:%y%m}-{seq:06d}"
    rows = [("Consumer No.", account), ("Meter Sl. No.", meter), ("Bill No.", ref), ("Bill Date", _d(bill_date)),
            ("Billing Period", f"{_d(m)} to {_d(end)}"), ("Consumer Name", company), ("Premises", site),
            ("Sanctioned Demand (kVA)", inr(max(md * 1.25, 60))), ("Units Consumed (kWh)", inr(kwh)), ("kVAh Consumed", inr(kvah)),
            ("Recorded MD (kVA)", inr(md)), ("Average Power Factor", "0.95"), ("Energy Tariff (Rs./kWh)", f"{tariff:.2f}"),
            ("Energy Charges (Rs.)", inr(energy, 2)), ("Demand Charges (Rs.)", inr(demand, 2)), ("Electricity Tax (Rs.)", inr(tax, 2)),
            ("Net Amount Payable (Rs.)", inr(energy + demand + tax, 2))]
    return Doc(f"electricity-bill-{account}-{m:%Y-%m}.pdf", f"Electricity bill {m:%b %Y}", _pdf([issuer, "HT ELECTRICITY BILL"], rows, bill_date),
               ref, account)


def open_access(company: str, account: str, m: date, kwh: float, seq: int) -> Doc:
    end = month_end(m)
    ref = f"SFR/OA/{m:%y%m}/{seq:04d}"
    amt = round(kwh * 4.10, 2)
    rows = [("Invoice No.", ref), ("Invoice Date", _d(end + timedelta(days=7))), ("Consumer No.", account), ("Buyer", company),
            ("Supply Period", f"{_d(m)} to {_d(end)}"), ("Energy Delivered (kWh)", inr(kwh)), ("Tariff (Rs./kWh)", "4.10"),
            ("Energy Charges (Rs.)", inr(amt, 2)), ("Total Invoice Amount (Rs.)", inr(amt, 2))]
    return Doc(f"solar-open-access-{account}-{m:%Y-%m}.pdf", f"Solar open-access invoice {m:%b %Y}",
               _pdf([SOLAR_DEVELOPER, "OPEN ACCESS SOLAR ENERGY SUPPLY INVOICE"], rows, end + timedelta(days=7)), ref, account)


def diesel(company: str, site: str, m: date, litres: float, seq: int) -> Doc:
    d = date(m.year, m.month, min(12 + seq % 9, 28))
    ref = f"SVF/{m:%y%m}/{seq:04d}"
    amt = round(litres * 90.12, 2)
    rows = [("Invoice No.", ref), ("Invoice Date", _d(d)), ("Buyer", f"{company}, {site}"), ("Product", "High Speed Diesel (HSD) BS-VI"),
            ("Quantity (Litres)", inr(litres)), ("Rate (Rs./Litre)", "90.12"), ("Total Amount (Rs.)", inr(amt, 2))]
    return Doc(f"diesel-invoice-{ref.replace('/', '-')}.pdf", f"Diesel invoice {m:%b %Y}", _pdf([DIESEL_DEALER, "TAX INVOICE - HIGH SPEED DIESEL"], rows, d),
               ref, None)


def lpg(company: str, site: str, m: date, kg: float, seq: int) -> Doc:
    d = date(m.year, m.month, min(18 + seq % 7, 28))
    cyl = max(1, round(kg / 19))
    ref = f"AGA/{m:%y%m}/{seq:04d}"
    amt = round(kg * 100.0, 2)
    rows = [("Invoice No.", ref), ("Invoice Date", _d(d)), ("Buyer", f"{company}, {site}"), ("Cylinders Supplied", str(cyl)),
            ("Cylinder Size (kg)", "19"), ("Total Net Weight (kg)", inr(kg)), ("Total Invoice Amount (Rs.)", inr(amt, 2))]
    return Doc(f"lpg-invoice-{ref.replace('/', '-')}.pdf", f"LPG invoice {m:%b %Y}", _pdf([LPG_AGENCY, "TAX INVOICE - LPG (COMMERCIAL)"], rows, d), ref, None)


def png(state: str, company: str, account: str, m: date, scm: float, seq: int) -> Doc:
    issuer = ISSUERS.get(state, ISSUERS["Karnataka"])[2]
    end = month_end(m)
    ref = f"CGD-{m:%y%m}-{seq:05d}"
    amt = round(scm * 56.0, 2)
    rows = [("BP No.", account), ("Bill No.", ref), ("Bill Date", _d(end + timedelta(days=3))), ("Customer", company),
            ("Billing Period", f"{_d(m)} to {_d(end)}"), ("Gas Consumption (SCM)", inr(scm)), ("Total Amount Payable (Rs.)", inr(amt, 2))]
    return Doc(f"png-bill-{account}-{m:%Y-%m}.pdf", f"Piped gas bill {m:%b %Y}",
               _pdf([issuer, "PIPED NATURAL GAS - INDUSTRIAL BILL"], rows, end + timedelta(days=3)), ref, account)


def furnace_oil(company: str, site: str, m: date, litres: float, seq: int) -> Doc:
    d = date(m.year, m.month, min(8 + seq % 11, 28))
    ref = f"CPP/{m:%y%m}/{seq:04d}"
    amt = round(litres * 61.5, 2)
    rows = [("Invoice No.", ref), ("Invoice Date", _d(d)), ("Buyer", f"{company}, {site}"), ("Product", "Furnace Oil (FO 180 cSt)"),
            ("Quantity (Litres)", inr(litres)), ("Rate (Rs./Litre)", "61.50"), ("Total Amount (Rs.)", inr(amt, 2))]
    return Doc(f"furnace-oil-invoice-{ref.replace('/', '-')}.pdf", f"Furnace oil invoice {m:%b %Y}",
               _pdf([FO_SUPPLIER, "TAX INVOICE - FURNACE OIL"], rows, d), ref, None)


def water(state: str, company: str, account: str, m: date, kl: float, seq: int) -> Doc:
    issuer = ISSUERS.get(state, ISSUERS["Karnataka"])[1]
    end = month_end(m)
    ref = f"WSB-{m:%y%m}-{seq:04d}"
    amt = round(kl * 90.0, 2)
    rows = [("RR No.", account), ("Bill No.", ref), ("Bill Date", _d(end + timedelta(days=6))), ("Consumer", company),
            ("Billing Period", f"{_d(m)} to {_d(end)}"), ("Consumption (kL)", inr(kl)), ("Total Amount Payable (Rs.)", inr(amt, 2))]
    return Doc(f"water-bill-{account}-{m:%Y-%m}.pdf", f"Water bill {m:%b %Y}",
               _pdf([issuer, "WATER SUPPLY AND SEWERAGE BILL - NON-DOMESTIC"], rows, end + timedelta(days=6)), ref, account)


def tanker(company: str, site: str, m: date, kl: float, seq: int) -> Doc:
    end = month_end(m)
    trips = max(1, round(kl / 12))
    ref = f"GWT-{m:%y%m}-{seq:03d}"
    amt = round(kl * 150.0, 2)
    rows = [("Invoice No.", ref), ("Invoice Date", _d(end)), ("Buyer", f"{company}, {site}"), ("Supply Period", f"{_d(m)} to {_d(end)}"),
            ("No. of Trips", str(trips)), ("Tanker Capacity (kL)", "12"), ("Total Quantity (kL)", inr(kl)), ("Total Amount (Rs.)", inr(amt, 2))]
    return Doc(f"water-tanker-invoice-{ref}.pdf", f"Water tanker invoice {m:%b %Y}", _pdf([TANKER, "WATER TANKER SUPPLY INVOICE"], rows, end), ref, None)


def for_metric(metric: str, *, state: str, company: str, site: str, accounts: dict[str, str], meter: str, m: date, value: float,
               seq: int) -> Doc | None:
    """The document behind one billed value, or None when the metric has no bill."""
    if metric == "ELEC_GRID_KWH":
        return electricity(state, company, site, accounts["ELEC"], meter, m, value, seq)
    if metric == "ELEC_PPA_KWH":
        return open_access(company, accounts["OA"], m, value, seq)
    if metric == "DG_DIESEL_L":
        return diesel(company, site, m, value, seq)
    if metric == "LPG_KG":
        return lpg(company, site, m, value, seq)
    if metric == "PNG_SCM":
        return png(state, company, accounts["GAS"], m, value, seq)
    if metric == "FURNACE_OIL_L":
        return furnace_oil(company, site, m, value, seq)
    if metric == "WATER_MUNICIPAL_KL":
        return water(state, company, accounts["WATER"], m, value, seq)
    if metric == "WATER_TANKER_KL":
        return tanker(company, site, m, value, seq)
    return None
