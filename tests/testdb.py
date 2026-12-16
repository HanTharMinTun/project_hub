"""Isolated, disposable database environment for the test-suite.

Why not a second database?
--------------------------
The application user (``project_hub_user``) is not allowed to ``CREATE
DATABASE`` and the production database must never be touched.  PostgreSQL does
let us create an **isolated schema** though, and asyncpg accepts a session
``search_path`` (see ``Settings.DB_SCHEMA``), so the whole suite can run against
``test_project_hub`` with unqualified table names resolving there.

What this module does - once per test session:

1. connects to the ``postgres`` maintenance database;
2. (re)creates the schema ``test_project_hub`` - **dropping only that schema**,
   never ``public`` and never the database itself;
3. builds the eight application tables from the SQLAlchemy metadata (the
   ``database.sql`` DDL, expressed in Python);
4. points ``app.core.config.settings`` + ``app.db.session`` at the schema.

Teardown drops the schema again.  Nothing outside ``test_project_hub`` is ever
written to or deleted.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.core.config import settings
from app.db.base import Base
import app.db.session as db_session_module
import app.models  # noqa: F401  - registers every table on Base.metadata

#: Everything the suite may create lives inside this schema.
TEST_SCHEMA = "test_project_hub"


def _is_safe_schema_name(name: str) -> bool:
    return bool(name) and name.replace("_", "").isalnum() and name != "public"


def _quote(name: str) -> str:
    """Quote a schema identifier (never trust interpolated names)."""
    return '"' + name.replace('"', '""') + '"'


@dataclass
class TestDatabase:
    """Handle to the isolated test schema used by the suite."""

    schema: str
    engine: AsyncEngine
    session_factory: async_sessionmaker[AsyncSession]

    def url(self) -> str:
        return settings._dsn(settings.POSTGRES_DB, search_path=self.schema)


async def _admin_execute(sql: str, *, fetch: bool = False) -> Any:
    """Run one statement on the maintenance connection (autocommit)."""
    engine = create_async_engine(settings.database_url_without_db, isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as conn:
            result = await conn.exec_driver_sql(sql)
            return result.scalars().all() if fetch else None
    finally:
        await engine.dispose()


async def purge_stale_test_schemas(pattern: str = "test\\_%") -> list[str]:
    """Drop ``test_*`` schemas left behind by a hard-aborted run.

    Only schema *names* matching the test-SCHEMA naming convention are touched;
    ``public`` and every other schema are never candidates.
    """
    rows = await _admin_execute(
        "SELECT nspname FROM pg_namespace "
        f"WHERE nspname LIKE '{pattern}' AND nspname <> 'public'",
        fetch=True,
    )
    dropped: list[str] = []
    for name in rows:
        if _is_safe_schema_name(str(name)):
            await _admin_execute(f"DROP SCHEMA IF EXISTS {_quote(str(name))} CASCADE")
            dropped.append(str(name))
    return dropped


def build_engine(url: str) -> AsyncEngine:
    """NullPool engine pinned to ``settings.DB_SCHEMA`` via ``connect_args``.

    asyncpg wants ``server_settings`` as a dict, so the schema is applied to
    every new connection (never through the URL).  NullPool means connections are
    opened on - and closed by - the loop that uses them.
    """
    del url  # the DSN (including credentials) comes from settings
    return db_session_module.build_engine(pooled=False)


async def create_test_environment(*, schema: str = TEST_SCHEMA) -> TestDatabase:
    """Create the isolated schema + tables and rebind the application to it."""
    if not _is_safe_schema_name(schema):  # pragma: no cover - guard rail
        raise RuntimeError(f"Refusing to use unsafe test schema name: {schema!r}")

    # Self-healing: a hard-aborted previous run (e.g. SystemExit) cannot drop its
    # schema via fixture finalisers, so start every bootstrap from a clean slate.
    await purge_stale_test_schemas()
    await _admin_execute(f"CREATE SCHEMA {_quote(schema)}")

    # Point the application (and therefore every engine it builds) at the schema.
    settings.DB_SCHEMA = schema
    url = settings.database_url

    engine = build_engine(url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    return TestDatabase(
        schema=schema,
        engine=engine,
        session_factory=async_sessionmaker(
            bind=engine, class_=AsyncSession, expire_on_commit=False, autoflush=False
        ),
    )


async def drop_test_environment(database: TestDatabase) -> None:
    """Dispose engines and drop the isolated schema."""
    await database.engine.dispose()
    if not _is_safe_schema_name(database.schema):  # pragma: no cover - guard rail
        return
    await _admin_execute(f"DROP SCHEMA IF EXISTS {_quote(database.schema)} CASCADE")
    settings.DB_SCHEMA = ""


def bootstrap_sync() -> TestDatabase:
    """Blocking wrapper so ``conftest`` can use a plain session fixture."""
    return asyncio.run(create_test_environment())


def teardown_sync(database: TestDatabase) -> None:
    asyncio.run(drop_test_environment(database))


#: Child tables first - the only order PostgreSQL accepts without CASCADE tricks.
_DELETE_ORDER: tuple[str, ...] = (
    "audit_logs",
    "refresh_tokens",
    "request_events",
    "provisioning_jobs",
    "instances",
    "instance_requests",
    "instance_specs",
    "servers",
    "users",
)


async def _wipe() -> None:
    engine = db_session_module.build_engine(pooled=False)
    try:
        async with engine.begin() as conn:
            for table in _DELETE_ORDER:
                await conn.exec_driver_sql(f"DELETE FROM {_quote(table)}")
    finally:
        await engine.dispose()


def wipe_tables() -> None:
    """Delete every row of the isolated test schema (no DDL, no TRUNCATE)."""
    if not _is_safe_schema_name(settings.DB_SCHEMA):  # pragma: no cover - guard rail
        raise RuntimeError(
            "Refusing to wipe: tests must run inside the isolated test schema"
        )
    asyncio.run(_wipe())


__all__ = [
    "TEST_SCHEMA",
    "TestDatabase",
    "build_engine",
    "create_test_environment",
    "drop_test_environment",
    "bootstrap_sync",
    "teardown_sync",
    "wipe_tables",
]
