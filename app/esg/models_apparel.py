"""Apparel standards (WS4): Higg FEM imports and ZDHC chemistry, behind ``ff_apparel``.

Higg data arrives as a file a facility or brand exported from the Higg platform: no API
access is assumed. Each facility row becomes an ``EsgHiggAssessment`` that waits for a
reviewer (``SUBMITTED``) and offers its figures to the supplier's questionnaire
(``EsgSupplierPrefill``). Only an accepted assessment can change a Scope 3 figure.

ZDHC: the company uploads the ZDHC MRSL conformance list (or a Gateway export) it maintains;
inventory lines of its sites and of its suppliers are screened against that list and the
MRSL substances. Supplier problems become findings on the supplier, which the questionnaire's
audit-contradiction check reads.
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import JSON, Boolean, Date, DateTime, Float, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.models._base import IdMixin, TenantScoped, TimestampMixin

from .models import _ts

# Assessment states
H_UNMAPPED, H_SUBMITTED, H_ACCEPTED, H_RETURNED, H_SUPERSEDED = "UNMAPPED", "SUBMITTED", "ACCEPTED", "RETURNED", "SUPERSEDED"
SELF_ASSESSED, VERIFIED = "SELF_ASSESSED", "VERIFIED"
# Inventory conformance
C_UNSCREENED, C_CONFORMANT, C_NOT_FOUND, C_NON_CONFORMANT = "UNSCREENED", "CONFORMANT", "NOT_FOUND", "NON_CONFORMANT"


class Provenance:
    """Where a record came from (global rule: provenance on every record)."""

    sourceType: Mapped[str] = mapped_column(String, nullable=False, default="manual")  # manual | higg_import | supplier_portal …
    sourceRef: Mapped[str | None] = mapped_column(String)
    evidenceIds: Mapped[list | None] = mapped_column(JSON)
    ingestedById: Mapped[str | None] = mapped_column(String)
    ingestedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    extractionConfidence: Mapped[float | None] = mapped_column(Float)
    rawPayloadHash: Mapped[str | None] = mapped_column(String)


# ── Higg ────────────────────────────────────────────────────────────────────
class EsgHiggImport(TenantScoped, Base, IdMixin):
    """One uploaded Higg export: what was read, filed and left out."""

    __tablename__ = "EsgHiggImport"
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    fileName: Mapped[str] = mapped_column(String, nullable=False)
    evidenceId: Mapped[str | None] = mapped_column(String)
    sha256: Mapped[str] = mapped_column(String, nullable=False)
    module: Mapped[str] = mapped_column(String, nullable=False, default="FEM")
    columnsJson: Mapped[dict] = mapped_column(JSON, nullable=False)  # the column template the file was read with
    rowsRead: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    filed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    unmapped: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rejected: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    duplicates: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    problemsJson: Mapped[list | None] = mapped_column(JSON)
    uploadedById: Mapped[str] = mapped_column(String, nullable=False)
    createdAt: Mapped[datetime] = _ts()


class EsgHiggFacility(TenantScoped, Base, IdMixin, TimestampMixin):
    """The company's mapping of a Higg facility to a value-chain partner, and the share
    of the facility's output that is made for the company (used to allocate its emissions)."""

    __tablename__ = "EsgHiggFacility"
    __table_args__ = (UniqueConstraint("partition", "higgId", name="uq_esg_higg_facility"),)
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    higgId: Mapped[str] = mapped_column(String, nullable=False)
    facilityName: Mapped[str] = mapped_column(String, nullable=False)
    country: Mapped[str | None] = mapped_column(String)
    partnerCode: Mapped[str | None] = mapped_column(String)
    sharePct: Mapped[float | None] = mapped_column(Float)
    updatedById: Mapped[str | None] = mapped_column(String)


