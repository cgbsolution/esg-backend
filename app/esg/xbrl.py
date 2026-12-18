"""BRSR XBRL instance writer.

Produces an XBRL 2.1 instance document for one FY (+ prior years as
comparatives) from the calculated results mapped to BRSR disclosures.

Taxonomy
--------
The official SEBI BRSR taxonomy is published by the exchanges and is not
bundled here. A company loads it in Settings: the taxonomy entry point
(EsgTenantSetting.xbrlEntryPoint) points the schemaRef at it, and the element map
(EsgTenantSetting.settingsJson["xbrlMap"]: namespace, prefix and result code ->
element name) names the element for each figure. A deployment can supply both for
every company instead (``ESG_BRSR_TAXONOMY_ENTRY``, ``ESG_BRSR_TAXONOMY_ELEMENT_MAP``,
``ESG_BRSR_TAXONOMY_NS``, ``ESG_BRSR_TAXONOMY_PREFIX``); the company's own win.
Both are needed before the instance uses the official taxonomy. Without them the
writer emits a self-describing schema (``brsr-portal.xsd``) generated from the
disclosure catalogue so the instance is still schema-valid and can be checked with
an XBRL processor (Arelle). The taxonomy version actually used is recorded on every
export. No screen names a server setting.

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

PORTAL_NS = "http://esg-portal.local/xbrl/brsr-portal/2026-11"
PORTAL_PREFIX = "esgbrsr"
PORTAL_SCHEMA = "brsr-portal.xsd"
PORTAL_TAXONOMY_VERSION = "Portal BRSR schema 2026-11 (generated from the disclosure catalogue; not the SEBI taxonomy)"
# Earlier names, kept for migrations and exports made before the rename.
DEMO_TAXONOMY_VERSION = PORTAL_TAXONOMY_VERSION
# The label earlier exports stored; migration 0105 rewrites it.
LEGACY_TAXONOMY_VERSION = "ESG Portal BRSR demo schema 2026-11 (catalogue-generated; not the SEBI taxonomy)"

_UNIT_OF = {
    "tCO2e": "tCO2e", "GJ": "GJ", "kL": "kL", "t": "tonne", "%": "pure", "count": "pure", "INR": "INR", "h": "hour",
    "per mn h": "pure", "days": "pure", "pcs": "pure",
}


def element_name(result_code: str) -> str:
    parts = re.split(r"[_\.]", result_code.lower())
    return "".join(p.capitalize() for p in parts if p)


# An element or prefix name: an XML NCName without dots, which taxonomy element names never use.
NCNAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_\-]*$")


def company_map(settings_json: dict | None) -> dict | None:
    """The element map the company loaded in Settings, or None."""
    m = (settings_json or {}).get("xbrlMap")
    return m if m and m.get("elements") else None


def _element_map(company: dict | None = None) -> dict[str, str]:
    if company and company.get("elements"):
        return dict(company["elements"])
    path = os.environ.get("ESG_BRSR_TAXONOMY_ELEMENT_MAP")
    if path and os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    return {}


def _map_source(company: dict | None) -> str | None:
    if company and company.get("elements"):
        return "company"
    return "server" if _element_map() else None


def entry_point(setting: str | None) -> tuple[str | None, str | None]:
    """The taxonomy entry point the export points at, and where it came from: the company's
    setting first, then the one set for the whole portal."""
    if setting and setting.strip():
        return setting.strip(), "company"
    env = os.environ.get("ESG_BRSR_TAXONOMY_ENTRY")
    return (env, "server") if env else (None, None)


def taxonomy_version(entry: str | None = None, company: dict | None = None) -> str:
    named = (company or {}).get("taxonomyVersion") or os.environ.get("ESG_BRSR_TAXONOMY_VERSION")
    return named or (f"Official taxonomy at {entry}" if entry else PORTAL_TAXONOMY_VERSION)


_WHERE = {"company": "company setting", "server": "set for this portal"}


def readiness(*, setting: str | None, cin: str | None, fy_locked: bool, result_codes: set[str], company: dict | None = None) -> dict:
    """What stands between the next XBRL export and a filing: the year locked, the CIN, the
    taxonomy entry point and an element for every figure the export carries."""
    entry, source = entry_point(setting)
    emap = _element_map(company)
    msource = _map_source(company)
    official = bool(entry and emap)
    unmapped = sorted(c for c in result_codes if c not in emap) if emap else []
    checks = [
        {"key": "locked", "ok": fy_locked, "label": "Reporting year locked",
         "detail": "Every month is locked." if fy_locked else "Some months are still open; figures can change until all twelve are locked."},
        {"key": "cin", "ok": bool(cin), "label": "Company CIN",
         "detail": cin or "Not set. Add the CIN in Settings; the instance identifies the company by it."},
        {"key": "entry", "ok": bool(entry), "label": "Taxonomy entry point",
         "detail": (f"{entry} ({_WHERE[source]})" if entry
                    else "Not set. Add the SEBI BRSR taxonomy entry point in Settings.")},
        {"key": "map", "ok": bool(emap) and not unmapped, "label": "Element map",
         "detail": (f"Every figure in the export has a taxonomy element ({len(emap)} mapped, {_WHERE[msource]})." if emap and not unmapped
                    else f"{len(unmapped)} figure{'s' if len(unmapped) != 1 else ''} in the export {'have' if len(unmapped) != 1 else 'has'} no taxonomy element and would be left out."
                    if emap else "Not loaded yet. In Settings, load the element map that names the SEBI BRSR taxonomy element for each "
                                 "figure; the template there lists every figure the export carries."),
         "unmapped": unmapped[:50]},
    ]
    return {"ready": all(c["ok"] for c in checks), "official": official, "entryPoint": entry, "entrySource": source,
            "elementsMapped": len(emap), "mapSource": msource,
            "nextVersion": taxonomy_version(entry, company) if official else PORTAL_TAXONOMY_VERSION, "checks": checks}


def build_schema(result_codes: list[str]) -> str:
    els = "\n".join(
        f'  <xs:element name="{element_name(c)}" id="{PORTAL_PREFIX}_{element_name(c)}" type="xbrli:decimalItemType" '
        f'substitutionGroup="xbrli:item" xbrli:periodType="duration" nillable="true"/>'
        for c in sorted(set(result_codes))
    )
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema" xmlns:xbrli="http://www.xbrl.org/2003/instance"
  xmlns:link="http://www.xbrl.org/2003/linkbase" xmlns:xlink="http://www.w3.org/1999/xlink"
  xmlns:{PORTAL_PREFIX}="{PORTAL_NS}" targetNamespace="{PORTAL_NS}" elementFormDefault="qualified" attributeFormDefault="unqualified">
  <xs:import namespace="http://www.xbrl.org/2003/instance" schemaLocation="http://www.xbrl.org/2003/xbrl-instance-2003-12-31.xsd"/>
{els}
</xs:schema>
"""


