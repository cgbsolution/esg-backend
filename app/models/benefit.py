"""ESG benefit register (decision D5): an improvement project, the saving it
claims, and who validated it. Only VALIDATED rows count toward a mission."""

from datetime import datetime

from sqlalchemy import DateTime, Float, ForeignKey, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models._base import Base, IdMixin, TimestampMixin

PENDING, VALIDATED, REJECTED = "PENDING_VALIDATION", "VALIDATED", "REJECTED"


class EsgBenefit(Base, IdMixin, TimestampMixin):
    __tablename__ = "EsgBenefit"
    __table_args__ = (UniqueConstraint("partition", "projectNo", name="uq_esg_benefit_project"),)

    partition: Mapped[str] = mapped_column(String, nullable=False, index=True)
    projectNo: Mapped[str] = mapped_column(String, nullable=False)
    title: Mapped[str] = mapped_column(String, nullable=False)
    plantId: Mapped[str] = mapped_column(ForeignKey("Plant.id"), nullable=False, index=True)
    siteName: Mapped[str] = mapped_column(String, nullable=False)
    unit: Mapped[str] = mapped_column(String, nullable=False)
    projectedValue: Mapped[float] = mapped_column(Float, nullable=False)  # claimed, per year
    realizedValue: Mapped[float | None] = mapped_column(Float)  # measured after implementation
    valueInr: Mapped[float | None] = mapped_column(Float)
    implementedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String, nullable=False, default=PENDING)
    validationNote: Mapped[str | None] = mapped_column(String)
    createdById: Mapped[str] = mapped_column(ForeignKey("User.id"), nullable=False)
    validatedById: Mapped[str | None] = mapped_column(ForeignKey("User.id"))
    validatedAt: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


def validation_blockers(b: EsgBenefit, actor_id: str) -> list[str]:
    """Why this person may not validate this benefit; empty means they may.
    The separation-of-duties rule: whoever recorded a saving cannot confirm it."""
    if b.status != PENDING:
        return [f"This benefit has already been {b.status.lower()}."]
    if actor_id == b.createdById:
        return ["The benefit must be validated by someone other than the person who recorded it."]
    return []
