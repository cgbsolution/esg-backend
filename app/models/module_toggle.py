from sqlalchemy import Boolean, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models._base import Base, IdMixin, TimestampMixin


class EsgModuleToggle(Base, IdMixin, TimestampMixin):
    """Switches one portal module off (or back on). plantId NULL = whole company."""

    __tablename__ = "EsgModuleToggle"
    __table_args__ = (UniqueConstraint("code", "plantId", name="uq_esg_module_toggle"),)

    code: Mapped[str] = mapped_column(String, nullable=False)
    plantId: Mapped[str | None] = mapped_column(String)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
