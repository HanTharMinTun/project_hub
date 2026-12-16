"""Shared pytest fixtures.

Test isolation
--------------
The suite never touches the production tables.  A session-scoped autouse fixture
(:func:`isolated_database`) creates a dedicated PostgreSQL schema
``test_project_hub`` in the same database, builds the eight tables there from the
SQLAlchemy metadata and points the whole application at it via
``search_path``.  The schema is dropped again when the session ends - the
``public`` schema and every other object are untouched.  See ``tests/testdb.py``.

Inside the isolated schema each test further gets a clean slate: fixture-owned
rows are purged by the per-suite ``ctx`` fixtures, and ``db_session`` runs in a
transaction that is rolled back.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.pool import NullPool

# Defaults for import-time settings; override via the environment / .env.
os.environ.setdefault("ENVIRONMENT", "test")
# The provisioning job worker pool is started by the application lifespan.  It
# is disabled by default so the request/approval suites stay deterministic (a
# committed QUEUED job would otherwise be executed mid-assertion); the job suite
# enables it explicitly and shortens the poll interval.
os.environ.setdefault("JOB_WORKERS_ENABLED", "false")
os.environ.setdefault("JOB_POLL_INTERVAL_SECONDS", "0.05")
# Never bootstrap an account (it would land in the isolated test schema and
# pollute every "empty database" assumption).  Blank wins over .env because
# environment variables take precedence over the dotenv file.
os.environ["FIRST_ADMIN_EMAIL"] = ""
os.environ["FIRST_ADMIN_PASSWORD"] = ""


# ----------------------------------------------------------------------
# Isolated database (session scoped)
# ----------------------------------------------------------------------
@pytest.fixture(scope="session", autouse=True)
def isolated_database() -> Iterator[Any]:
    """Create ``test_project_hub`` and rebind the app to it for the session."""
    from tests import testdb

    database = testdb.bootstrap_sync()
    try:
        yield database
    finally:
        testdb.teardown_sync(database)


@pytest.fixture(autouse=True)
def _bind_app_to_test_engine(isolated_database: Any) -> Iterator[None]:
    """Point ``app.db.session`` at the isolated engine (same event loop rules).

    A NullPool engine is used so every connection is opened on - and closed by -
    the loop that actually uses it (``TestClient`` serves the app on its own
    loop).  The factory is reconfigured, not replaced, so ``get_db_session``
    keeps working unchanged.
    """
    import app.db.session as db_session_module
    from sqlalchemy.ext.asyncio import async_sessionmaker

    original_engine = db_session_module.engine
    original_kw = dict(db_session_module.AsyncSessionLocal.kw)

    engine = db_session_module.build_engine(pooled=False)
    db_session_module.engine = engine
    db_session_module.AsyncSessionLocal.configure(**{**original_kw, "bind": engine})
    try:
        yield
    finally:
        db_session_module.engine = original_engine
        db_session_module.AsyncSessionLocal.configure(
            **{**original_kw, "bind": original_engine}
        )
        engine.sync_engine.dispose(close=False)

@pytest.fixture()
def wipe_tables() -> "Callable[[], None]":
    """Return a callable that empties every table of the isolated test schema.

    The suite runs in its own PostgreSQL schema (``test_project_hub``), so a
    clean slate between tests is safe and deterministic - no production data can
    ever be involved.  Tables are emptied with ``DELETE`` (never ``TRUNCATE`` /
    ``DROP`` on anything outside the test schema), children first.
    """
    from tests import testdb

    return testdb.wipe_tables


@pytest.fixture()
def client() -> Iterator["object"]:
    """FastAPI TestClient bound to the application under test."""
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as test_client:
        yield test_client


# ----------------------------------------------------------------------
# Async database fixtures
# ----------------------------------------------------------------------
@pytest.fixture()
async def db_session() -> AsyncIterator[AsyncSession]:
    """Session wrapped in a transaction that is rolled back at teardown.

    A dedicated engine is created per test so the connection pool is bound to
    the *test's* event loop (``pytest-asyncio`` uses a fresh loop per test); the
    outer transaction is rolled back, so nothing persists - on top of the
    isolated schema.
    """
    from sqlalchemy.ext.asyncio import async_sessionmaker

    import app.db.session as db_session_module

    engine = db_session_module.build_engine(pooled=False)
    connection = await engine.connect()
    transaction = await connection.begin()
    session = async_sessionmaker(bind=connection, expire_on_commit=False)()

    try:
        yield session
    finally:
        await session.close()
        if transaction.is_active:
            await transaction.rollback()
        await connection.close()
        await engine.dispose()
