"""Bills and invoices read by the portal (WS2A).

A document is one uploaded file. The pipeline reads it, checks it and fills
draft entries; nothing it reads is ever approved: the contributor confirms the
fields and submits, and the entries then go through the review queue.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, Float, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.models._base import IdMixin, TenantScoped, TimestampMixin

from .models import _ts

# Where a document is in the pipeline. Each step moves it one place on; FAILED keeps the reason.
DOC_UPLOADED, DOC_PAGED, DOC_CLASSIFIED, DOC_EXTRACTED, DOC_VALIDATED, DOC_DRAFTED, DOC_CONFIRMED, DOC_FAILED = (
    "UPLOADED", "PAGED", "CLASSIFIED", "EXTRACTED", "VALIDATED", "DRAFTED", "CONFIRMED", "FAILED")
DOC_BUSY = (DOC_UPLOADED, DOC_PAGED, DOC_CLASSIFIED, DOC_EXTRACTED, DOC_VALIDATED)
CHANNELS = ("WEB", "CAMERA", "EMAIL")
METER_KINDS = ("ELECTRICITY", "OPEN_ACCESS", "WATER", "GAS")


class EsgDocument(TenantScoped, Base, IdMixin, TimestampMixin):
    __tablename__ = "EsgDocument"
    __table_args__ = (Index("ix_esg_document_sha", "partition", "sha256"), Index("ix_esg_document_user", "partition", "uploadedById", "createdAt"))
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    evidenceId: Mapped[str] = mapped_column(String, nullable=False)
    sha256: Mapped[str] = mapped_column(String, nullable=False)
    mimeType: Mapped[str] = mapped_column(String, nullable=False)
    originalName: Mapped[str] = mapped_column(String, nullable=False)
    channel: Mapped[str] = mapped_column(String, nullable=False, default="WEB")
    senderEmail: Mapped[str | None] = mapped_column(String)
    uploadedById: Mapped[str] = mapped_column(String, nullable=False)
    plantId: Mapped[str | None] = mapped_column(String)  # chosen at upload, or found from the meter number
    status: Mapped[str] = mapped_column(String, nullable=False, default=DOC_UPLOADED)
    error: Mapped[str | None] = mapped_column(Text)
    errorCode: Mapped[str | None] = mapped_column(String)
    run: Mapped[int] = mapped_column(Integer, nullable=False, default=1)  # bumped by "read again"
    pageCount: Mapped[int | None] = mapped_column(Integer)
    pagesRead: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # counted against the monthly cap
    pagesJson: Mapped[list | None] = mapped_column(JSON)  # [{n, key, width, height}] page images
    docType: Mapped[str | None] = mapped_column(String)
    docTypeChosen: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)  # set by a person, not the classifier
    issuer: Mapped[str | None] = mapped_column(String)
    siteHint: Mapped[str | None] = mapped_column(String)
    classifyConfidence: Mapped[float | None] = mapped_column(Float)
    provider: Mapped[str | None] = mapped_column(String)
    model: Mapped[str | None] = mapped_column(String)
    promptVersions: Mapped[dict | None] = mapped_column(JSON)  # {"classify": "intake.classify@1", "extract": "..."}
    aiCallIds: Mapped[list | None] = mapped_column(JSON)
    fieldsJson: Mapped[dict | None] = mapped_column(JSON)  # {name: {value, unit, confidence, page, bbox, original?, corrected?, checked?}}
    todJson: Mapped[list | None] = mapped_column(JSON)  # [{slot, value, confidence, page, bbox}]
    checksJson: Mapped[list | None] = mapped_column(JSON)  # [{code, level, message}]
    targetsJson: Mapped[list | None] = mapped_column(JSON)  # what the document says per measure, before splitting
    draftsJson: Mapped[list | None] = mapped_column(JSON)  # [{metricCode, month, days, value, taskId, state, ...}]
    confirmedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    confirmedById: Mapped[str | None] = mapped_column(String)


class EsgExtractionField(TenantScoped, Base, IdMixin):
    """One field as read and as confirmed: the accuracy dashboard counts these."""

    __tablename__ = "EsgExtractionField"
    __table_args__ = (Index("ix_esg_extraction_type", "partition", "docType", "issuer"),)
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    documentId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    docType: Mapped[str] = mapped_column(String, nullable=False)
    issuer: Mapped[str | None] = mapped_column(String)
    field: Mapped[str] = mapped_column(String, nullable=False)
    extracted: Mapped[str | None] = mapped_column(String)
    final: Mapped[str | None] = mapped_column(String)
    confidence: Mapped[float | None] = mapped_column(Float)
    edited: Mapped[bool] = mapped_column(Boolean, nullable=False)
    provider: Mapped[str | None] = mapped_column(String)
    promptVersion: Mapped[str | None] = mapped_column(String)
    confirmedById: Mapped[str] = mapped_column(String, nullable=False)
    confirmedAt: Mapped[datetime] = _ts()


class EsgSiteMeter(TenantScoped, Base, IdMixin, TimestampMixin):
    """A utility account or meter of a site, so a bill can be matched to its site."""

    __tablename__ = "EsgSiteMeter"
    __table_args__ = (UniqueConstraint("partition", "kind", "accountNo", name="uq_esg_site_meter"),)
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    plantId: Mapped[str] = mapped_column(String, nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False)  # METER_KINDS
    issuer: Mapped[str | None] = mapped_column(String)
    accountNo: Mapped[str] = mapped_column(String, nullable=False)  # consumer / RR / account number, as printed
    meterNo: Mapped[str | None] = mapped_column(String)
    label: Mapped[str | None] = mapped_column(String)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


INTAKE_TABLES = [EsgDocument, EsgExtractionField, EsgSiteMeter]
