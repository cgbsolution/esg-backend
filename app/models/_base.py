from datetime import datetime
from uuid import uuid4

from sqlalchemy import DateTime, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base


def gen_id() -> str:
    return uuid4().hex


class IdMixin:
    id: Mapped[str] = mapped_column(String, primary_key=True, default=gen_id)


class TimestampMixin:
    createdAt: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updatedAt: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), default=func.now(), onupdate=func.now(), nullable=False
    )


__all__ = ["Base", "IdMixin", "TimestampMixin", "gen_id"]