class EsgHiggAssessment(TenantScoped, Provenance, Base, IdMixin):
    """One facility's Higg assessment for a year, as a submission waiting for review."""

    __tablename__ = "EsgHiggAssessment"
    __table_args__ = (Index("ix_esg_higg_assessment_facility", "partition", "higgId", "assessmentYear"),)
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    importId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    higgId: Mapped[str] = mapped_column(String, nullable=False)
    facilityName: Mapped[str] = mapped_column(String, nullable=False)
    partnerCode: Mapped[str | None] = mapped_column(String)
    partnerId: Mapped[str | None] = mapped_column(String, index=True)  # the partner's row for ``fy``
    fy: Mapped[str] = mapped_column(String, nullable=False)  # "FY 2025-26", as partners are labelled
    module: Mapped[str] = mapped_column(String, nullable=False, default="FEM")
    assessmentYear: Mapped[int] = mapped_column(Integer, nullable=False)
    verification: Mapped[str] = mapped_column(String, nullable=False, default=SELF_ASSESSED)
    status: Mapped[str] = mapped_column(String, nullable=False, default=H_SUBMITTED)
    figuresJson: Mapped[dict] = mapped_column(JSON, nullable=False)  # by source, in canonical units
    energyGj: Mapped[float | None] = mapped_column(Float)
    renewableElecPct: Mapped[float | None] = mapped_column(Float)
    waterKl: Mapped[float | None] = mapped_column(Float)
    wastewaterKl: Mapped[float | None] = mapped_column(Float)
    wasteT: Mapped[float | None] = mapped_column(Float)
    hazardousWasteT: Mapped[float | None] = mapped_column(Float)
    chemLevel: Mapped[str | None] = mapped_column(String)
    s1Tco2e: Mapped[float | None] = mapped_column(Float)
    s2Tco2e: Mapped[float | None] = mapped_column(Float)
    checksJson: Mapped[list | None] = mapped_column(JSON)  # [{rule, severity, message}]
    sharePct: Mapped[float | None] = mapped_column(Float)  # used when accepted
    allocatedTco2e: Mapped[float | None] = mapped_column(Float)
    reviewedById: Mapped[str | None] = mapped_column(String)
    reviewedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reviewNote: Mapped[str | None] = mapped_column(Text)
    reasonCode: Mapped[str | None] = mapped_column(String)
    justification: Mapped[str | None] = mapped_column(Text)
    createdAt: Mapped[datetime] = _ts()


# ── ZDHC ────────────────────────────────────────────────────────────────────
class EsgZdhcList(TenantScoped, Base, IdMixin):
    """An uploaded ZDHC MRSL conformance list or Gateway export. The newest is the one screening uses."""

    __tablename__ = "EsgZdhcList"
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    fileName: Mapped[str] = mapped_column(String, nullable=False)
    evidenceId: Mapped[str | None] = mapped_column(String)
    sha256: Mapped[str] = mapped_column(String, nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False, default="MRSL_CONFORMANCE")  # MRSL_CONFORMANCE | GATEWAY
    listVersion: Mapped[str] = mapped_column(String, nullable=False)
    rows: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    problemsJson: Mapped[list | None] = mapped_column(JSON)
    isCurrent: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    uploadedById: Mapped[str] = mapped_column(String, nullable=False)
    createdAt: Mapped[datetime] = _ts()


class EsgZdhcProduct(TenantScoped, Base, IdMixin):
    """A chemical product on an uploaded list, with its conformance level."""

    __tablename__ = "EsgZdhcProduct"
    __table_args__ = (Index("ix_esg_zdhc_product_key", "partition", "listId", "matchKey"),)
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    listId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    productName: Mapped[str] = mapped_column(String, nullable=False)
    formulator: Mapped[str | None] = mapped_column(String)
    level: Mapped[str] = mapped_column(String, nullable=False)  # LEVEL_1 | LEVEL_2 | LEVEL_3 | NOT_CONFORMANT
    matchKey: Mapped[str] = mapped_column(String, nullable=False)  # normalised product name
    validUntil: Mapped[date | None] = mapped_column(Date)
    gatewayRef: Mapped[str | None] = mapped_column(String)


