"""Monthly safety return per site: the source of ESG's LTIFR figures.

A site-month with no row is UNMEASURED. The calculation engine then reports
LTIFR as "cannot be computed", never 0."""

from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.models._base import Base, IdMixin


class SafetyReturn(Base, IdMixin):
    __tablename__ = "EsgSafetyReturn"
    __table_args__ = (UniqueConstraint("plantId", "year", "month", name="uq_safety_return_period"),)

    plantId: Mapped[str] = mapped_column(ForeignKey("Plant.id"), nullable=False, index=True)
    year: Mapped[int] = mapped_column(Integer, nullable=False)
    month: Mapped[int] = mapped_column(Integer, nullable=False)
    headcount: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    employeeHours: Mapped[int] = mapped_column(Integer, nullable=False)
    contractorHours: Mapped[int] = mapped_column(Integer, nullable=False)
    ltiCount: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    mtcCount: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    rwcCount: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    facCount: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    fatalityCount: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    lostDays: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    locked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    createdAt: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