def build_instance(*, cin: str, company: str, fys: list[str], facts: list[dict], entry_setting: str | None = None,
                   element_map: dict | None = None) -> tuple[str, str, str]:
    """facts: [{resultCode, fy, value, unit}] (None values are emitted nil). ``element_map`` is the
    company's own (company_map), which wins over one set for the whole portal.

    Returns (instance_xml, schema_xsd, taxonomy_version)."""
    emap = _element_map(element_map)
    entry, _source = entry_point(entry_setting)
    use_official = bool(entry and emap)
    if use_official and element_map and element_map.get("elements"):
        ns, prefix = element_map["namespace"], element_map["prefix"]
    elif use_official:
        ns, prefix = os.environ.get("ESG_BRSR_TAXONOMY_NS", PORTAL_NS), os.environ.get("ESG_BRSR_TAXONOMY_PREFIX", PORTAL_PREFIX)
    else:
        ns, prefix = PORTAL_NS, PORTAL_PREFIX
    schema_ref = entry if use_official else PORTAL_SCHEMA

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
<!-- BRSR XBRL instance — {escape(company)} — generated by the ESG Portal. Taxonomy: {escape(taxonomy_version(entry, element_map) if use_official else PORTAL_TAXONOMY_VERSION)} -->
<xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance" xmlns:link="http://www.xbrl.org/2003/linkbase"
  xmlns:xlink="http://www.w3.org/1999/xlink" xmlns:iso4217="http://www.xbrl.org/2003/iso4217"
  xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xmlns:{prefix}="{ns}">
  <link:schemaRef xlink:type="simple" xlink:href="{escape(schema_ref)}"/>
{chr(10).join(contexts)}
{chr(10).join(unit_xml)}
{chr(10).join(fact_xml)}
</xbrli:xbrl>
"""
    return xml, build_schema([f["resultCode"] for f in facts]), (taxonomy_version(entry, element_map) if use_official else PORTAL_TAXONOMY_VERSION)
