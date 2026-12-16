"""Schemas for health endpoints (application + database)."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import Field

from app.schemas.base import SchemaBase


class HealthStatus(StrEnum):
    OK = "ok"
    DEGRADED = "degraded"


class DependencyHealth(SchemaBase):
    """Status of a single downstream dependency."""

    status: Literal["ok", "unavailable"] = "ok"
    detail: str | None = None


class HealthResponse(SchemaBase):
    """Response payload returned by ``GET /api/v1/health``."""

    status: HealthStatus = HealthStatus.OK
    app_name: str
    version: str
    environment: str
    dependencies: dict[str, DependencyHealth] = Field(default_factory=dict)


# ----------------------------------------------------------------------
# Database-specific health
# ----------------------------------------------------------------------
class DatabaseHealthStatus(StrEnum):
    OK = "ok"
    DEGRADED = "degraded"
    UNAVAILABLE = "unavailable"


EXPECTED_TABLES: tuple[str, ...] = (
    "users",
    "servers",
    "instance_specs",
    "instance_requests",
    "request_events",
    "provisioning_jobs",
    "instances",
    "audit_logs",
)


class DatabaseHealthResponse(SchemaBase):
    """Response payload returned by ``GET /api/v1/health/database``.

    The endpoint both proves connectivity (``SELECT 1``) and verifies that all
    eight expected tables are present, so a mis-provisioned database fails
    loudly instead of at the first query.
    """

    status: DatabaseHealthStatus
    database: str
    user: str
    server_version: str | None = None
    latency_ms: float = 0.0
    expected_tables: int
    existing_tables: list[str] = Field(default_factory=list)
    missing_tables: list[str] = Field(default_factory=list)
    detail: str | None = None
