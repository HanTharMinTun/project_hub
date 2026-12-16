"""Infrastructure server management (ADMIN only).

    POST   /api/v1/servers                  register a Docker/Proxmox server
    GET    /api/v1/servers                  list / filter / paginate
    GET    /api/v1/servers/{server_id}      view one server
    PUT    /api/v1/servers/{server_id}      update a server
    DELETE /api/v1/servers/{server_id}      remove a server (blocked if in use)
    GET    /api/v1/servers/{server_id}/health   probe the endpoint

Responses use ``ServerRead``, which contains only host/port/config -
no credentials exist on this resource and none are ever returned.
"""

from __future__ import annotations

import uuid
from typing import Literal

from fastapi import APIRouter, Depends, Query, Response, status

from app.api.dependencies import AdminUser, ServerServiceDep
from app.core.exceptions import BusinessRuleError
from app.schemas.server import (
    PaginatedServers,
    ServerCreate,
    ServerHealthResponse,
    ServerListQuery,
    ServerRead,
    ServerUpdate,
)

router = APIRouter(prefix="/servers", tags=["servers"])


def list_query(
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    provider_type: Literal["DOCKER", "PROXMOX"] | None = Query(None),
    status_filter: Literal["ONLINE", "OFFLINE", "MAINTENANCE"] | None = Query(
        None, alias="status"
    ),
    search: str | None = Query(None, max_length=100),
) -> ServerListQuery:
    return ServerListQuery(
        page=page,
        limit=limit,
        provider_type=provider_type,
        status=status_filter,
        search=search,
    )


@router.post(
    "",
    response_model=ServerRead,
    status_code=status.HTTP_201_CREATED,
    summary="Register a server (ADMIN only)",
    responses={
        403: {"description": "Administrator privileges required"},
        409: {"description": "A server with this name and provider type exists"},
    },
)
async def create_server(
    payload: ServerCreate,
    actor: AdminUser,
    service: ServerServiceDep,
) -> ServerRead:
    server = await service.create_server(payload=payload, actor=actor)
    return ServerRead.model_validate(server)


@router.get(
    "",
    response_model=PaginatedServers,
    summary="List servers (ADMIN only)",
    responses={403: {"description": "Administrator privileges required"}},
)
async def list_servers(
    actor: AdminUser,
    service: ServerServiceDep,
    query: ServerListQuery = Depends(list_query),
) -> PaginatedServers:
    return await service.list_servers(query)


@router.get(
    "/{server_id}",
    response_model=ServerRead,
    summary="View a server (ADMIN only)",
    responses={
        403: {"description": "Administrator privileges required"},
        404: {"description": "Server not found"},
    },
)
async def get_server(
    server_id: uuid.UUID,
    actor: AdminUser,
    service: ServerServiceDep,
) -> ServerRead:
    server = await service.get_server(server_id)
    return ServerRead.model_validate(server)


@router.put(
    "/{server_id}",
    response_model=ServerRead,
    summary="Update a server (ADMIN only)",
    responses={
        403: {"description": "Administrator privileges required"},
        404: {"description": "Server not found"},
        409: {"description": "Name/provider combination already in use"},
    },
)
async def update_server(
    server_id: uuid.UUID,
    payload: ServerUpdate,
    actor: AdminUser,
    service: ServerServiceDep,
) -> ServerRead:
    server = await service.update_server(
        server_id=server_id, payload=payload, actor=actor
    )
    return ServerRead.model_validate(server)


@router.delete(
    "/{server_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a server (ADMIN only)",
    description=(
        "Refused with 409 while instances or provisioning jobs still reference "
        "the server."
    ),
    responses={
        403: {"description": "Administrator privileges required"},
        404: {"description": "Server not found"},
        409: {"description": "Server is referenced by existing records"},
    },
)
async def delete_server(
    server_id: uuid.UUID,
    actor: AdminUser,
    service: ServerServiceDep,
) -> Response:
    await service.delete_server(server_id=server_id, actor=actor)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/{server_id}/health",
    response_model=ServerHealthResponse,
    summary="Check server health (ADMIN only)",
    description=(
        "Performs a short TCP probe plus provider wiring check. The result is "
        "sanitised: it never contains credentials."
    ),
    responses={
        403: {"description": "Administrator privileges required"},
        404: {"description": "Server not found"},
    },
)
async def server_health(
    server_id: uuid.UUID,
    actor: AdminUser,
    service: ServerServiceDep,
) -> ServerHealthResponse:
    server, health = await service.check_health(server_id)
    return ServerHealthResponse(
        server_id=server.id,
        name=server.name,
        provider_type=server.provider_type,
        host=server.host,
        port=server.port,
        status=server.status,
        reachable=health.reachable,
        provider_connected=health.provider_connected,
        tcp_ok=health.tcp_ok,
        latency_ms=health.latency_ms,
        checked_at=health.checked_at,
        message=health.message,
        notes=health.notes,
    )
