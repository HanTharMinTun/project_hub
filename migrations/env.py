"""Alembic environment - asynchronous SQLAlchemy 2.0.

This project runs entirely on ``postgresql+asyncpg``.  Alembic therefore uses
:func:`sqlalchemy.ext.asyncio.async_engine_from_config` and bridges the async
connection to Alembic's synchronous API with ``connection.run_sync(...)``, so
migrations share the application's driver (no separate sync driver needed).

The URL is taken from :mod:`app.core.config` (``.env``), so credentials are
never stored in ``alembic.ini``.

Safety: this project maps an **existing** database.  Run ``alembic check`` to
verify the models match, and only add migrations for genuine schema changes.
``alembic stamp head`` is the way to mark the current schema as the baseline.
"""

from __future__ import annotations

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.ext.asyncio import async_engine_from_config

from app.core.config import settings
from app.db.base import Base

import app.models  # noqa: F401  - registers all models on Base.metadata

config = context.config

# Inject the async DSN from .env (never hardcoded in alembic.ini).
config.set_main_option("sqlalchemy.url", settings.database_url)

if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


def _configure(connection=None, *, url: str | None = None) -> None:
    """Shared ``context.configure`` options for online/offline modes."""
    context.configure(
        connection=connection,
        url=url,
        target_metadata=target_metadata,
        compare_type=True,
        compare_server_default=True,
        include_schemas=False,
        # Keep Alembic's own bookkeeping table out of autogenerate diffs.
        include_object=lambda obj, name, type_, reflected, compare_to: not (
            type_ == "table" and name == "alembic_version"
        ),
        render_as_batch=False,
    )


def run_migrations_offline() -> None:
    """Emit SQL to stdout without a live DB (``alembic upgrade --sql``)."""
    _configure(url=config.get_main_option("sqlalchemy.url"))
    with context.begin_transaction():
        context.run_migrations()


def _do_run_migrations(connection) -> None:
    """Run migrations using an already-open (sync-facing) connection."""
    _configure(connection=connection)
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    """Create an async engine and run migrations inside a connection."""
    connect_args: dict = {}
    if settings.DB_SCHEMA:
        # NOT SET in production: DB_SCHEMA is only used by the test-suite.
        connect_args["server_settings"] = {"search_path": settings.DB_SCHEMA}
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
        connect_args=connect_args,
    )

    async with connectable.connect() as connection:
        await connection.run_sync(_do_run_migrations)

    await connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
