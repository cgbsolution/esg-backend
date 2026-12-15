"""Supplier portal (WS7): contacts who sign in with a one-time link, versioned
questionnaires and their translations, campaigns with reminders, findings on
supplier answers, and figures other sources offer to pre-fill.

A questionnaire sent to a partner stays ``SupplierQuestionnaire``; its answers stay
``SupplierResponse``. Both gain columns in migration 0101 (see models.py).

Vocabulary of ``SupplierQuestionnaire.status``:
SENT (not started) → IN_PROGRESS (saved, not submitted) → RESPONDED (submitted,
waiting for review) → RETURNED (sent back with comments) → RESPONDED … → REVIEWED
(accepted). The names SENT, RESPONDED and REVIEWED predate the portal and are kept.
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import JSON, Boolean, Date, DateTime, Float, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.models._base import IdMixin, TenantScoped, TimestampMixin

from .models import _ts

Q_SENT, Q_IN_PROGRESS, Q_SUBMITTED, Q_RETURNED, Q_ACCEPTED = "SENT", "IN_PROGRESS", "RESPONDED", "RETURNED", "REVIEWED"
R_PENDING, R_ACCEPTED, R_RETURNED = "PENDING", "ACCEPTED", "RETURNED"
T_DRAFT, T_PUBLISHED, T_RETIRED = "DRAFT", "PUBLISHED", "RETIRED"
TR_MACHINE, TR_REVIEWED = "MACHINE_DRAFT", "REVIEWED"
C_DRAFT, C_ACTIVE, C_CLOSED = "DRAFT", "ACTIVE", "CLOSED"
LOCALES = ("en", "hi", "kn", "ta")


class EsgSupplierContact(TenantScoped, Base, IdMixin, TimestampMixin):
    """A person at a supplier who may sign in. Tied to the partner's code, which
    stays the same from one year's partner list to the next."""

    __tablename__ = "EsgSupplierContact"
    __table_args__ = (UniqueConstraint("partition", "partnerCode", "email", name="uq_esg_supplier_contact"),
                      Index("ix_esg_supplier_contact_email", "email"))
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    partnerCode: Mapped[str] = mapped_column(String, nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    email: Mapped[str] = mapped_column(String, nullable=False)  # lower case
    mobile: Mapped[str | None] = mapped_column(String)  # E.164, for the optional one-time code
    designation: Mapped[str | None] = mapped_column(String)
    locale: Mapped[str] = mapped_column(String, nullable=False, default="en")
    isActive: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    remindersOff: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    remindersOffAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    createdById: Mapped[str | None] = mapped_column(String)
    lastSignInAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class EsgSupplierLoginToken(TenantScoped, Base, IdMixin):
    """A sign-in link. Only its hash is stored. It works once, before ``expiresAt``."""

    __tablename__ = "EsgSupplierLoginToken"
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    contactId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    tokenHash: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    purpose: Mapped[str] = mapped_column(String, nullable=False, default="SIGN_IN")  # SIGN_IN|INVITE|RETURNED|REMINDER
    questionnaireId: Mapped[str | None] = mapped_column(String)  # where the link leads after signing in
    expiresAt: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    usedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    usedIp: Mapped[str | None] = mapped_column(String)
    createdAt: Mapped[datetime] = _ts()


class EsgSupplierSession(TenantScoped, Base, IdMixin):
    """A signed-in supplier contact. Only the hash of the session secret is stored."""

    __tablename__ = "EsgSupplierSession"
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    contactId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    tokenHash: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    expiresAt: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    lastSeenAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revokedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    ip: Mapped[str | None] = mapped_column(String)
    userAgent: Mapped[str | None] = mapped_column(String)
    # The optional second step: a code sent to the contact's mobile.
    otpRequired: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    otpHash: Mapped[str | None] = mapped_column(String)
    otpExpiresAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    otpAttempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    otpVerifiedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    createdAt: Mapped[datetime] = _ts()


class EsgSupplierAuthEvent(Base, IdMixin):
    """Every sign-in request, link use and code attempt, for rate limits and the record.
    Not tied to a tenant: a request arrives before anyone knows whose contact it is."""

    __tablename__ = "EsgSupplierAuthEvent"
    __table_args__ = (Index("ix_esg_supplier_auth_key", "kind", "keyHash", "createdAt"),)
    kind: Mapped[str] = mapped_column(String, nullable=False)  # REQUEST|CONSUME|OTP
    keyHash: Mapped[str] = mapped_column(String, nullable=False)  # hash of the email, IP or session
    ok: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    partition: Mapped[str | None] = mapped_column(String)
    createdAt: Mapped[datetime] = _ts()


class EsgQuestionnaireTemplate(TenantScoped, Base, IdMixin, TimestampMixin):
    """One version of a questionnaire. A sent questionnaire pins its version, so a
    later edit never changes what a supplier was asked."""

    __tablename__ = "EsgQuestionnaireTemplate"
    __table_args__ = (UniqueConstraint("partition", "code", "version", name="uq_esg_questionnaire_template"),)
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    code: Mapped[str] = mapped_column(String, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False, default=T_DRAFT)
    definitionJson: Mapped[dict] = mapped_column(JSON, nullable=False)
    note: Mapped[str | None] = mapped_column(Text)
    createdById: Mapped[str | None] = mapped_column(String)
    publishedById: Mapped[str | None] = mapped_column(String)
    publishedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class EsgTranslation(TenantScoped, Base, IdMixin, TimestampMixin):
    """Questionnaire wording in another language. English is the source and wins.
    A machine draft is shown with a note and listed for review; ``sourceHash`` marks
    a translation as out of date when the English changes."""

    __tablename__ = "EsgTranslation"
    __table_args__ = (UniqueConstraint("partition", "namespace", "key", "locale", name="uq_esg_translation"),)
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    namespace: Mapped[str] = mapped_column(String, nullable=False)  # qt:<template code>
    key: Mapped[str] = mapped_column(String, nullable=False)  # q.<code>.text, q.<code>.help, s.<code>, title …
    locale: Mapped[str] = mapped_column(String, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False, default=TR_MACHINE)
    sourceHash: Mapped[str] = mapped_column(String, nullable=False)
    aiCallId: Mapped[str | None] = mapped_column(String)
    reviewedById: Mapped[str | None] = mapped_column(String)
    reviewedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class EsgSupplierCampaign(TenantScoped, Base, IdMixin, TimestampMixin):
    __tablename__ = "EsgSupplierCampaign"
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    fy: Mapped[str] = mapped_column(String, nullable=False)
    templateCode: Mapped[str] = mapped_column(String, nullable=False)
    templateVersion: Mapped[int] = mapped_column(Integer, nullable=False)
    dueDate: Mapped[date] = mapped_column(Date, nullable=False)
    filterJson: Mapped[dict] = mapped_column(JSON, nullable=False)
    reminderDaysJson: Mapped[list] = mapped_column(JSON, nullable=False)  # days before the due date, e.g. [14, 7, 2]
    overdueEveryDays: Mapped[int] = mapped_column(Integer, nullable=False, default=7)
    managersJson: Mapped[dict | None] = mapped_column(JSON)  # partner category -> user id of the buyer or category manager
    message: Mapped[str | None] = mapped_column(Text)
    shareScorecard: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    status: Mapped[str] = mapped_column(String, nullable=False, default=C_DRAFT)
    createdById: Mapped[str] = mapped_column(String, nullable=False)
    launchedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    closedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class EsgSupplierAnomaly(TenantScoped, Base, IdMixin):
    """A finding on one supplier answer. Same life as EsgEntryAnomaly: re-scoring
    replaces open findings; overridden ones keep why they were accepted anyway."""

    __tablename__ = "EsgSupplierAnomaly"
    __table_args__ = (Index("ix_esg_supplier_anomaly_q", "questionnaireId", "status"),)
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    questionnaireId: Mapped[str] = mapped_column(String, nullable=False)
    questionCode: Mapped[str] = mapped_column(String, nullable=False)
    ruleCode: Mapped[str] = mapped_column(String, nullable=False)
    severity: Mapped[str] = mapped_column(String, nullable=False)  # BLOCK | WARN
    observed: Mapped[float | None] = mapped_column(Float)
    expectedLow: Mapped[float | None] = mapped_column(Float)
    expectedHigh: Mapped[float | None] = mapped_column(Float)
    explanation: Mapped[str] = mapped_column(Text, nullable=False)
    suggestionJson: Mapped[dict | None] = mapped_column(JSON)
    rulesVersion: Mapped[str] = mapped_column(String, nullable=False)
    computedAt: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False, default="OPEN")  # OPEN|OVERRIDDEN|CLEARED
    resolvedById: Mapped[str | None] = mapped_column(String)
    resolvedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reasonCode: Mapped[str | None] = mapped_column(String)
    justification: Mapped[str | None] = mapped_column(Text)


