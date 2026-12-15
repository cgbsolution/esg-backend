"""Connectors (WS2B): scheduled and pushed feeds from ERP, HR and meter systems.

A connector fetches rows from a source (an SFTP folder, an HTTPS or OData
endpoint, a pushed webhook, an uploaded Excel template) and maps them with a
versioned mapping template onto site, metric, period, value and unit. Every
run leaves an ``EsgConnectorRun`` and one ``EsgConnectorRow`` per source row,
accepted or rejected with its reasons. Accepted rows are totalled per site,
metric and period and filed as *submitted* entries for the review queue; a
connector never approves anything.

Credentials are never stored here: ``credentialsRef`` names a secret held in
the environment or the secret store.
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import JSON, Boolean, Date, DateTime, Float, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.models._base import IdMixin, TenantScoped, TimestampMixin

KINDS = ("sftp_csv", "https_pull", "webhook_push", "excel_template", "odata")
CONN_DRAFT, CONN_ACTIVE, CONN_PAUSED = "DRAFT", "ACTIVE", "PAUSED"
CONN_STATUSES = (CONN_DRAFT, CONN_ACTIVE, CONN_PAUSED)
FAMILIES = ("ERP", "HRMS", "METER", "CUSTOM")
TPL_DRAFT, TPL_PUBLISHED, TPL_RETIRED = "DRAFT", "PUBLISHED", "RETIRED"
RUN_RUNNING, RUN_DONE, RUN_PARTIAL, RUN_FAILED = "RUNNING", "DONE", "PARTIAL", "FAILED"
TRIGGERS = ("SCHEDULE", "MANUAL", "UPLOAD", "WEBHOOK", "SETTLE")
ROW_ACCEPTED, ROW_REJECTED, ROW_DUPLICATE, ROW_SKIPPED = "ACCEPTED", "REJECTED", "DUPLICATE", "SKIPPED"


def maker_id(connector_id: str) -> str:
    """The maker recorded on entries a connector files: the connector itself, not a person,
    so whoever reviews them is never "approving their own entry"."""
    return f"connector:{connector_id}"


class EsgMappingTemplate(TenantScoped, Base, IdMixin, TimestampMixin):
    """A named mapping, e.g. "ERP diesel GRN". Its content lives in versions."""

    __tablename__ = "EsgMappingTemplate"
    __table_args__ = (UniqueConstraint("partition", "name", name="uq_esg_mapping_template"),)
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    family: Mapped[str] = mapped_column(String, nullable=False, default="CUSTOM")  # FAMILIES
    libraryKey: Mapped[str | None] = mapped_column(String)  # set when made from a pre-built template
    description: Mapped[str | None] = mapped_column(Text)
    createdById: Mapped[str | None] = mapped_column(String)


class EsgMappingTemplateVersion(TenantScoped, Base, IdMixin):
    """One version of a template. Published versions never change; an edit makes a new version.
    A version can be published only after a preview of a sample file has been run on it."""

    __tablename__ = "EsgMappingTemplateVersion"
    __table_args__ = (UniqueConstraint("templateId", "version", name="uq_esg_mapping_template_version"),)
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    templateId: Mapped[str] = mapped_column(String, nullable=False, index=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False, default=TPL_DRAFT)
    specJson: Mapped[dict] = mapped_column(JSON, nullable=False)
    note: Mapped[str | None] = mapped_column(Text)
    previewJson: Mapped[dict | None] = mapped_column(JSON)  # summary of the last preview: file hash, rows, errors
    createdById: Mapped[str | None] = mapped_column(String)
    createdAt: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    publishedById: Mapped[str | None] = mapped_column(String)
    publishedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class EsgConnector(TenantScoped, Base, IdMixin, TimestampMixin):
    __tablename__ = "EsgConnector"
    __table_args__ = (UniqueConstraint("partition", "name", name="uq_esg_connector"),
                      UniqueConstraint("hookId", name="uq_esg_connector_hook"))
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String, nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False)  # KINDS
    status: Mapped[str] = mapped_column(String, nullable=False, default=CONN_DRAFT)
    templateId: Mapped[str] = mapped_column(String, nullable=False)
    configJson: Mapped[dict | None] = mapped_column(JSON)  # host, path, file pattern, URL, entity... never a secret
    credentialsRef: Mapped[str | None] = mapped_column(String)  # name of a secret: ESG_CONN_<REF>_*
    schedule: Mapped[str | None] = mapped_column(String)  # cron, India time
    hookId: Mapped[str | None] = mapped_column(String)  # public part of the webhook URL
    ownerId: Mapped[str | None] = mapped_column(String)  # told when a run fails, with the sustainability lead
    lastRunId: Mapped[str | None] = mapped_column(String)
    lastRunAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lastRunStatus: Mapped[str | None] = mapped_column(String)
    lastScheduledAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))  # schedule slot last started
    failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # consecutive failed runs
    createdById: Mapped[str | None] = mapped_column(String)


class EsgConnectorRun(TenantScoped, Base, IdMixin):
    __tablename__ = "EsgConnectorRun"
    __table_args__ = (Index("ix_esg_connector_run", "connectorId", "startedAt"),
                      UniqueConstraint("connectorId", "idempotencyKey", name="uq_esg_connector_run_key"))
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    connectorId: Mapped[str] = mapped_column(String, nullable=False)
    templateVersionId: Mapped[str | None] = mapped_column(String)  # pinned when the run starts
    templateVersion: Mapped[int | None] = mapped_column(Integer)
    trigger: Mapped[str] = mapped_column(String, nullable=False)  # TRIGGERS
    triggeredById: Mapped[str | None] = mapped_column(String)
    idempotencyKey: Mapped[str | None] = mapped_column(String)
    status: Mapped[str] = mapped_column(String, nullable=False, default=RUN_RUNNING)
    attempt: Mapped[int] = mapped_column(Integer, nullable=False, default=0)  # tries so far
    sourceName: Mapped[str | None] = mapped_column(String)  # file name or URL path read
    rawSha256: Mapped[str | None] = mapped_column(String)
    rawStorageKey: Mapped[str | None] = mapped_column(String)
    filesJson: Mapped[list | None] = mapped_column(JSON)  # each file read: name, tag, sha256, storage key, rows
    rowsRead: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rowsAccepted: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rowsRejected: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rowsDuplicate: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rowsSkipped: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    reasonsJson: Mapped[dict | None] = mapped_column(JSON)  # rejection code -> rows
    filedJson: Mapped[list | None] = mapped_column(JSON)  # what happened to each site/metric/period total
    error: Mapped[str | None] = mapped_column(Text)
    startedAt: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finishedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class EsgConnectorRow(TenantScoped, Base, IdMixin):
    """One source row. ``rowHash`` makes runs idempotent: a row already accepted by the
    connector is counted as a duplicate and never added twice."""

    __tablename__ = "EsgConnectorRow"
    __table_args__ = (Index("ix_esg_connector_row_hash", "connectorId", "rowHash"),
                      Index("ix_esg_connector_row_group", "connectorId", "plantId", "metricCode", "periodMonth"),
                      Index("ix_esg_connector_row_run", "runId", "rowNo"))
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    connectorId: Mapped[str] = mapped_column(String, nullable=False)
    runId: Mapped[str] = mapped_column(String, nullable=False)
    rowNo: Mapped[int] = mapped_column(Integer, nullable=False)
    rowHash: Mapped[str] = mapped_column(String, nullable=False)
    status: Mapped[str] = mapped_column(String, nullable=False)
    rawJson: Mapped[dict] = mapped_column(JSON, nullable=False)
    errorsJson: Mapped[list | None] = mapped_column(JSON)
    plantId: Mapped[str | None] = mapped_column(String)
    metricCode: Mapped[str | None] = mapped_column(String)
    periodMonth: Mapped[date | None] = mapped_column(Date)  # the entry's month: the month, quarter end or March of the FY
    observedOn: Mapped[date | None] = mapped_column(Date)  # the row's own date
    value: Mapped[float | None] = mapped_column(Float)  # in the metric's unit, after transforms
    unit: Mapped[str | None] = mapped_column(String)
    sourceValue: Mapped[float | None] = mapped_column(Float)
    sourceUnit: Mapped[str | None] = mapped_column(String)
    recordId: Mapped[str | None] = mapped_column(String)  # the entry it was filed into
    filed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


CONNECTOR_TABLES = [EsgMappingTemplate, EsgMappingTemplateVersion, EsgConnector, EsgConnectorRun, EsgConnectorRow]
