import logging
from collections.abc import AsyncGenerator

from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from .config import settings

logger = logging.getLogger("app.db")

engine = create_async_engine(settings.database_url, pool_pre_ping=True, future=True)

AsyncSessionLocal = async_sessionmaker(
    engine, class_=AsyncSession, expire_on_commit=False
)


class Base(DeclarativeBase):
    pass


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    async with AsyncSessionLocal() as session:
        yield session


def _default_literal(column) -> str | None:
    """A SQL literal for a column's Python-side scalar default, if any."""
    default = column.default
    if default is None or not getattr(default, "is_scalar", False):
        return None
    value = default.arg
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return "'" + value.replace("'", "''") + "'"
    return None


async def _sync_missing_columns(conn: AsyncConnection) -> None:
    """Poor-man's additive migration: add any model columns missing from
    existing tables. `create_all` only creates whole tables, so new columns on
    an already-created table (e.g. messages.audio_url) would otherwise be
    missing. Postgres `ADD COLUMN IF NOT EXISTS` makes this idempotent.

    This is additive only — it never alters types or drops columns.
    """
    dialect = engine.dialect
    for table in Base.metadata.sorted_tables:
        for column in table.columns:
            if column.primary_key:
                continue
            type_sql = column.type.compile(dialect=dialect)
            ddl = (
                f'ALTER TABLE "{table.name}" '
                f'ADD COLUMN IF NOT EXISTS "{column.name}" {type_sql}'
            )
            literal = _default_literal(column)
            if literal is not None:
                ddl += f" DEFAULT {literal}"
                if not column.nullable:
                    ddl += " NOT NULL"
            await conn.exec_driver_sql(ddl)


async def init_db() -> None:
    # Import models so they're registered on the metadata before create_all.
    from . import models  # noqa: F401

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await _sync_missing_columns(conn)
    logger.info("Schema ready (tables created + columns synced)")