class EsgSupplierPrefill(TenantScoped, Base, IdMixin):
    """A figure another source offers for a supplier's answer, shown to the supplier
    to confirm or change. Higg imports (WS4) write here. Never an accepted answer."""

    __tablename__ = "EsgSupplierPrefill"
    __table_args__ = (UniqueConstraint("partition", "partnerCode", "fy", "questionCode", "source", name="uq_esg_supplier_prefill"),)
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    partnerCode: Mapped[str] = mapped_column(String, nullable=False)
    fy: Mapped[str] = mapped_column(String, nullable=False)
    questionCode: Mapped[str] = mapped_column(String, nullable=False)
    numericValue: Mapped[float | None] = mapped_column(Float)  # in the question's canonical unit
    answer: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String, nullable=False)  # HIGG_FEM | HIGG_FSLM | …
    sourceRef: Mapped[str | None] = mapped_column(String)
    verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    createdAt: Mapped[datetime] = _ts()


class EsgOutboxSms(TenantScoped, Base, IdMixin):
    """Text messages (sign-in codes). Held unless an SMS gateway is configured."""

    __tablename__ = "EsgOutboxSms"
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    toNumber: Mapped[str] = mapped_column(String, nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    template: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False, default="HELD")  # HELD|SENT|FAILED
    error: Mapped[str | None] = mapped_column(Text)
    refKind: Mapped[str | None] = mapped_column(String)
    refId: Mapped[str | None] = mapped_column(String)
    createdAt: Mapped[datetime] = _ts()
    sentAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


SUPPLIER_TABLES = [EsgSupplierContact, EsgSupplierLoginToken, EsgSupplierSession, EsgSupplierAuthEvent, EsgQuestionnaireTemplate,
                   EsgTranslation, EsgSupplierCampaign, EsgSupplierAnomaly, EsgSupplierPrefill, EsgOutboxSms]

# Columns migration 0101 adds to tables that existed before.
QUESTIONNAIRE_COLUMNS = ["templateVersion", "campaignId", "contactId", "openedAt", "startedAt", "submittedAt", "submitCount",
                         "attestName", "attestDesignation", "attestedAt", "attestIp", "reviewedById", "reviewedAt", "reviewNote",
                         "lastReminderAt", "escalatedAt"]
RESPONSE_COLUMNS = ["enteredValue", "enteredUnit", "prefillSource", "isDraft", "reviewStatus", "reviewComment", "reviewedById",
                    "reviewedAt", "updatedAt"]
OUTBOX_COLUMNS = ["headersJson", "sensitive"]
