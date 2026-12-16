"""Health endpoints (liveness, readiness, database probe)."""

from __future__ import annotations

from fastapi import APIRouter, Query, status

from app.api.dependencies import DatabaseHealthServiceDep, HealthServiceDep
from app.core.exceptions import DatabaseUnavailable
from app.schemas.health import DatabaseHealthResponse, HealthResponse

router = APIRouter(tags=["health"], prefix="/health")


@router.get(
    "",
    response_model=HealthResponse,
    status_code=status.HTTP_200_OK,
    summary="Application health check",
    description=(
        "Returns the application status and, by default, probes the PostgreSQL "
        "connection. Use `?include_dependencies=false` for a pure liveness probe."
    ),
)
async def health(
    service: HealthServiceDep,
    include_dependencies: bool = Query(
        default=True,
        description="Probe downstream dependencies (database).",
    ),
) -> HealthResponse:
    return await service.check(include_dependencies=include_dependencies)


@router.get(
    "/database",
    response_model=DatabaseHealthResponse,
    status_code=status.HTTP_200_OK,
    summary="Database health check",
    description=(
        "Performs a live PostgreSQL round-trip and verifies that all eight "
        "expected tables exist. Returns `200` with `status=ok` when healthy, "
        "`status=degraded` when the database is reachable but tables are "
        "missing, and `503` when the database is unreachable."
    ),
    responses={503: {"model": DatabaseHealthResponse}},
)
async def database_health(
    service: DatabaseHealthServiceDep,
) -> DatabaseHealthResponse:
    result = await service.check()
    if result.status == "unavailable":
        raise DatabaseUnavailable(result)
    return result
