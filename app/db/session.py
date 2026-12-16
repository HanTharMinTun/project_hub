"""Async SQLAlchemy 2.0 engine and session management.

The database already exists; this module only opens connections to it and
never creates or drops schemas.  Request-scoped sessions are provided through
the ``get_db_session`` dependency.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.core.exceptions import AppError
from app.core.logging import get_logger

logger = get_logger(__name__)

# ----------------------------------------------------------------------
# Engine
# ----------------------------------------------------------------------
def _driver_connect_args() -> dict[str, object]:
    """Driver-level connection arguments (asyncpg).

    ``DB_SCHEMA`` is pinned on every new connection with a ``server_settings``
    dict - asyncpg rejects a dict passed through the URL, and the test-suite
    relies on it to keep unqualified table names inside its isolated schema.
    """
    args: dict[str, object] = {
        "timeout": settings.DB_CONNECT_TIMEOUT,
        # asyncpg + PgBouncer / prepared statement safety
        "statement_cache_size": 0,
        "server_settings": {"application_name": settings.PROJECT_NAME},
    }
    if settings.DB_SCHEMA:
        server_settings = dict(args["server_settings"])  # type: ignore[arg-type]
        server_settings["search_path"] = settings.DB_SCHEMA
        args["server_settings"] = server_settings
    return args


def build_engine(*, echo: bool | None = None, pooled: bool = True) -> AsyncEngine:
    """Create an async engine for the configured DSN.

    ``pooled=False`` gives a ``NullPool`` engine (one connection per use), which
    the tests use so connections are never shared across event loops.
    """
    kwargs: dict[str, object] = {
        "echo": settings.DB_ECHO if echo is None else echo,
        "pool_pre_ping": True,
        "connect_args": _driver_connect_args(),
    }
    if not pooled:
        kwargs["poolclass"] = NullPool
    else:
        kwargs.update(
            pool_size=settings.DB_POOL_SIZE,
            max_overflow=settings.DB_MAX_OVERFLOW,
            pool_timeout=settings.DB_POOL_TIMEOUT,
            pool_recycle=settings.DB_POOL_RECYCLE,
        )
    return create_async_engine(settings.database_url, **kwargs)  # type: ignore[arg-type]


engine: AsyncEngine = build_engine()

# ----------------------------------------------------------------------
# Session factory
# ----------------------------------------------------------------------
AsyncSessionLocal: async_sessionmaker[AsyncSession] = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
)


async def get_db_session() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency yielding a request-scoped :class:`AsyncSession`.

    The session is committed explicitly by the service layer; here we guarantee
    closure and roll back *unexpected* failures.  Expected application errors
    (401/403/404/...) propagate untouched - services decide their own
    transaction outcome, and those are not logged as crashes.
    """
    async with AsyncSessionLocal() as session:
        try:
            yield session
        except AppError:
            # Expected, handled by the global exception handlers.
            await session.rollback()
            raise
        except Exception:
            await session.rollback()
            logger.exception("Database session rolled back after unexpected error")
            raise
        finally:
            await session.close()


async def check_database_connection() -> bool:
    """Lightweight ``SELECT 1`` used by the generic health endpoint."""
    from sqlalchemy import text

    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        return True
    except Exception as exc:  # pragma: no cover - depends on live DB
        logger.warning("Database health check failed: %s", exc)
        return False


async def dispose_engine() -> None:
    """Dispose the connection pool on application shutdown."""
    await engine.dispose()
