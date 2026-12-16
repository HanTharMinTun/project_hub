"""Health-check business logic (reports app + dependency status)."""

from __future__ import annotations

from app.core.config import settings
from app.core.logging import get_logger
from app.db.session import check_database_connection
from app.schemas.health import DependencyHealth, HealthResponse, HealthStatus

logger = get_logger(__name__)


class HealthService:
    """Aggregates liveness/readiness information for monitoring."""

    def __init__(self) -> None:
        self.settings = settings

    async def check(self, *, include_dependencies: bool = True) -> HealthResponse:
        """Return application health, optionally probing dependencies.

        Liveness (app is up) always succeeds; readiness additionally verifies
        the database connection.  A failing dependency degrades the status but
        still returns HTTP 200 so orchestrators can distinguish the two.
        """
        dependencies: dict[str, DependencyHealth] = {}

        if include_dependencies:
            db_ok = await check_database_connection()
            dependencies["database"] = DependencyHealth(
                status="ok" if db_ok else "unavailable",
                detail=None if db_ok else "Could not connect to PostgreSQL",
            )

        degraded = any(dep.status != "ok" for dep in dependencies.values())
        if degraded:
            logger.warning("Health check degraded: %s", dependencies)

        return HealthResponse(
            status=HealthStatus.DEGRADED if degraded else HealthStatus.OK,
            app_name=self.settings.PROJECT_NAME,
            version=self.settings.VERSION,
            environment=self.settings.ENVIRONMENT,
            dependencies=dependencies,
        )
