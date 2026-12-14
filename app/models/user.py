from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models._base import Base, IdMixin, TimestampMixin


class User(Base, IdMixin):
    __tablename__ = "User"

    email: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    passwordHash: Mapped[str] = mapped_column(String, nullable=False)
    role: Mapped[str] = mapped_column(String, nullable=False)  # primary role code; access comes from UserRole
    plantId: Mapped[str | None] = mapped_column(ForeignKey("Plant.id"))
    designation: Mapped[str | None] = mapped_column(String)
    department: Mapped[str | None] = mapped_column(String)
    isActive: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    createdAt: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Role(Base, IdMixin, TimestampMixin):
    __tablename__ = "Role"

    code: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String, nullable=False)
    description: Mapped[str | None] = mapped_column(String)
    isActive: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    sortOrder: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    defaultLanding: Mapped[str | None] = mapped_column(String)


class UserRole(Base, IdMixin):
    __tablename__ = "UserRole"
    __table_args__ = (UniqueConstraint("userId", "roleId", name="uq_user_role"),)

    userId: Mapped[str] = mapped_column(ForeignKey("User.id", ondelete="CASCADE"), nullable=False, index=True)
    roleId: Mapped[str] = mapped_column(ForeignKey("Role.id", ondelete="CASCADE"), nullable=False, index=True)
    validTo: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    assignedAt: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    role: Mapped[Role] = relationship()


class Permission(Base, IdMixin):
    __tablename__ = "Permission"

    code: Mapped[str] = mapped_column(String, unique=True, nullable=False)
    module: Mapped[str] = mapped_column(String, nullable=False)
    action: Mapped[str] = mapped_column(String, nullable=False)
    description: Mapped[str | None] = mapped_column(String)


class RolePermission(Base, IdMixin):
    __tablename__ = "RolePermission"
    __table_args__ = (UniqueConstraint("roleId", "permissionId", name="uq_role_permission"),)

    roleId: Mapped[str] = mapped_column(ForeignKey("Role.id", ondelete="CASCADE"), nullable=False, index=True)
    permissionId: Mapped[str] = mapped_column(ForeignKey("Permission.id", ondelete="CASCADE"), nullable=False, index=True)
