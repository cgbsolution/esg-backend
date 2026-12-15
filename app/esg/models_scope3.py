"""Factor library and Scope 3 by line item (WS3).

``EsgFactor`` is the library: one row per version of a factor, with where it
comes from (source, version, citation, licence), what it applies to (activity,
region, period, supplier or site) and its value, either as kg CO2e per unit or
as kilograms of each gas per unit, turned into CO2e with the company's GWP set.
A factor is used by a calculation only once a second person has approved it;
a value nobody has checked against its source stays ``NEEDS_SOURCE_CHECK`` and
is never selected.

Scope 3 lines are the activity behind each category (a supplier's spend on
fabric, tonne-km moved, tonnes of waste). They arrive in batches; a batch is
used once someone other than the person who sent it has approved it. Lines the
ledger already holds (the ERP spend by material group, freight, travel, waste)
are read from approved entries and need no batch.

``EsgScope3LineResult`` keeps, per calculation run, what each line came to: the
factor chosen, the method, the tonnes and the data-quality score.
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import JSON, Boolean, Date, DateTime, Float, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.models._base import IdMixin, TenantScoped, TimestampMixin

SOURCES = ("CEA", "IPCC", "DEFRA", "GHG_PROTOCOL", "EEIO", "SUPPLIER", "CUSTOM")
LEVELS = ("SUPPLIER", "SITE", "NATIONAL", "DEFAULT")
KINDS = ("PER_UNIT", "ALLOCATION")  # allocation: a supplier's facility total × the company's share of its output
F_DRAFT, F_SUBMITTED, F_APPROVED, F_RETURNED, F_RETIRED, F_CHECK = "DRAFT", "SUBMITTED", "APPROVED", "RETURNED", "RETIRED", "NEEDS_SOURCE_CHECK"
F_STATUSES = (F_DRAFT, F_SUBMITTED, F_APPROVED, F_RETURNED, F_RETIRED, F_CHECK)
RELEVANT, NOT_RELEVANT, UNDECIDED = "RELEVANT", "NOT_RELEVANT", "UNDECIDED"
B_SUBMITTED, B_APPROVED, B_RETURNED = "SUBMITTED", "APPROVED", "RETURNED"
METHODS = ("SUPPLIER_SPECIFIC", "HYBRID", "AVERAGE_DATA", "SPEND")


class EsgFactor(TenantScoped, Base, IdMixin, TimestampMixin):
    __tablename__ = "EsgFactor"
    __table_args__ = (UniqueConstraint("partition", "code", "version", name="uq_esg_factor_version"),
                      Index("ix_esg_factor_activity", "partition", "activityType"))
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    code: Mapped[str] = mapped_column(String, nullable=False)  # stable across versions, e.g. CEA_GRID_IN
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    name: Mapped[str] = mapped_column(String, nullable=False)
    source: Mapped[str] = mapped_column(String, nullable=False)  # SOURCES
    sourceVersion: Mapped[str | None] = mapped_column(String)  # "CEA v20.0", "IPCC 2006", "DESNZ 2024"
    region: Mapped[str] = mapped_column(String, nullable=False, default="IN")  # IN, IN-KA, GLOBAL
    activityType: Mapped[str] = mapped_column(String, nullable=False)  # spend.fabric, freight.road, electricity.grid ...
    activityUnit: Mapped[str] = mapped_column(String, nullable=False)  # INR, tkm, kWh, TJ, kg ...
    scope: Mapped[str] = mapped_column(String, nullable=False, default="S3")  # S1|S2|S3
    scope3Category: Mapped[int | None] = mapped_column(Integer)  # None: any category using the activity
    level: Mapped[str] = mapped_column(String, nullable=False, default="DEFAULT")  # LEVELS
    partnerId: Mapped[str | None] = mapped_column(String, index=True)  # supplier-specific
    plantId: Mapped[str | None] = mapped_column(String)  # site-specific
    kind: Mapped[str] = mapped_column(String, nullable=False, default="PER_UNIT")
    co2ePerUnit: Mapped[float | None] = mapped_column(Float)  # kg CO2e per activity unit, when given as CO2e
    gasesJson: Mapped[dict | None] = mapped_column(JSON)  # kg of each gas per activity unit: {"CO2": .., "CH4": .., "N2O": .., "HFC-32": ..}
    facilityTco2e: Mapped[float | None] = mapped_column(Float)  # ALLOCATION: the supplier facility's total
    sharePct: Mapped[float | None] = mapped_column(Float)  # ALLOCATION: the company's share of that facility's output
    validFrom: Mapped[date] = mapped_column(Date, nullable=False)
    validTo: Mapped[date | None] = mapped_column(Date)  # exclusive
    publishedDate: Mapped[date | None] = mapped_column(Date)  # when the source published it
    citation: Mapped[str] = mapped_column(Text, nullable=False)
    citationUrl: Mapped[str | None] = mapped_column(String)
    licenceNote: Mapped[str | None] = mapped_column(Text)
    verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)  # supplier data checked by a third party
    status: Mapped[str] = mapped_column(String, nullable=False, default=F_DRAFT)
    supersedesId: Mapped[str | None] = mapped_column(String)
    makerId: Mapped[str | None] = mapped_column(String)
    checkerId: Mapped[str | None] = mapped_column(String)
    submittedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decidedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decisionNote: Mapped[str | None] = mapped_column(Text)
    impactJson: Mapped[dict | None] = mapped_column(JSON)  # the impact preview shown when it was submitted / approved


class EsgScope3Relevance(TenantScoped, Base, IdMixin):
    """Whether a category applies to the company in a year, and why. Feeds the BRSR and CDP narrative."""

    __tablename__ = "EsgScope3Relevance"
    __table_args__ = (UniqueConstraint("partition", "fy", "category", name="uq_esg_s3_relevance"),)
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    fy: Mapped[str] = mapped_column(String, nullable=False)
    category: Mapped[int] = mapped_column(Integer, nullable=False)
    relevance: Mapped[str] = mapped_column(String, nullable=False, default=UNDECIDED)
    justification: Mapped[str | None] = mapped_column(Text)
    updatedById: Mapped[str | None] = mapped_column(String)
    updatedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class EsgScope3Mapping(TenantScoped, Base, IdMixin, TimestampMixin):
    """Which factor activity a source value (a material group, a mode of transport) stands for."""

    __tablename__ = "EsgScope3Mapping"
    __table_args__ = (UniqueConstraint("partition", "category", "keyValue", name="uq_esg_s3_mapping"),)
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    category: Mapped[int] = mapped_column(Integer, nullable=False)
    keyValue: Mapped[str] = mapped_column(String, nullable=False)  # as the source writes it, compared case-insensitively
    activityType: Mapped[str] = mapped_column(String, nullable=False)
    note: Mapped[str | None] = mapped_column(Text)
    updatedById: Mapped[str | None] = mapped_column(String)


class EsgScope3Batch(TenantScoped, Base, IdMixin, TimestampMixin):
    __tablename__ = "EsgScope3Batch"
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    fy: Mapped[str] = mapped_column(String, nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    sourceType: Mapped[str] = mapped_column(String, nullable=False, default="manual")  # provenance source_type
    sourceRef: Mapped[str | None] = mapped_column(String)
    sha256: Mapped[str | None] = mapped_column(String)
    evidenceKey: Mapped[str | None] = mapped_column(String)
    status: Mapped[str] = mapped_column(String, nullable=False, default=B_SUBMITTED)
    rowCount: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rejectedJson: Mapped[list | None] = mapped_column(JSON)  # rows not taken, with the reason
    makerId: Mapped[str | None] = mapped_column(String)
    checkerId: Mapped[str | None] = mapped_column(String)
    decidedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decisionNote: Mapped[str | None] = mapped_column(Text)


class EsgScope3Line(TenantScoped, Base, IdMixin):
    __tablename__ = "EsgScope3Line"
    __table_args__ = (Index("ix_esg_s3_line_fy", "partition", "fy", "category"),)
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    batchId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    fy: Mapped[str] = mapped_column(String, nullable=False)
    category: Mapped[int] = mapped_column(Integer, nullable=False)
    rowNo: Mapped[int] = mapped_column(Integer, nullable=False)
    description: Mapped[str | None] = mapped_column(String)
    partnerId: Mapped[str | None] = mapped_column(String, index=True)
    supplierName: Mapped[str | None] = mapped_column(String)
    materialGroup: Mapped[str | None] = mapped_column(String)
    activityType: Mapped[str | None] = mapped_column(String)  # empty: taken from the mapping table at calculation time
    quantity: Mapped[float] = mapped_column(Float, nullable=False)
    unit: Mapped[str] = mapped_column(String, nullable=False)
    plantId: Mapped[str | None] = mapped_column(String)
    region: Mapped[str | None] = mapped_column(String)
    methodHint: Mapped[str | None] = mapped_column(String)  # HYBRID when the supplier gave activity data
    completeness: Mapped[int | None] = mapped_column(Integer)  # 1 best .. 5
    rawJson: Mapped[dict | None] = mapped_column(JSON)


class EsgScope3LineResult(Base, IdMixin):
    __tablename__ = "EsgScope3LineResult"
    __table_args__ = (Index("ix_esg_s3_lr_run", "runId", "fy", "category"),)
    runId: Mapped[str] = mapped_column(String, nullable=False)
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    lineKey: Mapped[str] = mapped_column(String, nullable=False)  # "line:<id>", "rec:<metric>", "partner:<id>"
    fy: Mapped[str] = mapped_column(String, nullable=False)
    category: Mapped[int] = mapped_column(Integer, nullable=False)
    activityType: Mapped[str | None] = mapped_column(String)
    description: Mapped[str | None] = mapped_column(String)
    partnerId: Mapped[str | None] = mapped_column(String)
    supplierName: Mapped[str | None] = mapped_column(String)
    materialGroup: Mapped[str | None] = mapped_column(String)
    quantity: Mapped[float | None] = mapped_column(Float)
    unit: Mapped[str | None] = mapped_column(String)
    factorId: Mapped[str | None] = mapped_column(String)
    factorLabel: Mapped[str | None] = mapped_column(String)
    method: Mapped[str | None] = mapped_column(String)
    tco2e: Mapped[float | None] = mapped_column(Float)
    dqi: Mapped[float | None] = mapped_column(Float)
    dqiJson: Mapped[dict | None] = mapped_column(JSON)
    recordIds: Mapped[list | None] = mapped_column(JSON)
    note: Mapped[str | None] = mapped_column(String)


SCOPE3_TABLES = [EsgFactor, EsgScope3Relevance, EsgScope3Mapping, EsgScope3Batch, EsgScope3Line, EsgScope3LineResult]
