"""Anomaly thresholds and the anomalies found on submitted entries (WS1)."""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import JSON, Boolean, Date, DateTime, Float, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.models._base import IdMixin, TenantScoped

from .models import _ts

ANY = "*"  # a threshold row that applies to every measure or every site type
AN_OPEN, AN_OVERRIDDEN, AN_CLEARED = "OPEN", "OVERRIDDEN", "CLEARED"

# Why a reviewer approved a value that a blocking check stopped.
REASON_CODES = {
    "VERIFIED_WITH_SITE": "Verified with site",
    "PLANT_SHUTDOWN": "Plant shutdown",
    "METER_REPLACED": "Meter replaced",
    "OTHER": "Other",
}


class EsgQualityRule(TenantScoped, Base, IdMixin):
    """A company's setting for one anomaly rule, optionally for one measure and/or site type.
    The most specific row wins: measure + site type, then measure, then site type, then any."""

    __tablename__ = "EsgQualityRule"
    __table_args__ = (UniqueConstraint("partition", "ruleCode", "metricCode", "siteType", name="uq_esg_quality_rule"),)
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    ruleCode: Mapped[str] = mapped_column(String, nullable=False)
    metricCode: Mapped[str] = mapped_column(String, nullable=False, default=ANY)
    siteType: Mapped[str] = mapped_column(String, nullable=False, default=ANY)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    severity: Mapped[str | None] = mapped_column(String)
    threshold: Mapped[float | None] = mapped_column(Float)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updatedById: Mapped[str | None] = mapped_column(String)
    updatedAt: Mapped[datetime] = _ts()


class EsgEntryAnomaly(TenantScoped, Base, IdMixin):
    """One finding on one ledger entry. Re-scoring replaces the open findings of
    an entry; overridden ones stay as the record of why it was approved anyway."""

    __tablename__ = "EsgEntryAnomaly"
    __table_args__ = (Index("ix_esg_anomaly_record", "recordId", "status"), Index("ix_esg_anomaly_month", "partition", "periodMonth", "severity"))
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    recordId: Mapped[str] = mapped_column(String, nullable=False)
    taskId: Mapped[str | None] = mapped_column(String)
    plantId: Mapped[str] = mapped_column(String, nullable=False)
    periodMonth: Mapped[date] = mapped_column(Date, nullable=False)
    metricCode: Mapped[str] = mapped_column(String, nullable=False)
    ruleCode: Mapped[str] = mapped_column(String, nullable=False)
    severity: Mapped[str] = mapped_column(String, nullable=False)  # BLOCK | WARN
    observed: Mapped[float | None] = mapped_column(Float)
    expectedLow: Mapped[float | None] = mapped_column(Float)
    expectedHigh: Mapped[float | None] = mapped_column(Float)
    explanation: Mapped[str] = mapped_column(Text, nullable=False)
    suggestionJson: Mapped[dict | None] = mapped_column(JSON)
    computedAt: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    rulesVersion: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False, default=AN_OPEN)
    resolvedById: Mapped[str | None] = mapped_column(String)
    resolvedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reasonCode: Mapped[str | None] = mapped_column(String)
    justification: Mapped[str | None] = mapped_column(Text)


QUALITY_TABLES = [EsgQualityRule, EsgEntryAnomaly]
