"""BRSR XBRL instance writer.

Produces an XBRL 2.1 instance document for one FY (+ prior years as
comparatives) from the calculated results mapped to BRSR disclosures.

Taxonomy
--------
The official SEBI BRSR taxonomy is published by the exchanges and is not
bundled here. ``ESG_BRSR_TAXONOMY_ENTRY`` (env) points the schemaRef at it
once supplied, and ``ESG_BRSR_TAXONOMY_ELEMENT_MAP`` (JSON file) maps result
codes to its element names. Without them the writer emits a self-describing
schema (``esg-brsr-demo.xsd``) generated from the disclosure catalogue so the
instance is still schema-valid and can be checked with an XBRL processor
(Arelle). The taxonomy version actually used is recorded on every export.

Validation
----------
``scripts/validate_esg_xbrl.py`` downloads the instance + schema from the
live API and runs Arelle (separate venv, ``.esg-local/arelle-venv``) with
``--validate --internetConnectivity offline``; the xbrl.org standard schemas
the generated xsd imports resolve from Arelle's bundled cache, so no network
is needed. Output: ``.esg-local/evidence/xbrl-validation.txt``.
"""

from __future__ import annotations

import json
import os
import re
from datetime import date
from xml.sax.saxutils import escape

DEMO_NS = "http://esg-portal.local/xbrl/esg-brsr-demo/2026-11"
DEMO_PREFIX = "esgbrsr"
DEMO_TAXONOMY_VERSION = "ESG Portal BRSR demo schema 2026-11 (catalogue-generated; not the SEBI taxonomy)"

_UNIT_OF = {
    "tCO2e": "tCO2e", "GJ": "GJ", "kL": "kL", "t": "tonne", "%": "pure", "count": "pure", "INR": "INR", "h": "hour",
    "per mn h": "pure", "days": "pure", "pcs": "pure",
}


def element_name(result_code: str) -> str:
    parts = re.split(r"[_\.]", result_code.lower())
    return "".join(p.capitalize() for p in parts if p)


def _element_map() -> dict[str, str]:
    path = os.environ.get("ESG_BRSR_TAXONOMY_ELEMENT_MAP")
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    return {}


def taxonomy_version() -> str:
    return os.environ.get("ESG_BRSR_TAXONOMY_VERSION") or DEMO_TAXONOMY_VERSION


def build_schema(result_codes: list[str]) -> str:
    els = "\n".join(
        f'  <xs:element name="{element_name(c)}" id="{DEMO_PREFIX}_{element_name(c)}" type="xbrli:decimalItemType" '
        f'substitutionGroup="xbrli:item" xbrli:periodType="duration" nillable="true"/>'
        for c in sorted(set(result_codes))
    )
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema" xmlns:xbrli="http://www.xbrl.org/2003/instance"
  xmlns:link="http://www.xbrl.org/2003/linkbase" xmlns:xlink="http://www.w3.org/1999/xlink"
  xmlns:{DEMO_PREFIX}="{DEMO_NS}" targetNamespace="{DEMO_NS}" elementFormDefault="qualified" attributeFormDefault="unqualified">
  <xs:import namespace="http://www.xbrl.org/2003/instance" schemaLocation="http://www.xbrl.org/2003/xbrl-instance-2003-12-31.xsd"/>
{els}
</xs:schema>
"""


def build_instance(*, cin: str, company: str, fys: list[str], facts: list[dict]) -> tuple[str, str, str]:
    """facts: [{resultCode, fy, value, unit}] (None values are emitted nil).

    Returns (instance_xml, schema_xsd, taxonomy_version)."""
    emap = _element_map()
    entry = os.environ.get("ESG_BRSR_TAXONOMY_ENTRY")
    use_official = bool(entry and emap)
    ns, prefix = (os.environ.get("ESG_BRSR_TAXONOMY_NS", DEMO_NS), os.environ.get("ESG_BRSR_TAXONOMY_PREFIX", DEMO_PREFIX)) if use_official else (DEMO_NS, DEMO_PREFIX)
    schema_ref = entry if use_official else "esg-brsr-demo.xsd"

    def ctx_id(fy: str) -> str:
        return "D" + fy.replace(" ", "").replace("-", "_")

    contexts = []
    for fy in fys:
        y = int(fy.split()[1][:4])
        contexts.append(f"""  <xbrli:context id="{ctx_id(fy)}">
    <xbrli:entity><xbrli:identifier scheme="http://www.mca.gov.in/CIN">{escape(cin)}</xbrli:identifier></xbrli:entity>
    <xbrli:period><xbrli:startDate>{date(y, 4, 1).isoformat()}</xbrli:startDate><xbrli:endDate>{date(y + 1, 3, 31).isoformat()}</xbrli:endDate></xbrli:period>
  </xbrli:context>""")
    units_used = sorted({_UNIT_OF.get(f["unit"], "pure") for f in facts})
    unit_xml = []
    for u in units_used:
        if u == "INR":
            unit_xml.append('  <xbrli:unit id="INR"><xbrli:measure>iso4217:INR</xbrli:measure></xbrli:unit>')
        elif u == "pure":
            unit_xml.append('  <xbrli:unit id="pure"><xbrli:measure>xbrli:pure</xbrli:measure></xbrli:unit>')
        else:
            unit_xml.append(f'  <xbrli:unit id="{u}"><xbrli:measure>{prefix}:{u}</xbrli:measure></xbrli:unit>')
    fact_xml = []
    for f in sorted(facts, key=lambda x: (x["resultCode"], x["fy"])):
        el = emap.get(f["resultCode"]) if use_official else element_name(f["resultCode"])
        if not el:
            continue
        u = _UNIT_OF.get(f["unit"], "pure")
        if f["value"] is None:
            fact_xml.append(f'  <{prefix}:{el} contextRef="{ctx_id(f["fy"])}" unitRef="{u}" xsi:nil="true"/>')
        else:
            fact_xml.append(f'  <{prefix}:{el} contextRef="{ctx_id(f["fy"])}" unitRef="{u}" decimals="INF">{f["value"]!r}</{prefix}:{el}>')
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<!-- BRSR XBRL instance — {escape(company)} — generated by the ESG Portal. Taxonomy: {escape(taxonomy_version() if use_official else DEMO_TAXONOMY_VERSION)} -->
<xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance" xmlns:link="http://www.xbrl.org/2003/linkbase"
  xmlns:xlink="http://www.w3.org/1999/xlink" xmlns:iso4217="http://www.xbrl.org/2003/iso4217"
  xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xmlns:{prefix}="{ns}">
  <link:schemaRef xlink:type="simple" xlink:href="{escape(schema_ref)}"/>
{chr(10).join(contexts)}
{chr(10).join(unit_xml)}
{chr(10).join(fact_xml)}
</xbrli:xbrl>
"""
    return xml, build_schema([f["resultCode"] for f in facts]), (taxonomy_version() if use_official else DEMO_TAXONOMY_VERSION)
