"""Tables shared by every gap-closure workstream: feature flags, job runs, AI
calls, notifications, run manifests and the migration record."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, Float, Index, Integer, LargeBinary, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.models._base import IdMixin, TenantScoped, TimestampMixin

from .models import _ts


class EsgSchemaMigration(Base):
    """One row per migration that has run. Forward only."""

    __tablename__ = "EsgSchemaMigration"
    id: Mapped[str] = mapped_column(String, primary_key=True)
    appliedAt: Mapped[datetime] = _ts()


class EsgFeatureFlag(TenantScoped, Base, IdMixin, TimestampMixin):
    __tablename__ = "EsgFeatureFlag"
    __table_args__ = (UniqueConstraint("partition", "code", name="uq_esg_feature_flag"),)
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    code: Mapped[str] = mapped_column(String, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    updatedById: Mapped[str | None] = mapped_column(String)


class EsgRunManifest(TenantScoped, Base):
    """The exact inputs of a calculation run, so it can always be re-run as it was."""

    __tablename__ = "EsgRunManifest"
    runId: Mapped[str] = mapped_column(String, primary_key=True)
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    payload: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)  # zlib-compressed JSON
    createdAt: Mapped[datetime] = _ts()


class EsgJobRun(Base, IdMixin):
    """One execution of a background job. ``partition`` is empty for a job that covers every tenant."""

    __tablename__ = "EsgJobRun"
    __table_args__ = (Index("ix_esg_job_run_job", "job", "startedAt"),)
    partition: Mapped[str | None] = mapped_column(String, index=True)
    job: Mapped[str] = mapped_column(String, nullable=False)
    idempotencyKey: Mapped[str | None] = mapped_column(String, unique=True)
    payloadJson: Mapped[dict | None] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String, nullable=False, default="RUNNING")  # RUNNING|DONE|FAILED
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    resultJson: Mapped[dict | None] = mapped_column(JSON)
    error: Mapped[str | None] = mapped_column(Text)
    dueAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    startedAt: Mapped[datetime] = _ts()
    finishedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class EsgAiCall(TenantScoped, Base, IdMixin):
    """Every call to a model. Documents are referenced by hash, never stored here."""

    __tablename__ = "EsgAiCall"
    __table_args__ = (Index("ix_esg_ai_call_tenant_time", "partition", "createdAt"),)
    partition: Mapped[str] = mapped_column(String, nullable=False)
    purpose: Mapped[str] = mapped_column(String, nullable=False)
    provider: Mapped[str] = mapped_column(String, nullable=False)
    model: Mapped[str] = mapped_column(String, nullable=False)
    promptVersion: Mapped[str] = mapped_column(String, nullable=False)
    inputHash: Mapped[str] = mapped_column(String, nullable=False)
    outputJson: Mapped[dict | None] = mapped_column(JSON)
    latencyMs: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    inputTokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    outputTokens: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    pages: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String, nullable=False, default="OK")  # OK|ERROR|REJECTED
    error: Mapped[str | None] = mapped_column(Text)
    refKind: Mapped[str | None] = mapped_column(String)
    refId: Mapped[str | None] = mapped_column(String, index=True)
    userId: Mapped[str | None] = mapped_column(String)
    createdAt: Mapped[datetime] = _ts()


class EsgNotification(TenantScoped, Base, IdMixin):
    """In-app message, with the state of the matching email when one is sent."""

    __tablename__ = "EsgNotification"
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    userId: Mapped[str | None] = mapped_column(String, index=True)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    title: Mapped[str] = mapped_column(String, nullable=False)
    body: Mapped[str | None] = mapped_column(Text)
    href: Mapped[str | None] = mapped_column(String)
    readAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    createdAt: Mapped[datetime] = _ts()


class EsgOutboxEmail(TenantScoped, Base, IdMixin):
    """Transactional email. Nothing leaves the machine unless a mail provider is configured."""

    __tablename__ = "EsgOutboxEmail"
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    toAddress: Mapped[str] = mapped_column(String, nullable=False)
    template: Mapped[str] = mapped_column(String, nullable=False)
    locale: Mapped[str] = mapped_column(String, nullable=False, default="en")
    subject: Mapped[str] = mapped_column(String, nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    refKind: Mapped[str | None] = mapped_column(String)
    refId: Mapped[str | None] = mapped_column(String, index=True)
    dedupeKey: Mapped[str | None] = mapped_column(String, unique=True)
    status: Mapped[str] = mapped_column(String, nullable=False, default="HELD")  # HELD|SENT|FAILED
    error: Mapped[str | None] = mapped_column(Text)
    scheduledFor: Mapped[datetime] = _ts()
    sentAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    createdAt: Mapped[datetime] = _ts()
    headersJson: Mapped[dict | None] = mapped_column(JSON)  # e.g. List-Unsubscribe
    # Holds a sign-in link: the body is blanked once the message has gone.
    sensitive: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default="false")


class EsgParameter(TenantScoped, Base, IdMixin, TimestampMixin):
    """A cited, versioned number the company chooses: PPP factor, discount rate, display limits."""

    __tablename__ = "EsgParameter"
    __table_args__ = (UniqueConstraint("partition", "code", "version", name="uq_esg_parameter_version"),)
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    code: Mapped[str] = mapped_column(String, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    value: Mapped[float | None] = mapped_column(Float)
    unit: Mapped[str] = mapped_column(String, nullable=False)
    source: Mapped[str | None] = mapped_column(String)
    sourceYear: Mapped[str | None] = mapped_column(String)
    status: Mapped[str] = mapped_column(String, nullable=False, default="needs_source_check")  # verified|needs_source_check
    note: Mapped[str | None] = mapped_column(Text)
    isCurrent: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    createdById: Mapped[str | None] = mapped_column(String)


PLATFORM_TABLES = [EsgSchemaMigration, EsgFeatureFlag, EsgRunManifest, EsgJobRun, EsgAiCall, EsgNotification, EsgOutboxEmail, EsgParameter]
