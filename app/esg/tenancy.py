"""Tenant scoping in the data access layer.

A session is bound to one tenant as soon as the caller's tenant is known. From
then on every ORM SELECT, UPDATE and DELETE on a ``TenantScoped`` table is
filtered to that tenant, and a flush that would write another tenant's row is
refused. Routers still filter by partition themselves. This is the net under
them: a forgotten filter returns nothing instead of another company's data.

Core statements built from ``Table`` objects are not covered, so request
handlers must use the ORM.
"""

from __future__ import annotations

from contextlib import contextmanager

from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import ORMExecuteState, Session, with_loader_criteria

from app.models._base import TenantScoped
from app.models.user import User

_KEY = "esg_partition"


class CrossTenantWrite(RuntimeError):
    """A row of another tenant reached a session bound to this one."""


def bind_tenant(db: AsyncSession | Session, partition: str) -> None:
    info = db.sync_session.info if isinstance(db, AsyncSession) else db.info
    cur = info.get(_KEY)
    if cur is not None and cur != partition:
        raise CrossTenantWrite(f"Session already bound to {cur}.")
    info[_KEY] = partition


def bound_tenant(db: AsyncSession | Session) -> str | None:
    return (db.sync_session.info if isinstance(db, AsyncSession) else db.info).get(_KEY)


@contextmanager
def tenant(db: AsyncSession, partition: str):
    """Bind for a block, for jobs that visit one tenant after another."""
    info = db.sync_session.info
    before = info.get(_KEY)
    info[_KEY] = partition
    try:
        yield db
    finally:
        info[_KEY] = before


@event.listens_for(Session, "do_orm_execute")
def _filter_reads(state: ORMExecuteState) -> None:
    partition = state.session.info.get(_KEY)
    if partition is None or state.is_column_load or state.is_relationship_load:
        return
    if state.is_select or state.is_update or state.is_delete:
        state.statement = state.statement.options(
            with_loader_criteria(TenantScoped, lambda cls: cls.partition == partition, include_aliases=True))


@event.listens_for(Session, "before_flush")
def _check_writes(session: Session, *_args) -> None:
    partition = session.info.get(_KEY)
    if partition is None:
        return
    for obj in (*session.new, *session.dirty, *session.deleted):
        if isinstance(obj, TenantScoped) and obj.partition != partition:
            raise CrossTenantWrite(f"{type(obj).__name__} of {obj.partition} in a session of {partition}.")


async def tenant_user_ids(db: AsyncSession, partition: str) -> set[str]:
    """People who belong to a tenant: their home site, or any site they cover, is one of its sites."""
    from .models import EsgSiteProfile, EsgUserSite

    sites = select(EsgSiteProfile.plantId).where(EsgSiteProfile.partition == partition)
    home = {u for (u,) in (await db.execute(select(User.id).where(User.plantId.in_(sites)))).all()}
    scoped = {u for (u,) in (await db.execute(select(EsgUserSite.userId).where(EsgUserSite.plantId.in_(sites)))).all()}
    return home | scoped
