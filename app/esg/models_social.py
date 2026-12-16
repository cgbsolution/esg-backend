"""Social and governance (WS6): the policy register and the SafeOps360 feed.

``EsgPolicy`` is the company's register of policies: which BRSR principles each
covers, who owns it, when the board approved it and when it is next reviewed,
the document itself. The Section B policy matrix of the BRSR is built from it.

``EsgSafeOpsLink`` says how this company reaches its SafeOps360 instance (the
URL, the SafeOps360 tenant, the key id and the name of the secret in the secret
store — never the secret). ``EsgSafeOpsSync`` is one pull, with what it did to
each site-month and figure. ``EsgSafeOpsMonth`` is the state of each month: when
it was last confirmed, and whether the last attempt could not reach SafeOps360
(which is a blocker for closing the month, so a stale figure is never closed).

The ``MockSafeOps360*`` tables are the demo SafeOps360 instance the portal talks
to when no real one is configured: incidents, hours worked, SafeOps360's own
monthly sign-off, and whether the instance is up. They stand for the other
system's database and are reached only through its signed API.
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import JSON, Boolean, Date, DateTime, Float, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.models._base import IdMixin, TenantScoped, TimestampMixin

POLICY_ACTIVE, POLICY_RETIRED = "ACTIVE", "RETIRED"
REVIEWERS = ("DIRECTOR", "BOARD_COMMITTEE", "OTHER_COMMITTEE")
FREQUENCIES = ("ANNUALLY", "HALF_YEARLY", "QUARTERLY", "OTHER")
PRINCIPLES = tuple(f"P{i}" for i in range(1, 10))

SYNC_DONE, SYNC_PARTIAL, SYNC_UNAVAILABLE, SYNC_REFUSED, SYNC_FAILED = "DONE", "PARTIAL", "UNAVAILABLE", "REFUSED", "FAILED"
MONTH_OK, MONTH_UNAVAILABLE = "OK", "UNAVAILABLE"


class EsgPolicy(TenantScoped, Base, IdMixin, TimestampMixin):
    __tablename__ = "EsgPolicy"
    name: Mapped[str] = mapped_column(String, nullable=False)
    principles: Mapped[list] = mapped_column(JSON, nullable=False, default=list)  # ["P1", "P3"]
    ownerId: Mapped[str | None] = mapped_column(String)
    ownerFunction: Mapped[str | None] = mapped_column(String)
    boardApprovedOn: Mapped[date | None] = mapped_column(Date)
    lastReviewedOn: Mapped[date | None] = mapped_column(Date)
    nextReviewOn: Mapped[date | None] = mapped_column(Date)
    reviewedBy: Mapped[str | None] = mapped_column(String)  # REVIEWERS
    reviewFrequency: Mapped[str | None] = mapped_column(String)  # FREQUENCIES
    evidenceId: Mapped[str | None] = mapped_column(String)  # the policy document
    webLink: Mapped[str | None] = mapped_column(String)
    translatedToProcedures: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    extendsToValueChain: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    standards: Mapped[str | None] = mapped_column(Text)  # national / international codes, certifications
    independentAssessment: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    assessor: Mapped[str | None] = mapped_column(String)
    status: Mapped[str] = mapped_column(String, nullable=False, default=POLICY_ACTIVE)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    createdById: Mapped[str | None] = mapped_column(String)


class EsgSafeOpsLink(TenantScoped, Base, IdMixin, TimestampMixin):
    __tablename__ = "EsgSafeOpsLink"
    __table_args__ = (UniqueConstraint("partition", name="uq_esg_safeops_link"),)
    baseUrl: Mapped[str] = mapped_column(String, nullable=False)  # https://… or mock://safeops360
    webUrl: Mapped[str | None] = mapped_column(String)  # where an incident opens in SafeOps360
    tenantRef: Mapped[str] = mapped_column(String, nullable=False)  # the company's id in SafeOps360
    keyId: Mapped[str] = mapped_column(String, nullable=False)
    credentialsRef: Mapped[str] = mapped_column(String, nullable=False)  # secret in ESG_SO360_<REF>_SECRET
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    autoApprove: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)  # the "unchanged from approved" rule
    schedule: Mapped[str | None] = mapped_column(String, default="30 6 * * *")
    lastScheduledAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lastSyncId: Mapped[str | None] = mapped_column(String)


class EsgSafeOpsSync(TenantScoped, Base, IdMixin):
    __tablename__ = "EsgSafeOpsSync"
    trigger: Mapped[str] = mapped_column(String, nullable=False)  # MANUAL | SCHEDULE | SEED
    triggeredById: Mapped[str | None] = mapped_column(String)
    startedAt: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finishedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String, nullable=False, default="RUNNING")
    fromMonth: Mapped[date] = mapped_column(Date, nullable=False)
    toMonth: Mapped[date] = mapped_column(Date, nullable=False)
    error: Mapped[str | None] = mapped_column(Text)
    payloadSha256: Mapped[str | None] = mapped_column(String)
    countsJson: Mapped[dict | None] = mapped_column(JSON)
    outcomesJson: Mapped[list | None] = mapped_column(JSON)


class EsgSafeOpsMonth(TenantScoped, Base, IdMixin):
    __tablename__ = "EsgSafeOpsMonth"
    __table_args__ = (UniqueConstraint("partition", "periodMonth", name="uq_esg_safeops_month"),)
    periodMonth: Mapped[date] = mapped_column(Date, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)  # OK | UNAVAILABLE
    lastAttemptAt: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    lastSuccessAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lastSyncId: Mapped[str | None] = mapped_column(String)
    error: Mapped[str | None] = mapped_column(Text)
    approvedInSource: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


# ── the demo SafeOps360 instance ────────────────────────────────────────────
class MockSafeOps360Instance(TenantScoped, Base, IdMixin):
    __tablename__ = "MockSafeOps360Instance"
    __table_args__ = (UniqueConstraint("partition", name="uq_mock_so360_instance"),)
    available: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    keyId: Mapped[str] = mapped_column(String, nullable=False)


class MockSafeOps360Incident(TenantScoped, Base, IdMixin):
    __tablename__ = "MockSafeOps360Incident"
    __table_args__ = (UniqueConstraint("partition", "ref", name="uq_mock_so360_incident"),)
    ref: Mapped[str] = mapped_column(String, nullable=False)  # INC-KTW-S01-2601-003
    siteCode: Mapped[str] = mapped_column(String, nullable=False)
    occurredOn: Mapped[date] = mapped_column(Date, nullable=False)
    category: Mapped[str] = mapped_column(String, nullable=False)  # FATALITY | LTI | MTC | RWC | FAC | NEAR_MISS | PROPERTY
    personGroup: Mapped[str] = mapped_column(String, nullable=False, default="WRK")  # EMP | WRK
    employment: Mapped[str] = mapped_column(String, nullable=False, default="PERM")  # PERM | OTHER
    highConsequence: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    title: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False, default="CLOSED")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updatedAt: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class MockSafeOps360Hours(TenantScoped, Base, IdMixin):
    __tablename__ = "MockSafeOps360Hours"
    __table_args__ = (UniqueConstraint("partition", "siteCode", "periodMonth", "bucket", name="uq_mock_so360_hours"),)
    siteCode: Mapped[str] = mapped_column(String, nullable=False)
    periodMonth: Mapped[date] = mapped_column(Date, nullable=False)
    bucket: Mapped[str] = mapped_column(String, nullable=False)  # EMP_PERM | EMP_OTHER | WRK_PERM | WRK_OTHER | HS_TRAINED
    value: Mapped[float] = mapped_column(Float, nullable=False)


class MockSafeOps360Signoff(TenantScoped, Base, IdMixin):
    """SafeOps360's own approval of a site-month, with the figures it approved."""
    __tablename__ = "MockSafeOps360Signoff"
    __table_args__ = (UniqueConstraint("partition", "siteCode", "periodMonth", name="uq_mock_so360_signoff"),)
    siteCode: Mapped[str] = mapped_column(String, nullable=False)
    periodMonth: Mapped[date] = mapped_column(Date, nullable=False)
    approvedAt: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    approvedBy: Mapped[str] = mapped_column(String, nullable=False)
    figuresJson: Mapped[dict] = mapped_column(JSON, nullable=False)


SOCIAL_TABLES = [EsgPolicy, EsgSafeOpsLink, EsgSafeOpsSync, EsgSafeOpsMonth,
                 MockSafeOps360Instance, MockSafeOps360Incident, MockSafeOps360Hours, MockSafeOps360Signoff]
# Columns added to existing tables
RECORD_COLUMNS = ["sourceDetailJson"]
RESTATEMENT_COLUMNS = ["origin", "sourceRef", "sourceDetailJson", "rawPayloadHash", "groupKey"]
