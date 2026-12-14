"""Forward-only schema migrations.

    python -m scripts.migrate

Each step has an id and runs once, recorded in ``EsgSchemaMigration``. Every
statement is also written so that running it twice does no harm, because a
fresh database gets the current tables from ``create_all`` first. There is no
downgrade: undo a mistake with a new step.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import AsyncConnection
from sqlalchemy.schema import CreateColumn

from app.core.db import Base

Step = Callable[[AsyncConnection], Awaitable[None]]
STEPS: list[tuple[str, Step]] = []


def step(id_: str):
    def deco(fn: Step) -> Step:
        STEPS.append((id_, fn))
        return fn
    return deco


async def create_tables(conn: AsyncConnection, models: list) -> None:
    def _do(c: Connection) -> None:
        Base.metadata.create_all(c, tables=[m.__table__ for m in models], checkfirst=True)
    await conn.run_sync(_do)


async def add_columns(conn: AsyncConnection, model, names: list[str]) -> None:
    """ADD COLUMN IF NOT EXISTS, with the type and default taken from the model."""
    table = model.__table__
    for n in names:
        ddl = str(CreateColumn(table.c[n]).compile(dialect=conn.dialect)).strip()
        await conn.execute(text(f'ALTER TABLE "{table.name}" ADD COLUMN IF NOT EXISTS {ddl}'))


async def run(conn: AsyncConnection) -> list[str]:
    """Apply every step that has not run yet, in order, in the caller's transaction."""
    from ..models_platform import EsgSchemaMigration
    from . import steps  # noqa: F401  (registers the steps)

    await create_tables(conn, [EsgSchemaMigration])
    # Two servers starting together must not both migrate.
    await conn.execute(text("SELECT pg_advisory_xact_lock(hashtext('esg_schema_migration'))"))
    done = {i for (i,) in (await conn.execute(text('SELECT id FROM "EsgSchemaMigration"'))).all()}
    applied = []
    for id_, fn in STEPS:
        if id_ in done:
            continue
        await fn(conn)
        await conn.execute(text('INSERT INTO "EsgSchemaMigration" (id) VALUES (:i)'), {"i": id_})
        applied.append(id_)
    return applied