class EsgZdhcWwLimit(TenantScoped, Base, IdMixin):
    """Wastewater limits tests are judged against. Seeded from the ZDHC Wastewater Guidelines
    and kept by the company; a row nobody has checked against its source says so."""

    __tablename__ = "EsgZdhcWwLimit"
    __table_args__ = (UniqueConstraint("partition", "parameter", "level", name="uq_esg_zdhc_ww_limit"),)
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    parameter: Mapped[str] = mapped_column(String, nullable=False)
    unit: Mapped[str] = mapped_column(String, nullable=False)
    limitMin: Mapped[float | None] = mapped_column(Float)
    limitMax: Mapped[float | None] = mapped_column(Float)
    level: Mapped[str] = mapped_column(String, nullable=False, default="FOUNDATIONAL")
    status: Mapped[str] = mapped_column(String, nullable=False, default="needs_source_check")  # verified | needs_source_check
    citation: Mapped[str | None] = mapped_column(Text)
    sortOrder: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class EsgSupplierChemical(TenantScoped, Provenance, Base, IdMixin, TimestampMixin):
    """A line of a supplier's chemical inventory (the sites' own lines stay ``EsgSiteChemical``)."""

    __tablename__ = "EsgSupplierChemical"
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    partnerCode: Mapped[str] = mapped_column(String, nullable=False, index=True)
    facilityName: Mapped[str | None] = mapped_column(String)
    productName: Mapped[str] = mapped_column(String, nullable=False)
    formulator: Mapped[str] = mapped_column(String, nullable=False)  # who makes or sells the chemical
    casNumber: Mapped[str | None] = mapped_column(String)
    usage: Mapped[str | None] = mapped_column(String)
    quantityKg: Mapped[float] = mapped_column(Float, nullable=False, default=0)
    conformance: Mapped[str] = mapped_column(String, nullable=False, default=C_UNSCREENED)
    zdhcLevel: Mapped[str | None] = mapped_column(String)
    zdhcProductId: Mapped[str | None] = mapped_column(String)
    matchedSubstanceId: Mapped[str | None] = mapped_column(String)
    screenNote: Mapped[str | None] = mapped_column(Text)
    screenedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class EsgSupplierWwTest(TenantScoped, Provenance, Base, IdMixin):
    """One parameter of a supplier facility's wastewater test, judged against the limit in force."""

    __tablename__ = "EsgSupplierWwTest"
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    partnerCode: Mapped[str] = mapped_column(String, nullable=False, index=True)
    facilityName: Mapped[str | None] = mapped_column(String)
    sampleDate: Mapped[date] = mapped_column(Date, nullable=False)
    labName: Mapped[str] = mapped_column(String, nullable=False)
    parameter: Mapped[str] = mapped_column(String, nullable=False)
    value: Mapped[float] = mapped_column(Float, nullable=False)
    unit: Mapped[str] = mapped_column(String, nullable=False)
    limitMin: Mapped[float | None] = mapped_column(Float)
    limitMax: Mapped[float | None] = mapped_column(Float)
    level: Mapped[str | None] = mapped_column(String)
    passed: Mapped[bool | None] = mapped_column(Boolean)  # None: no limit for this parameter
    createdAt: Mapped[datetime] = _ts()


APPAREL_TABLES = [EsgHiggImport, EsgHiggFacility, EsgHiggAssessment, EsgZdhcList, EsgZdhcProduct, EsgZdhcWwLimit,
                  EsgSupplierChemical, EsgSupplierWwTest]

# Columns migration 0104 adds to tables that existed before.
SITE_CHEMICAL_COLUMNS = ["zdhcLevel", "zdhcProductId", "screenNote"]
PARTNER_COLUMNS = ["scope3Source", "scope3Verified", "scope3SourceRef"]
