"""ESG data model.

Conventions: camelCase columns, references to users and sites held by value as
plain String columns, and vocabularies as String columns with module constants
rather than Postgres enums.

Immutability
------------
* ``EsgActivityRecord`` is append-only. A correction never UPDATEs the value:
  it inserts a new row with ``supersedesId`` pointing at the old one and flips
  the old row's ``isCurrent`` to false. The only columns ever updated in place
  are workflow stamps (status/checker/approvedAt) and ``isCurrent``.
* ``EmissionFactor`` rows are never updated after their set is PUBLISHED. A
  change is a new ``EmissionFactorSet`` version that supersedes the old one.
* A period in LOCKED state rejects every write (see access.assert_period_open).
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.models._base import IdMixin, TenantScoped, TimestampMixin

# ── vocabularies ────────────────────────────────────────────────────────────
PERIOD_OPEN, PERIOD_IN_REVIEW, PERIOD_LOCKED, PERIOD_RESTATED = "OPEN", "IN_REVIEW", "LOCKED", "RESTATED"
PERIOD_STATUSES = (PERIOD_OPEN, PERIOD_IN_REVIEW, PERIOD_LOCKED, PERIOD_RESTATED)

SOURCE_TYPES = ("METER", "BILL", "MANUAL", "IMPORT", "API", "MODULE")
ORIGINS = ("manual", "ocr", "connector", "supplier_portal", "higg_import", "hrms", "safeops360", "legacy_import")

REC_SUBMITTED, REC_RETURNED, REC_APPROVED, REC_SUPERSEDED = "SUBMITTED", "RETURNED", "APPROVED", "SUPERSEDED"

TASK_OPEN, TASK_SUBMITTED, TASK_RETURNED, TASK_APPROVED = "OPEN", "SUBMITTED", "RETURNED", "APPROVED"

SEV_INFO, SEV_WARN, SEV_BLOCKER = "INFO", "WARN", "BLOCKER"
DQ_OPEN, DQ_RESOLVED, DQ_ACCEPTED = "OPEN", "RESOLVED", "ACCEPTED"

FACTOR_DRAFT, FACTOR_PUBLISHED, FACTOR_SUPERSEDED = "DRAFT", "PUBLISHED", "SUPERSEDED"

FRAMEWORKS = ("BRSR", "BRSR_CORE", "GRI", "SASB", "ISSB_S2", "CDP", "ESRS_E1")


def _ts():
    return mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


# ── tenant / site setup ─────────────────────────────────────────────────────
class EsgTenantSetting(TenantScoped, Base, IdMixin, TimestampMixin):
    """One row per ESG partition (one company)."""

    __tablename__ = "EsgTenantSetting"
    partition: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    companyName: Mapped[str] = mapped_column(String, nullable=False)
    cin: Mapped[str | None] = mapped_column(String)
    aiEnabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    aiProvider: Mapped[str] = mapped_column(String, nullable=False, default="mock")
    defaultLocale: Mapped[str] = mapped_column(String, nullable=False, default="en")
    reportingCurrency: Mapped[str] = mapped_column(String, nullable=False, default="INR")
    xbrlTaxonomyVersion: Mapped[str | None] = mapped_column(String)
    xbrlLastExportAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # when the BRSR was last exported as XBRL
    settingsJson: Mapped[dict | None] = mapped_column(JSON)
    shortName: Mapped[str | None] = mapped_column(String)
    logoUrl: Mapped[str | None] = mapped_column(String)
    fyStartMonth: Mapped[int] = mapped_column(Integer, nullable=False, default=4, server_default="4")
    displayJson: Mapped[dict | None] = mapped_column(JSON)  # overrides of formatting.DISPLAY_DEFAULTS
    xbrlEntryPoint: Mapped[str | None] = mapped_column(String)
    gwpSet: Mapped[str] = mapped_column(String, nullable=False, default="AR5", server_default="AR5")  # AR5|AR6, for factors given per gas
    # A fictional company used for demonstrations. Only such a company can use demo mode
    # (instant persona switching, app/esg/demo.py), and only on a server started with DEMO_MODE=true.
    isDemo: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    # Off: an external assessor may open evidence files in the browser (logged) but not download them.
    assessorDownloads: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")


class EsgSiteProfile(TenantScoped, Base, IdMixin, TimestampMixin):
    """ESG attributes of a Plant (site). The Plant row stays the identity."""

    __tablename__ = "EsgSiteProfile"
    plantId: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    siteType: Mapped[str] = mapped_column(String, nullable=False)  # MANUFACTURING|OFFICE|WAREHOUSE
    town: Mapped[str | None] = mapped_column(String)
    state: Mapped[str | None] = mapped_column(String)
    latitude: Mapped[float | None] = mapped_column(Float)
    longitude: Mapped[float | None] = mapped_column(Float)
    hasZld: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    hasRooftopSolar: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    hasGreenPpa: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    usesFurnaceOil: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    headcount: Mapped[int | None] = mapped_column(Integer)
    isActive: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # Where the site's discharged water goes and how it is treated (BRSR Core, water footprint):
    # SURFACE | GROUND | SEA | THIRD_PARTY | OTHER, and NONE | PRIMARY | SECONDARY | TERTIARY.
    dischargeTo: Mapped[str | None] = mapped_column(String)
    dischargeTreatment: Mapped[str | None] = mapped_column(String)


class EsgUserSite(Base, IdMixin):
    """Row-level site scope for ESG roles (a user may cover several sites)."""

    __tablename__ = "EsgUserSite"
    __table_args__ = (UniqueConstraint("userId", "plantId", name="uq_esg_user_site"),)
    userId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    plantId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    esgRole: Mapped[str] = mapped_column(String, nullable=False)


# ── periods ─────────────────────────────────────────────────────────────────
class EsgReportingPeriod(TenantScoped, Base, IdMixin, TimestampMixin):
    __tablename__ = "EsgReportingPeriod"
    __table_args__ = (UniqueConstraint("partition", "periodMonth", name="uq_esg_period_month"),)
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    fy: Mapped[str] = mapped_column(String, nullable=False, index=True)  # "FY 2025-26"
    periodMonth: Mapped[date] = mapped_column(Date, nullable=False)  # first day of month
    status: Mapped[str] = mapped_column(String, nullable=False, default=PERIOD_OPEN)
    lockedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lockedById: Mapped[str | None] = mapped_column(String)
    lockRunId: Mapped[str | None] = mapped_column(String)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)


# ── metric catalogue + ledger ───────────────────────────────────────────────
class EsgMetricDefinition(Base, IdMixin, TimestampMixin):
    __tablename__ = "EsgMetricDefinition"
    code: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    nameHi: Mapped[str | None] = mapped_column(String)
    nameKn: Mapped[str | None] = mapped_column(String)
    nameTa: Mapped[str | None] = mapped_column(String)
    unit: Mapped[str] = mapped_column(String, nullable=False)  # canonical unit
    dimension: Mapped[str] = mapped_column(String, nullable=False)  # ENV|SOCIAL|GOV|ECON
    category: Mapped[str] = mapped_column(String, nullable=False)  # ENERGY|WATER|WASTE|FUEL|HR|SAFETY|FINANCE|...
    aggregation: Mapped[str] = mapped_column(String, nullable=False, default="SUM")  # SUM|AVG|LAST|MAX
    dataType: Mapped[str] = mapped_column(String, nullable=False, default="NUMBER")
    frequency: Mapped[str] = mapped_column(String, nullable=False, default="MONTHLY")  # MONTHLY|QUARTERLY|ANNUAL
    siteScope: Mapped[str] = mapped_column(String, nullable=False, default="SITE")  # SITE|CORPORATE
    ownerFunction: Mapped[str] = mapped_column(String, nullable=False, default="PLANT")  # PLANT|HR|FINANCE|PROCUREMENT|SAFETY
    evidenceRequired: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    allowNegative: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    frameworkMappings: Mapped[list | None] = mapped_column(JSON)
    description: Mapped[str | None] = mapped_column(Text)
    sortOrder: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class EsgActivityRecord(TenantScoped, Base, IdMixin):
    """Immutable ledger row. Corrections insert a superseding row."""

    __tablename__ = "EsgActivityRecord"
    __table_args__ = (
        Index("ix_esg_rec_site_period_metric", "plantId", "periodMonth", "metricCode"),
        Index("ix_esg_rec_current", "isCurrent", "status"),
    )
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    plantId: Mapped[str] = mapped_column(String, nullable=False)
    periodId: Mapped[str] = mapped_column(ForeignKey("EsgReportingPeriod.id"), nullable=False)
    periodMonth: Mapped[date] = mapped_column(Date, nullable=False)
    metricCode: Mapped[str] = mapped_column(String, nullable=False)
    value: Mapped[float] = mapped_column(Float, nullable=False)
    unit: Mapped[str] = mapped_column(String, nullable=False)  # as entered
    normalisedValue: Mapped[float] = mapped_column(Float, nullable=False)
    normalisedUnit: Mapped[str] = mapped_column(String, nullable=False)
    conversionNote: Mapped[str | None] = mapped_column(String)
    sourceType: Mapped[str] = mapped_column(String, nullable=False)
    sourceRef: Mapped[str | None] = mapped_column(String)
    makerId: Mapped[str] = mapped_column(String, nullable=False)
    checkerId: Mapped[str | None] = mapped_column(String)
    status: Mapped[str] = mapped_column(String, nullable=False, default=REC_SUBMITTED)
    aiAssisted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    aiFieldsJson: Mapped[dict | None] = mapped_column(JSON)
    evidenceIds: Mapped[list | None] = mapped_column(JSON)
    comment: Mapped[str | None] = mapped_column(Text)
    reviewComment: Mapped[str | None] = mapped_column(Text)
    taskId: Mapped[str | None] = mapped_column(String, index=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    supersedesId: Mapped[str | None] = mapped_column(String, index=True)
    isCurrent: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    restatementId: Mapped[str | None] = mapped_column(String)
    importBatchId: Mapped[str | None] = mapped_column(String)
    # Provenance. ``sourceType`` says what the figure was read from (a meter, a
    # bill); ``origin`` says which route brought it into the portal.
    origin: Mapped[str] = mapped_column(String, nullable=False, default="manual", server_default="manual")
    ingestedById: Mapped[str | None] = mapped_column(String)
    ingestedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    extractionConfidence: Mapped[float | None] = mapped_column(Float)
    rawPayloadHash: Mapped[str | None] = mapped_column(String)
    # Set when a reviewer approved the value despite a blocking anomaly; shown in lineage and to the assessor.
    approvalReasonCode: Mapped[str | None] = mapped_column(String)
    approvalJustification: Mapped[str | None] = mapped_column(Text)
    # What the source said about the figure, beyond its reference: for SafeOps360, the incidents behind it
    sourceDetailJson: Mapped[dict | None] = mapped_column(JSON)
    createdAt: Mapped[datetime] = _ts()
    submittedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reviewedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class EsgDataTask(TenantScoped, Base, IdMixin, TimestampMixin):
    """A monthly data-collection task: one metric, one site, one month."""

    __tablename__ = "EsgDataTask"
    __table_args__ = (UniqueConstraint("plantId", "periodMonth", "metricCode", name="uq_esg_task"),)
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    plantId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    periodId: Mapped[str] = mapped_column(String, nullable=False)
    periodMonth: Mapped[date] = mapped_column(Date, nullable=False)
    metricCode: Mapped[str] = mapped_column(String, nullable=False)
    assigneeId: Mapped[str | None] = mapped_column(String, index=True)
    checkerId: Mapped[str | None] = mapped_column(String, index=True)
    dueDate: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False, default=TASK_OPEN)
    currentRecordId: Mapped[str | None] = mapped_column(String)
    draftValue: Mapped[float | None] = mapped_column(Float)
    draftUnit: Mapped[str | None] = mapped_column(String)
    draftEvidenceIds: Mapped[list | None] = mapped_column(JSON)
    draftAiFields: Mapped[dict | None] = mapped_column(JSON)
    lastComment: Mapped[str | None] = mapped_column(Text)


# ── evidence store ──────────────────────────────────────────────────────────
class EsgEvidence(TenantScoped, Base, IdMixin):
    __tablename__ = "EsgEvidence"
    __table_args__ = (Index("ix_esg_evidence_hash", "partition", "sha256"),)
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    plantId: Mapped[str | None] = mapped_column(String, index=True)
    storageKey: Mapped[str] = mapped_column(String, nullable=False)
    sha256: Mapped[str] = mapped_column(String, nullable=False)
    sizeBytes: Mapped[int] = mapped_column(Integer, nullable=False)
    mimeType: Mapped[str] = mapped_column(String, nullable=False)
    originalName: Mapped[str] = mapped_column(String, nullable=False)
    captureMethod: Mapped[str] = mapped_column(String, nullable=False, default="UPLOAD")  # CAMERA|UPLOAD|IMPORT
    capturedById: Mapped[str] = mapped_column(String, nullable=False)
    capturedAt: Mapped[datetime] = _ts()
    aiExtractionJson: Mapped[dict | None] = mapped_column(JSON)
    aiAssisted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    duplicateOfId: Mapped[str | None] = mapped_column(String)
    supersedesId: Mapped[str | None] = mapped_column(String)
    deletedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class EsgEvidenceLink(Base, IdMixin):
    __tablename__ = "EsgEvidenceLink"
    __table_args__ = (UniqueConstraint("evidenceId", "recordId", name="uq_esg_evidence_link"),)
    evidenceId: Mapped[str] = mapped_column(ForeignKey("EsgEvidence.id"), nullable=False, index=True)
    recordId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    recordKind: Mapped[str] = mapped_column(String, nullable=False, default="ACTIVITY")
    createdAt: Mapped[datetime] = _ts()


class EsgEvidenceAccess(Base, IdMixin):
    __tablename__ = "EsgEvidenceAccess"
    evidenceId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    userId: Mapped[str | None] = mapped_column(String)
    actorLabel: Mapped[str | None] = mapped_column(String)  # supplier token prefix / assessor
    action: Mapped[str] = mapped_column(String, nullable=False, default="DOWNLOAD")
    ip: Mapped[str | None] = mapped_column(String)
    accessedAt: Mapped[datetime] = _ts()


# ── factor library ──────────────────────────────────────────────────────────
class EmissionFactorSet(TenantScoped, Base, IdMixin, TimestampMixin):
    __tablename__ = "EmissionFactorSet"
    __table_args__ = (UniqueConstraint("partition", "code", "version", name="uq_factor_set_version"),)
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    code: Mapped[str] = mapped_column(String, nullable=False)  # e.g. "IN-GENERIC"
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    source: Mapped[str] = mapped_column(String, nullable=False)
    effectiveFrom: Mapped[date] = mapped_column(Date, nullable=False)
    effectiveTo: Mapped[date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String, nullable=False, default=FACTOR_DRAFT)
    publishedById: Mapped[str | None] = mapped_column(String)
    publishedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    supersedesId: Mapped[str | None] = mapped_column(String)
    notes: Mapped[str | None] = mapped_column(Text)
    approvalReason: Mapped[str | None] = mapped_column(Text)  # why the set was published (required when it changes a locked month)


class EmissionFactor(Base, IdMixin):
    __tablename__ = "EmissionFactor"
    __table_args__ = (UniqueConstraint("setId", "factorCode", name="uq_factor_in_set"),)
    setId: Mapped[str] = mapped_column(ForeignKey("EmissionFactorSet.id"), nullable=False, index=True)
    factorCode: Mapped[str] = mapped_column(String, nullable=False)  # GRID_ELEC_IN, DIESEL, ...
    activityMetricCode: Mapped[str | None] = mapped_column(String)
    scope: Mapped[str] = mapped_column(String, nullable=False)  # S1|S2|S3|ENERGY
    value: Mapped[float] = mapped_column(Float, nullable=False)
    unit: Mapped[str] = mapped_column(String, nullable=False)  # e.g. kgCO2e/kWh, GJ/L
    gas: Mapped[str] = mapped_column(String, nullable=False, default="CO2e")
    citation: Mapped[str] = mapped_column(String, nullable=False)
    scope3Category: Mapped[int | None] = mapped_column(Integer)


# ── calculations ────────────────────────────────────────────────────────────
class EsgCalculationRun(TenantScoped, Base, IdMixin):
    __tablename__ = "EsgCalculationRun"
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String, nullable=False, default="FINAL")  # FINAL|PREVIEW|RESTATEMENT
    fyFrom: Mapped[date] = mapped_column(Date, nullable=False)
    fyTo: Mapped[date] = mapped_column(Date, nullable=False)
    factorSetIds: Mapped[list] = mapped_column(JSON, nullable=False)
    inputsHash: Mapped[str] = mapped_column(String, nullable=False)
    outputsHash: Mapped[str] = mapped_column(String, nullable=False)
    recordCount: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    resultCount: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    totalsJson: Mapped[dict | None] = mapped_column(JSON)
    createdById: Mapped[str] = mapped_column(String, nullable=False)
    createdAt: Mapped[datetime] = _ts()
    note: Mapped[str | None] = mapped_column(String)
    title: Mapped[str | None] = mapped_column(String)  # what a person would call this run
    reason: Mapped[str | None] = mapped_column(Text)  # why it was needed; required for a restatement
    engineVersion: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")


class EsgCalcResult(Base, IdMixin):
    __tablename__ = "EsgCalcResult"
    __table_args__ = (Index("ix_esg_calc_run_code", "runId", "resultCode"),)
    runId: Mapped[str] = mapped_column(ForeignKey("EsgCalculationRun.id"), nullable=False, index=True)
    plantId: Mapped[str | None] = mapped_column(String)  # None = entity total
    periodMonth: Mapped[date | None] = mapped_column(Date)  # None = FY total
    fy: Mapped[str] = mapped_column(String, nullable=False)
    resultCode: Mapped[str] = mapped_column(String, nullable=False)
    value: Mapped[float | None] = mapped_column(Float)
    unit: Mapped[str] = mapped_column(String, nullable=False)
    computable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    note: Mapped[str | None] = mapped_column(String)
    formula: Mapped[str | None] = mapped_column(String)
    inputRecordIds: Mapped[list | None] = mapped_column(JSON)
    factorIds: Mapped[list | None] = mapped_column(JSON)


# ── frameworks ──────────────────────────────────────────────────────────────
class FrameworkDisclosure(Base, IdMixin):
    __tablename__ = "FrameworkDisclosure"
    __table_args__ = (UniqueConstraint("framework", "code", name="uq_framework_disclosure"),)
    framework: Mapped[str] = mapped_column(String, nullable=False, index=True)
    code: Mapped[str] = mapped_column(String, nullable=False)
    title: Mapped[str] = mapped_column(String, nullable=False)
    section: Mapped[str | None] = mapped_column(String)  # BRSR A/B/C
    principle: Mapped[str | None] = mapped_column(String)  # P1..P9
    indicatorClass: Mapped[str | None] = mapped_column(String)  # ESSENTIAL|LEADERSHIP
    isCore: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    coreAttribute: Mapped[int | None] = mapped_column(Integer)  # 1..9
    valueKind: Mapped[str] = mapped_column(String, nullable=False, default="METRIC")  # METRIC|NARRATIVE
    unit: Mapped[str | None] = mapped_column(String)
    xbrlElement: Mapped[str | None] = mapped_column(String)
    sortOrder: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class DisclosureMapping(Base, IdMixin):
    __tablename__ = "DisclosureMapping"
    disclosureId: Mapped[str] = mapped_column(ForeignKey("FrameworkDisclosure.id"), nullable=False, index=True)
    resultCode: Mapped[str] = mapped_column(String, nullable=False)  # calc result or narrative slot
    coverage: Mapped[str] = mapped_column(String, nullable=False, default="FULL")  # FULL|PARTIAL
    note: Mapped[str | None] = mapped_column(String)


class EsgNarrative(TenantScoped, Base, IdMixin, TimestampMixin):
    __tablename__ = "EsgNarrative"
    __table_args__ = (UniqueConstraint("partition", "fy", "slotKey", name="uq_esg_narrative"),)
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    fy: Mapped[str] = mapped_column(String, nullable=False)
    slotKey: Mapped[str] = mapped_column(String, nullable=False)  # e.g. BRSR.P6.NARRATIVE
    text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str] = mapped_column(String, nullable=False, default="DRAFT")  # DRAFT|APPROVED
    aiAssisted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    aiDraftId: Mapped[str | None] = mapped_column(String)
    authorId: Mapped[str | None] = mapped_column(String)
    approvedById: Mapped[str | None] = mapped_column(String)
    approvedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    flaggedRecalculated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class EsgDisclosureFlag(TenantScoped, Base, IdMixin):
    """A disclosure marked 'recalculated' after a factor change or restatement."""

    __tablename__ = "EsgDisclosureFlag"
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    fy: Mapped[str] = mapped_column(String, nullable=False)
    resultCode: Mapped[str] = mapped_column(String, nullable=False)
    reason: Mapped[str] = mapped_column(String, nullable=False)  # FACTOR_CHANGE|RESTATEMENT
    refId: Mapped[str | None] = mapped_column(String)
    beforeValue: Mapped[float | None] = mapped_column(Float)
    afterValue: Mapped[float | None] = mapped_column(Float)
    createdAt: Mapped[datetime] = _ts()
    # A factor or GWP change waits for a restatement run; that run resolves it.
    resolvedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolvedRunId: Mapped[str | None] = mapped_column(String)


# ── data quality ────────────────────────────────────────────────────────────
class EsgDataQualityIssue(TenantScoped, Base, IdMixin, TimestampMixin):
    __tablename__ = "EsgDataQualityIssue"
    __table_args__ = (UniqueConstraint("fingerprint", name="uq_esg_dq_fingerprint"),)
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    ruleCode: Mapped[str] = mapped_column(String, nullable=False, index=True)
    severity: Mapped[str] = mapped_column(String, nullable=False)
    plantId: Mapped[str | None] = mapped_column(String, index=True)
    periodMonth: Mapped[date | None] = mapped_column(Date, index=True)
    metricCode: Mapped[str | None] = mapped_column(String)
    recordIds: Mapped[list | None] = mapped_column(JSON)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False, default=DQ_OPEN)
    resolutionType: Mapped[str | None] = mapped_column(String)  # CORRECTED|JUSTIFIED|ACCEPTED
    resolution: Mapped[str | None] = mapped_column(Text)
    resolvedById: Mapped[str | None] = mapped_column(String)
    resolvedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    fingerprint: Mapped[str] = mapped_column(String, nullable=False)
    detailJson: Mapped[dict | None] = mapped_column(JSON)


# ── restatement ─────────────────────────────────────────────────────────────
class EsgRestatement(TenantScoped, Base, IdMixin, TimestampMixin):
    __tablename__ = "EsgRestatement"
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    periodId: Mapped[str] = mapped_column(String, nullable=False)
    periodMonth: Mapped[date] = mapped_column(Date, nullable=False)
    plantId: Mapped[str] = mapped_column(String, nullable=False)
    metricCode: Mapped[str] = mapped_column(String, nullable=False)
    oldRecordId: Mapped[str] = mapped_column(String, nullable=False)
    newValue: Mapped[float] = mapped_column(Float, nullable=False)
    newUnit: Mapped[str] = mapped_column(String, nullable=False)
    newRecordId: Mapped[str | None] = mapped_column(String)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    requestedById: Mapped[str] = mapped_column(String, nullable=False)
    approverId: Mapped[str | None] = mapped_column(String)  # None: any restatement approver (a request a feed raised)
    status: Mapped[str] = mapped_column(String, nullable=False, default="REQUESTED")
    decidedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decisionNote: Mapped[str | None] = mapped_column(Text)
    beforeRunId: Mapped[str | None] = mapped_column(String)
    afterRunId: Mapped[str | None] = mapped_column(String)
    diffJson: Mapped[dict | None] = mapped_column(JSON)
    # A request a feed raised (SafeOps360) carries the provenance of the new figure, which the
    # restated entry keeps; requests raised together are decided together (``groupKey``).
    origin: Mapped[str | None] = mapped_column(String)
    sourceRef: Mapped[str | None] = mapped_column(String)
    sourceDetailJson: Mapped[dict | None] = mapped_column(JSON)
    rawPayloadHash: Mapped[str | None] = mapped_column(String)
    groupKey: Mapped[str | None] = mapped_column(String, index=True)


class EsgAuditLog(TenantScoped, Base, IdMixin):
    """Audit trail for every ESG write. Hash-chained per partition and
    append-only: a database trigger refuses UPDATE, DELETE and TRUNCATE."""

    __tablename__ = "EsgAuditLog"
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    actorId: Mapped[str | None] = mapped_column(String)
    actorLabel: Mapped[str | None] = mapped_column(String)
    action: Mapped[str] = mapped_column(String, nullable=False)
    entity: Mapped[str] = mapped_column(String, nullable=False)
    entityId: Mapped[str | None] = mapped_column(String, index=True)
    detailJson: Mapped[dict | None] = mapped_column(JSON)
    actorRole: Mapped[str | None] = mapped_column(String)
    beforeJson: Mapped[dict | None] = mapped_column(JSON)
    afterJson: Mapped[dict | None] = mapped_column(JSON)
    reason: Mapped[str | None] = mapped_column(Text)
    prevHash: Mapped[str | None] = mapped_column(String)
    hash: Mapped[str] = mapped_column(String, nullable=False)
    createdAt: Mapped[datetime] = _ts()


# ── targets, missions, reductions ───────────────────────────────────────────
class EsgMission(TenantScoped, Base, IdMixin, TimestampMixin):
    __tablename__ = "EsgMission"
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    code: Mapped[str] = mapped_column(String, nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    pillar: Mapped[str] = mapped_column(String, nullable=False)  # ENV|SOCIAL|GOV
    ownerName: Mapped[str | None] = mapped_column(String)
    description: Mapped[str | None] = mapped_column(Text)
    sortOrder: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class EsgObjective(TenantScoped, Base, IdMixin, TimestampMixin):
    __tablename__ = "EsgObjective"
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    missionId: Mapped[str] = mapped_column(ForeignKey("EsgMission.id"), nullable=False, index=True)
    code: Mapped[str] = mapped_column(String, nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    metricCode: Mapped[str | None] = mapped_column(String)  # calc result code tracked
    direction: Mapped[str] = mapped_column(String, nullable=False, default="DECREASE")
    unit: Mapped[str] = mapped_column(String, nullable=False)
    baselineYear: Mapped[str] = mapped_column(String, nullable=False)
    baselineValue: Mapped[float] = mapped_column(Float, nullable=False)
    targetYear: Mapped[str] = mapped_column(String, nullable=False)
    targetValue: Mapped[float] = mapped_column(Float, nullable=False)
    ownerName: Mapped[str | None] = mapped_column(String)
    reductionUnit: Mapped[str | None] = mapped_column(String)  # kWh|kL|kg — benefits counted toward it


class EsgTarget(TenantScoped, Base, IdMixin, TimestampMixin):
    __tablename__ = "EsgTarget"
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    code: Mapped[str] = mapped_column(String, nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    scopeCoverage: Mapped[str] = mapped_column(String, nullable=False, default="S1+S2")
    baseYear: Mapped[str] = mapped_column(String, nullable=False)
    baseValue: Mapped[float] = mapped_column(Float, nullable=False)
    nearTermYear: Mapped[str] = mapped_column(String, nullable=False)
    nearTermReductionPct: Mapped[float] = mapped_column(Float, nullable=False)
    netZeroYear: Mapped[int] = mapped_column(Integer, nullable=False)
    unit: Mapped[str] = mapped_column(String, nullable=False, default="tCO2e")


class EsgDecarbLever(TenantScoped, Base, IdMixin):
    __tablename__ = "EsgDecarbLever"
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    targetId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    code: Mapped[str] = mapped_column(String, nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    startYear: Mapped[int] = mapped_column(Integer, nullable=False)
    fullYear: Mapped[int] = mapped_column(Integer, nullable=False)
    annualAbatementTco2e: Mapped[float] = mapped_column(Float, nullable=False)
    capexInr: Mapped[float | None] = mapped_column(Float)


class EsgBenefitLink(TenantScoped, Base, IdMixin):
    """Links a benefit (EsgBenefit) to an objective. Progress counts only
    VALIDATED benefits."""

    __tablename__ = "EsgBenefitLink"
    __table_args__ = (UniqueConstraint("objectiveId", "benefitId", name="uq_esg_benefit_link"),)
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    objectiveId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    benefitId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    quantity: Mapped[float | None] = mapped_column(Float)  # claimed ESG quantity
    unit: Mapped[str | None] = mapped_column(String)
    createdAt: Mapped[datetime] = _ts()


# ── value chain ─────────────────────────────────────────────────────────────
class ValueChainPartner(TenantScoped, Base, IdMixin, TimestampMixin):
    __tablename__ = "ValueChainPartner"
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    code: Mapped[str] = mapped_column(String, nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    side: Mapped[str] = mapped_column(String, nullable=False, default="UPSTREAM")  # UPSTREAM|DOWNSTREAM
    category: Mapped[str] = mapped_column(String, nullable=False)
    state: Mapped[str | None] = mapped_column(String)
    country: Mapped[str] = mapped_column(String, nullable=False, default="India")
    isMsme: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    fyLabel: Mapped[str] = mapped_column(String, nullable=False)
    spendInr: Mapped[float] = mapped_column(Float, nullable=False, default=0)
    salesInr: Mapped[float] = mapped_column(Float, nullable=False, default=0)
    sharePct: Mapped[float] = mapped_column(Float, nullable=False, default=0)
    isTwoPct: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    isTopTen: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    vendorProfileId: Mapped[str | None] = mapped_column(String)
    contactEmail: Mapped[str | None] = mapped_column(String)
    auditFindingSummary: Mapped[dict | None] = mapped_column(JSON)  # outcome of the partner's on-site audit
    scope3EmissionsTco2e: Mapped[float | None] = mapped_column(Float)  # supplier-specific override
    # Where that figure came from (WS4, migration 0104): a verified figure outranks a self-assessed one.
    scope3Source: Mapped[str | None] = mapped_column(String)  # supplier_portal | higg_import
    scope3Verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    scope3SourceRef: Mapped[str | None] = mapped_column(String)
    greenCreditNote: Mapped[str | None] = mapped_column(Text)


class SupplierQuestionnaire(TenantScoped, Base, IdMixin, TimestampMixin):
    __tablename__ = "SupplierQuestionnaire"
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    partnerId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    templateCode: Mapped[str] = mapped_column(String, nullable=False, default="BRSR_CORE_LITE_APPAREL")
    tokenHash: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    tokenPrefix: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False, default="SENT")  # SENT|RESPONDED|REVIEWED
    sentById: Mapped[str] = mapped_column(String, nullable=False)
    dueDate: Mapped[date | None] = mapped_column(Date)
    respondedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    expiresAt: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    accessCount: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Supplier portal (WS7, migration 0101). Statuses: see models_supplier.
    templateVersion: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    campaignId: Mapped[str | None] = mapped_column(String, index=True)
    contactId: Mapped[str | None] = mapped_column(String)  # who submitted it
    openedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    startedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    submittedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    submitCount: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    attestName: Mapped[str | None] = mapped_column(String)
    attestDesignation: Mapped[str | None] = mapped_column(String)
    attestedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    attestIp: Mapped[str | None] = mapped_column(String)
    reviewedById: Mapped[str | None] = mapped_column(String)
    reviewedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reviewNote: Mapped[str | None] = mapped_column(Text)
    lastReminderAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    escalatedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class SupplierResponse(Base, IdMixin):
    __tablename__ = "SupplierResponse"
    __table_args__ = (UniqueConstraint("questionnaireId", "questionCode", name="uq_supplier_answer"),)
    questionnaireId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    questionCode: Mapped[str] = mapped_column(String, nullable=False)
    answer: Mapped[str | None] = mapped_column(Text)
    numericValue: Mapped[float | None] = mapped_column(Float)
    evidenceId: Mapped[str | None] = mapped_column(String)
    contradictsAudit: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    contradictionNote: Mapped[str | None] = mapped_column(Text)
    answeredAt: Mapped[datetime] = _ts()
    # Supplier portal (WS7, migration 0101). ``numericValue`` is in the question's
    # canonical unit; ``enteredValue`` and ``enteredUnit`` are what the supplier typed.
    enteredValue: Mapped[float | None] = mapped_column(Float)
    enteredUnit: Mapped[str | None] = mapped_column(String)
    prefillSource: Mapped[str | None] = mapped_column(String)  # LAST_YEAR | HIGG_FEM … when the supplier kept an offered figure
    isDraft: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")
    reviewStatus: Mapped[str | None] = mapped_column(String)  # PENDING|ACCEPTED|RETURNED
    reviewComment: Mapped[str | None] = mapped_column(Text)
    reviewedById: Mapped[str | None] = mapped_column(String)
    reviewedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updatedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# ── apparel chemistry ───────────────────────────────────────────────────────
class EsgRestrictedSubstance(TenantScoped, Base, IdMixin):
    __tablename__ = "EsgRestrictedSubstance"
    __table_args__ = (UniqueConstraint("partition", "listCode", "casNumber", name="uq_rsl_cas"),)
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    listCode: Mapped[str] = mapped_column(String, nullable=False)  # RSL|MRSL
    listVersion: Mapped[str] = mapped_column(String, nullable=False)
    casNumber: Mapped[str] = mapped_column(String, nullable=False)
    substance: Mapped[str] = mapped_column(String, nullable=False)
    substanceGroup: Mapped[str] = mapped_column(String, nullable=False)
    limitValue: Mapped[float | None] = mapped_column(Float)
    limitUnit: Mapped[str | None] = mapped_column(String)


class EsgSiteChemical(TenantScoped, Base, IdMixin, TimestampMixin):
    """Chemical inventory line per site (formulation level, CAS-keyed)."""

    __tablename__ = "EsgSiteChemical"
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    plantId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    productName: Mapped[str] = mapped_column(String, nullable=False)
    supplierName: Mapped[str] = mapped_column(String, nullable=False)
    casNumber: Mapped[str | None] = mapped_column(String, index=True)
    usage: Mapped[str] = mapped_column(String, nullable=False)  # DYEING|PRINTING|FINISHING|CLEANING|ETP|MAINTENANCE
    quantityKg: Mapped[float] = mapped_column(Float, nullable=False, default=0)
    conformance: Mapped[str] = mapped_column(String, nullable=False, default="UNSCREENED")  # CONFORMANT|NOT_FOUND|NON_CONFORMANT|NEEDS_TEST|UNSCREENED
    matchedSubstanceId: Mapped[str | None] = mapped_column(String)
    capaRef: Mapped[str | None] = mapped_column(String)
    screenedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # ZDHC conformance list match (WS4, migration 0104)
    zdhcLevel: Mapped[str | None] = mapped_column(String)
    zdhcProductId: Mapped[str | None] = mapped_column(String)
    screenNote: Mapped[str | None] = mapped_column(Text)
    # Lab result for the restricted substance in this product, judged against its group's limit (migration 0110)
    testedConcentration: Mapped[float | None] = mapped_column(Float)
    testedUnit: Mapped[str | None] = mapped_column(String)  # mg/kg unless the limit is per area
    testReportRef: Mapped[str | None] = mapped_column(String)
    testedOn: Mapped[date | None] = mapped_column(Date)
    matchedCas: Mapped[str | None] = mapped_column(String)  # the line's CAS number that fell in a group


class EsgWastewaterTest(TenantScoped, Base, IdMixin):
    """One parameter of a site's wastewater test. Pass or fail is worked out from the limits
    (``app.esg.apparel.site_checks``); ``passed`` keeps the last result for counting."""

    __tablename__ = "EsgWastewaterTest"
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    plantId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    sampleDate: Mapped[date] = mapped_column(Date, nullable=False)
    labName: Mapped[str] = mapped_column(String, nullable=False)
    parameter: Mapped[str] = mapped_column(String, nullable=False)
    value: Mapped[float] = mapped_column(Float, nullable=False)
    unit: Mapped[str] = mapped_column(String, nullable=False)
    limitValue: Mapped[float] = mapped_column(Float, nullable=False)  # the upper limit (the lower one when only that is set)
    passed: Mapped[bool] = mapped_column(Boolean, nullable=False)
    # Two-sided limits (pH has a floor), who recorded the result and from which report (migration 0110)
    limitMin: Mapped[float | None] = mapped_column(Float)
    limitMax: Mapped[float | None] = mapped_column(Float)
    recordedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    recordedById: Mapped[str | None] = mapped_column(String)
    reportRef: Mapped[str | None] = mapped_column(String)


class EsgInputCertificate(TenantScoped, Base, IdMixin):
    __tablename__ = "EsgInputCertificate"
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    partnerId: Mapped[str | None] = mapped_column(String, index=True)
    holderName: Mapped[str] = mapped_column(String, nullable=False)
    certType: Mapped[str] = mapped_column(String, nullable=False)
    certNumber: Mapped[str] = mapped_column(String, nullable=False)
    scope: Mapped[str | None] = mapped_column(String)
    validFrom: Mapped[date] = mapped_column(Date, nullable=False)
    validUntil: Mapped[date] = mapped_column(Date, nullable=False)


class EsgIssueCapa(TenantScoped, Base, IdMixin, TimestampMixin):
    """Corrective action raised from an ESG issue (chemistry non-conformance, wastewater
    exceedance, supplier contradiction). Kept inside ESG so the demo partition never writes
    into the platform CAPA register's numbering. A chemistry or wastewater source has one
    CAPA at most (unique index uq_EsgIssueCapa_source, migration 0110)."""

    __tablename__ = "EsgIssueCapa"
    # Each company numbers its own CAPAs from ESG-CAPA-0001, so the number is unique per company.
    __table_args__ = (UniqueConstraint("partition", "refNo", name="uq_EsgIssueCapa_partition_refNo"),)
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    refNo: Mapped[str] = mapped_column(String, nullable=False)
    # CHEMISTRY (sourceId: EsgSiteChemical) | WASTEWATER (sourceId: EsgWastewaterTest, one parameter) | SUPPLIER | DQ
    sourceKind: Mapped[str] = mapped_column(String, nullable=False)
    sourceId: Mapped[str] = mapped_column(String, nullable=False)
    plantId: Mapped[str | None] = mapped_column(String)
    title: Mapped[str] = mapped_column(String, nullable=False)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    ownerName: Mapped[str] = mapped_column(String, nullable=False)
    dueDate: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False, default="OPEN")


# ── materiality ─────────────────────────────────────────────────────────────
class MaterialityTopic(TenantScoped, Base, IdMixin):
    __tablename__ = "MaterialityTopic"
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    code: Mapped[str] = mapped_column(String, nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    pillar: Mapped[str] = mapped_column(String, nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    narrativeSlot: Mapped[str | None] = mapped_column(String)


class MaterialityAssessment(TenantScoped, Base, IdMixin, TimestampMixin):
    __tablename__ = "MaterialityAssessment"
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    fy: Mapped[str] = mapped_column(String, nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False, default="SURVEY_OPEN")  # SURVEY_OPEN|SCORING|APPROVED
    internalTokenHash: Mapped[str | None] = mapped_column(String)
    externalTokenHash: Mapped[str | None] = mapped_column(String)
    impactThreshold: Mapped[float] = mapped_column(Float, nullable=False, default=3.0)
    financialThreshold: Mapped[float] = mapped_column(Float, nullable=False, default=3.0)
    scoresJson: Mapped[dict | None] = mapped_column(JSON)  # topicCode -> {impact, financial, material}
    approvedById: Mapped[str | None] = mapped_column(String)
    approvedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class StakeholderSurveyResponse(Base, IdMixin):
    __tablename__ = "StakeholderSurveyResponse"
    assessmentId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    audience: Mapped[str] = mapped_column(String, nullable=False)  # INTERNAL|EXTERNAL
    stakeholderGroup: Mapped[str] = mapped_column(String, nullable=False)
    ratingsJson: Mapped[dict] = mapped_column(JSON, nullable=False)  # topicCode -> 1..5
    submittedAt: Mapped[datetime] = _ts()


# ── climate risk ────────────────────────────────────────────────────────────
class ClimateRiskSite(TenantScoped, Base, IdMixin):
    __tablename__ = "ClimateRiskSite"
    __table_args__ = (UniqueConstraint("plantId", "hazard", "scenario", name="uq_climate_site_hazard"),)
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    plantId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    hazard: Mapped[str] = mapped_column(String, nullable=False)  # FLOOD|HEAT|WATER_STRESS
    scenario: Mapped[str] = mapped_column(String, nullable=False)  # SSP2-4.5|SSP5-8.5
    horizon: Mapped[str] = mapped_column(String, nullable=False, default="2030")
    exposureScore: Mapped[float] = mapped_column(Float, nullable=False)  # 1..5
    vulnerabilityScore: Mapped[float] = mapped_column(Float, nullable=False)
    note: Mapped[str | None] = mapped_column(String)


# ── assurance ───────────────────────────────────────────────────────────────
class AssessorEngagement(TenantScoped, Base, IdMixin, TimestampMixin):
    __tablename__ = "AssessorEngagement"
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    firmName: Mapped[str] = mapped_column(String, nullable=False)
    # REASONABLE | LIMITED (assurance) or ASSESSMENT: BRSR Core may be assessed or assured
    assuranceLevel: Mapped[str] = mapped_column(String, nullable=False, default="REASONABLE")
    fy: Mapped[str] = mapped_column(String, nullable=False)
    assessorUserIds: Mapped[list] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False, default="ACTIVE")
    createdById: Mapped[str] = mapped_column(String, nullable=False)


class AssessorQuery(TenantScoped, Base, IdMixin, TimestampMixin):
    __tablename__ = "AssessorQuery"
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    engagementId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    resultCode: Mapped[str] = mapped_column(String, nullable=False)
    fy: Mapped[str] = mapped_column(String, nullable=False)
    question: Mapped[str] = mapped_column(Text, nullable=False)
    raisedById: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False, default="OPEN")  # OPEN|ANSWERED|CLOSED
    threadJson: Mapped[list] = mapped_column(JSON, nullable=False, default=list)


# ── copilot ─────────────────────────────────────────────────────────────────
class EsgAiDraft(TenantScoped, Base, IdMixin):
    __tablename__ = "EsgAiDraft"
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String, nullable=False)  # NARRATIVE|QA|EXTRACTION
    provider: Mapped[str] = mapped_column(String, nullable=False)
    prompt: Mapped[str] = mapped_column(Text, nullable=False)
    output: Mapped[str] = mapped_column(Text, nullable=False)
    citations: Mapped[list | None] = mapped_column(JSON)
    refused: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    requestedById: Mapped[str] = mapped_column(String, nullable=False)
    createdAt: Mapped[datetime] = _ts()


# ── peers ───────────────────────────────────────────────────────────────────
class PeerCompany(TenantScoped, Base, IdMixin):
    __tablename__ = "PeerCompany"
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    segment: Mapped[str] = mapped_column(String, nullable=False)
    isDemoData: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    source: Mapped[str] = mapped_column(String, nullable=False, default="SYNTHETIC")  # SYNTHETIC|XBRL


class PeerMetric(Base, IdMixin):
    __tablename__ = "PeerMetric"
    __table_args__ = (UniqueConstraint("peerId", "fy", "metricCode", name="uq_peer_metric"),)
    peerId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    fy: Mapped[str] = mapped_column(String, nullable=False)
    metricCode: Mapped[str] = mapped_column(String, nullable=False)
    value: Mapped[float] = mapped_column(Float, nullable=False)
    unit: Mapped[str] = mapped_column(String, nullable=False)


# ── legacy migration ────────────────────────────────────────────────────────
class LegacyImportTemplate(TenantScoped, Base, IdMixin, TimestampMixin):
    __tablename__ = "LegacyImportTemplate"
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    mappingJson: Mapped[dict] = mapped_column(JSON, nullable=False)  # target field -> source column
    createdById: Mapped[str] = mapped_column(String, nullable=False)


class LegacyImportBatch(TenantScoped, Base, IdMixin, TimestampMixin):
    __tablename__ = "LegacyImportBatch"
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    fileName: Mapped[str] = mapped_column(String, nullable=False)
    sha256: Mapped[str] = mapped_column(String, nullable=False)
    templateId: Mapped[str | None] = mapped_column(String)
    mappingJson: Mapped[dict | None] = mapped_column(JSON)
    columns: Mapped[list] = mapped_column(JSON, nullable=False)
    rawRowsJson: Mapped[list] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False, default="UPLOADED")  # UPLOADED|VALIDATED|IMPORTED
    rowCount: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    validCount: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    errorCount: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    importedCount: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    createdById: Mapped[str] = mapped_column(String, nullable=False)


class LegacyImportRow(Base, IdMixin):
    __tablename__ = "LegacyImportRow"
    batchId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    rowNo: Mapped[int] = mapped_column(Integer, nullable=False)
    dataJson: Mapped[dict] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)  # VALID|ERROR|IMPORTED
    errors: Mapped[list | None] = mapped_column(JSON)
    recordId: Mapped[str | None] = mapped_column(String)


class FiledDisclosureValue(TenantScoped, Base, IdMixin):
    """A figure from a previously filed report (synthetic), for reconciliation."""

    __tablename__ = "FiledDisclosureValue"
    __table_args__ = (UniqueConstraint("partition", "fy", "resultCode", name="uq_filed_value"),)
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    fy: Mapped[str] = mapped_column(String, nullable=False)
    resultCode: Mapped[str] = mapped_column(String, nullable=False)
    value: Mapped[float] = mapped_column(Float, nullable=False)
    unit: Mapped[str] = mapped_column(String, nullable=False)
    source: Mapped[str] = mapped_column(String, nullable=False, default="PREVIOUSLY_FILED_BRSR")


ESG_TABLES = [
    EsgTenantSetting, EsgSiteProfile, EsgUserSite, EsgReportingPeriod, EsgMetricDefinition,
    EsgActivityRecord, EsgDataTask, EsgEvidence, EsgEvidenceLink, EsgEvidenceAccess,
    EmissionFactorSet, EmissionFactor, EsgCalculationRun, EsgCalcResult, FrameworkDisclosure,
    DisclosureMapping, EsgNarrative, EsgDisclosureFlag, EsgDataQualityIssue, EsgRestatement,
    EsgAuditLog, EsgMission, EsgObjective, EsgTarget, EsgDecarbLever, EsgBenefitLink,
    ValueChainPartner, SupplierQuestionnaire, SupplierResponse, EsgRestrictedSubstance,
    EsgSiteChemical, EsgWastewaterTest, EsgInputCertificate, EsgIssueCapa, MaterialityTopic,
    MaterialityAssessment, StakeholderSurveyResponse, ClimateRiskSite, AssessorEngagement,
    AssessorQuery, EsgAiDraft, PeerCompany, PeerMetric, LegacyImportTemplate, LegacyImportBatch,
    LegacyImportRow, FiledDisclosureValue,
]
