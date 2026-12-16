"""Schemas for infrastructure server management (ADMIN only).

The ``servers`` table holds **no credential columns** - only ``host``/``port``.
Provider credentials live exclusively in the environment, so they are neither
accepted nor returned by the API.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import Field, StringConstraints, field_validator

from app.schemas.base import ORMSchema, SchemaBase
from app.schemas.user import PaginationMeta

ProviderTypeLiteral = Literal["DOCKER", "PROXMOX"]
ServerStatusLiteral = Literal["ONLINE", "OFFLINE", "MAINTENANCE"]

Host = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=255),
]


def _validate_host(value: str) -> str:
    host = value.strip()
    if not host:
        raise ValueError("host must not be blank")
    if any(ch in host for ch in " /\\?#@:"):
        raise ValueError("host must be a bare hostname or IP address (no scheme, path or credentials)")
    if host.startswith("-") or host.endswith("-") or ".." in host:
        raise ValueError("host is not a valid hostname")
    return host


class ServerCreate(SchemaBase):
    """Body of ``POST /api/v1/servers``."""

    name: str = Field(min_length=1, max_length=100, examples=["docker-01"])
    provider_type: ProviderTypeLiteral = Field(
        description="DOCKER or PROXMOX.", examples=["DOCKER"]
    )
    host: Host = Field(examples=["10.0.0.10"])
    port: int = Field(ge=1, le=65535, examples=[2376])

    @field_validator("name")
    @classmethod
    def _clean_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("name must not be blank")
        return cleaned

    @field_validator("host")
    @classmethod
    def _check_host(cls, value: str) -> str:
        return _validate_host(value)


class ServerUpdate(ServerCreate):
    """Body of ``PUT /api/v1/servers/{server_id}`` (full replacement)."""


class ServerRead(ORMSchema):
    """Safe representation of a server - no credentials exist to leak."""

    id: uuid.UUID
    name: str
    provider_type: ProviderTypeLiteral
    host: str
    port: int
    status: ServerStatusLiteral
    created_at: datetime
    updated_at: datetime


class ServerListQuery(SchemaBase):
    """Query parameters for ``GET /api/v1/servers``."""

    page: int = Field(default=1, ge=1)
    limit: int = Field(default=20, ge=1, le=100)
    provider_type: ProviderTypeLiteral | None = None
    status: ServerStatusLiteral | None = None
    search: str | None = Field(default=None, max_length=100)

    @property
    def offset(self) -> int:
        return (self.page - 1) * self.limit


class PaginatedServers(SchemaBase):
    items: list[ServerRead]
    pagination: PaginationMeta


class ServerHealthResponse(SchemaBase):
    """Response of ``GET /api/v1/servers/{server_id}/health``."""

    server_id: uuid.UUID
    name: str
    provider_type: ProviderTypeLiteral
    host: str
    port: int
    status: ServerStatusLiteral
    reachable: bool
    provider_connected: bool
    tcp_ok: bool
    latency_ms: float | None = None
    checked_at: datetime
    message: str
    notes: list[str] = Field(default_factory=list)


__all__ = [
    "ServerCreate",
    "ServerUpdate",
    "ServerRead",
    "ServerListQuery",
    "PaginatedServers",
    "ServerHealthResponse",
]
