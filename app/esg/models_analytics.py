"""Analytics (WS8): abatement projects for the cost curve, saved scenarios, cited
benchmarks, and the Copilot's conversation turns. Created by migration 0102.

Nothing here feeds the calculation engine. Projects and scenarios are plans; the
figures they start from are read from an issued run and named by its hash.
"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import JSON, Boolean, Date, DateTime, Float, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.models._base import IdMixin, TenantScoped, TimestampMixin

from .models import _ts

LEVERS = {
    "SOLAR_ROOFTOP": "Rooftop solar",
    "RE_PPA": "Renewable power purchase",
    "FUEL_SWITCH": "Boiler fuel switch",
    "EFFICIENCY": "Energy efficiency",
    "HEAT_RECOVERY": "Heat recovery",
    "WATER_REUSE": "Water reuse",
    "LOGISTICS": "Logistics",
    "OTHER": "Other",
}
PROJECT_STATUSES = ("IDEA", "PLANNED", "APPROVED", "IN_PROGRESS", "DONE", "DROPPED")
ABATEMENT_UNITS = ("tCO2e", "kL", "GJ")
SCOPES = ("S1", "S2", "S3")
STATISTICS = {"MEDIAN": "Median", "AVERAGE": "Average", "TOP_QUARTILE": "Top quartile", "BEST": "Best in set", "VALUE": "Reported value"}


class EsgAbatementProject(TenantScoped, Base, IdMixin, TimestampMixin):
    """A way to cut emissions, energy or water, with what it costs. The annual abatement is the
    project's own estimate; savings count towards a mission only through a validated benefit."""

    __tablename__ = "EsgAbatementProject"
    __table_args__ = (UniqueConstraint("partition", "code", name="uq_esg_abatement_project"),)
    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    code: Mapped[str] = mapped_column(String, nullable=False)  # P-001
    name: Mapped[str] = mapped_column(String, nullable=False)
    lever: Mapped[str] = mapped_column(String, nullable=False)  # LEVERS
    plantId: Mapped[str | None] = mapped_column(String)  # None: company-wide
    scope: Mapped[str | None] = mapped_column(String)  # S1|S2|S3 for tCO2e projects
    capexInr: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    opexDeltaInr: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)  # a year; negative saves money
    annualAbatement: Mapped[float] = mapped_column(Float, nullable=False)
    abatementUnit: Mapped[str] = mapped_column(String, nullable=False, default="tCO2e")
    lifetimeYears: Mapped[int] = mapped_column(Integer, nullable=False)
    startYear: Mapped[int] = mapped_column(Integer, nullable=False)  # first financial year, by the calendar year it starts in
    status: Mapped[str] = mapped_column(String, nullable=False, default="IDEA")
    objectiveId: Mapped[str | None] = mapped_column(String)  # EsgObjective
    benefitId: Mapped[str | None] = mapped_column(String)  # EsgBenefit: the savings claimed and validated
    source: Mapped[str] = mapped_column(String, nullable=False, default="MANUAL")  # MANUAL|SEED
    needsSourceCheck: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    note: Mapped[str | None] = mapped_column(Text)
    createdById: Mapped[str | None] = mapped_column(String)
    updatedById: Mapped[str | None] = mapped_column(String)


class EsgScenario(TenantScoped, Base, IdMixin, TimestampMixin):
    """A projection from one issued run. The same inputs always give the same outputs: both are
    hashed, and opening a scenario recomputes it to show that they still match."""

    __tablename__ = "EsgScenario"
    __table_args__ = (Index("ix_esg_scenario_partition_created", "partition", "createdAt"),)
    partition: Mapped[str] = mapped_column(String, nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    description: Mapped[str | None] = mapped_column(Text)
    baseRunId: Mapped[str] = mapped_column(String, nullable=False)
    baseRunHash: Mapped[str | None] = mapped_column(String)  # the run's outputsHash
    baseFy: Mapped[str] = mapped_column(String, nullable=False)
    horizonYear: Mapped[int] = mapped_column(Integer, nullable=False)  # 2030 or 2035: the year the last financial year ends
    assumptions: Mapped[dict] = mapped_column(JSON, nullable=False)
    inputs: Mapped[dict] = mapped_column(JSON, nullable=False)  # base figures, projects and targets as used
    inputsHash: Mapped[str] = mapped_column(String, nullable=False)
    outputs: Mapped[dict] = mapped_column(JSON, nullable=False)
    outputsHash: Mapped[str] = mapped_column(String, nullable=False)
    engineVersion: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    inBoardPack: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    archivedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    createdById: Mapped[str | None] = mapped_column(String)


class EsgBenchmark(TenantScoped, Base, IdMixin, TimestampMixin):
    """One published peer figure. Without a source, a year and a peer set it is not stored."""

    __tablename__ = "EsgBenchmark"
    __table_args__ = (Index("ix_esg_benchmark_metric", "partition", "metricCode"),)
    partition: Mapped[str] = mapped_column(String, nullable=False)
    metricCode: Mapped[str] = mapped_column(String, nullable=False)  # a calculation result code
    value: Mapped[float] = mapped_column(Float, nullable=False)
    unit: Mapped[str] = mapped_column(String, nullable=False)
    statistic: Mapped[str] = mapped_column(String, nullable=False, default="MEDIAN")  # STATISTICS
    periodLabel: Mapped[str] = mapped_column(String, nullable=False)  # the year the figure describes
    peerSet: Mapped[str] = mapped_column(Text, nullable=False)  # who is in the comparison, in words
    peerCount: Mapped[int | None] = mapped_column(Integer)
    publisher: Mapped[str] = mapped_column(String, nullable=False)
    title: Mapped[str] = mapped_column(String, nullable=False)
    publicationYear: Mapped[int] = mapped_column(Integer, nullable=False)
    url: Mapped[str | None] = mapped_column(String)
    locator: Mapped[str | None] = mapped_column(String)  # page, table or figure
    accessedOn: Mapped[date | None] = mapped_column(Date)
    needsSourceCheck: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    note: Mapped[str | None] = mapped_column(Text)
    createdById: Mapped[str | None] = mapped_column(String)


class EsgCopilotTurn(TenantScoped, Base, IdMixin):
    """One question and its answer. The answer is stored as shown, after numbers no tool
    returned were taken out; what was taken out is kept beside it."""

    __tablename__ = "EsgCopilotTurn"
    __table_args__ = (Index("ix_esg_copilot_turn_conversation", "partition", "conversationId", "createdAt"),)
    partition: Mapped[str] = mapped_column(String, nullable=False)
    conversationId: Mapped[str] = mapped_column(String, nullable=False)
    userId: Mapped[str | None] = mapped_column(String)
    question: Mapped[str] = mapped_column(Text, nullable=False)
    answer: Mapped[str] = mapped_column(Text, nullable=False)
    draft: Mapped[str | None] = mapped_column(Text)  # the model's text before the check, when the check changed it
    citations: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    tools: Mapped[list] = mapped_column(JSON, nullable=False, default=list)  # name, input, how many facts came back
    removed: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    provider: Mapped[str] = mapped_column(String, nullable=False)
    aiCallId: Mapped[str | None] = mapped_column(String)
    status: Mapped[str] = mapped_column(String, nullable=False, default="OK")  # OK|ERROR
    createdAt: Mapped[datetime] = _ts()


ANALYTICS_TABLES = [EsgAbatementProject, EsgScenario, EsgBenchmark, EsgCopilotTurn]
