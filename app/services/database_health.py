"""Database health-check service.

Performs a real round-trip against PostgreSQL (not just "is the object
configured"): connectivity, identity, server version, latency and the presence
of all eight expected tables.
"""

from __future__ import annotations

import time

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.core.config import settings
from app.core.logging import get_logger
from app.db.session import engine as default_engine
from app.schemas.health import (
    EXPECTED_TABLES,
    DatabaseHealthResponse,
    DatabaseHealthStatus,
)

logger = get_logger(__name__)

_IDENTITY_SQL = text(
    "SELECT current_database() AS db, current_user AS usr, version() AS ver, "
    "current_schema() AS sch"
)
_TABLES_SQL = text(
    "SELECT tablename FROM pg_tables "
    "WHERE schemaname = :schema AND tablename <> 'alembic_version' "
    "ORDER BY tablename"
)


class DatabaseHealthService:
    """Probes the configured PostgreSQL database."""

    def __init__(self, db_engine: AsyncEngine | None = None) -> None:
        self._engine = db_engine or default_engine

    async def check(self) -> DatabaseHealthResponse:
        """Return a structured snapshot of database health."""
        started = time.perf_counter()
        try:
            async with self._engine.connect() as conn:
                # 1) Connectivity round-trip.
                await conn.execute(text("SELECT 1"))

                # 2) Identity + version.
                identity = (await conn.execute(_IDENTITY_SQL)).mappings().one()

                # 3) Expected tables (in the session's schema - ``public`` unless
                #    ``DB_SCHEMA`` points elsewhere, as the test-suite does).
                existing = [
                    row[0]
                    for row in (
                        await conn.execute(
                            _TABLES_SQL,
                            {"schema": settings.DB_SCHEMA or identity["sch"] or "public"},
                        )
                    ).all()
                ]
        except SQLAlchemyError as exc:
            latency_ms = round((time.perf_counter() - started) * 1000, 2)
            logger.error("Database health check failed: %s", exc)
            return DatabaseHealthResponse(
                status=DatabaseHealthStatus.UNAVAILABLE,
                database=settings.POSTGRES_DB,
                user=settings.POSTGRES_USER,
                latency_ms=latency_ms,
                expected_tables=len(EXPECTED_TABLES),
                detail=f"{type(exc).__name__}: {exc}".splitlines()[0][:300],
            )

        latency_ms = round((time.perf_counter() - started) * 1000, 2)
        missing = [table for table in EXPECTED_TABLES if table not in existing]

        if missing:
            logger.warning("Database is reachable but tables are missing: %s", missing)
            status = DatabaseHealthStatus.DEGRADED
        else:
            status = DatabaseHealthStatus.OK

        return DatabaseHealthResponse(
            status=status,
            database=str(identity["db"]),
            user=str(identity["usr"]),
            server_version=str(identity["ver"]),
            latency_ms=latency_ms,
            expected_tables=len(EXPECTED_TABLES),
            existing_tables=existing,
            missing_tables=missing,
            detail=None if not missing else f"Missing tables: {', '.join(missing)}",
        )
