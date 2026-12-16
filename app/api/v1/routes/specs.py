"""Instance specification management.

    POST   /api/v1/specs                    create (ADMIN)
    GET    /api/v1/specs                    list - ADMIN sees all, STUDENT only active
    GET    /api/v1/specs/{spec_id}          view - STUDENT only if active
    PUT    /api/v1/specs/{spec_id}          update (ADMIN)
    PATCH  /api/v1/specs/{spec_id}/status   activate/deactivate (ADMIN)
    DELETE /api/v1/specs/{spec_id}          delete (ADMIN, blocked if referenced)

Students never reach the mutation routes (``AdminUser`` -> 403) and never see an
inactive spec (``active_only`` -> 404, so drafts are not disclosed).
"""

from __future__ import annotations

import uuid
from typing import Literal

from fastapi import APIRouter, Depends, Query, Response, status

from app.api.dependencies import AdminUser, CurrentUser, InstanceSpecServiceDep
from app.models.enums import UserRole
from app.schemas.instance_spec import (
    PaginatedSpecs,
    SpecCreate,
    SpecListQuery,
    SpecRead,
    SpecStatusUpdate,
    SpecUpdate,
)

router = APIRouter(prefix="/specs", tags=["specs"])


def list_query(
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    instance_type: Literal["CONTAINER", "VM"] | None = Query(None),
    is_active: bool | None = Query(
        None, description="ADMIN only: students always receive active specs."
    ),
    search: str | None = Query(None, max_length=100),
) -> SpecListQuery:
    return SpecListQuery(
        page=page,
        limit=limit,
        instance_type=instance_type,
        is_active=is_active,
        search=search,
    )


def _is_admin(user) -> bool:
    return user.role == UserRole.ADMIN.value


@router.post(
    "",
    response_model=SpecRead,
    status_code=status.HTTP_201_CREATED,
    summary="Create an instance specification (ADMIN only)",
    responses={
        403: {"description": "Administrator privileges required"},
        409: {"description": "A specification with this name exists"},
    },
)
async def create_spec(
    payload: SpecCreate,
    actor: AdminUser,
    service: InstanceSpecServiceDep,
) -> SpecRead:
    spec = await service.create_spec(payload=payload, actor=actor)
    return SpecRead.model_validate(spec)


@router.get(
    "",
    response_model=PaginatedSpecs,
    summary="List specifications (ADMIN: all, STUDENT: active only)",
)
async def list_specs(
    user: CurrentUser,
    service: InstanceSpecServiceDep,
    query: SpecListQuery = Depends(list_query),
) -> PaginatedSpecs:
    return await service.list_specs(query, active_only=not _is_admin(user))


@router.get(
    "/{spec_id}",
    response_model=SpecRead,
    summary="View a specification (STUDENT: active only)",
    responses={404: {"description": "Specification not found"}},
)
async def get_spec(
    spec_id: uuid.UUID,
    user: CurrentUser,
    service: InstanceSpecServiceDep,
) -> SpecRead:
    spec = await service.get_spec(spec_id, active_only=not _is_admin(user))
    return SpecRead.model_validate(spec)


@router.put(
    "/{spec_id}",
    response_model=SpecRead,
    summary="Update a specification (ADMIN only)",
    responses={
        403: {"description": "Administrator privileges required"},
        404: {"description": "Specification not found"},
        409: {"description": "Name already in use"},
    },
)
async def update_spec(
    spec_id: uuid.UUID,
    payload: SpecUpdate,
    actor: AdminUser,
    service: InstanceSpecServiceDep,
) -> SpecRead:
    spec = await service.update_spec(spec_id=spec_id, payload=payload, actor=actor)
    return SpecRead.model_validate(spec)


@router.patch(
    "/{spec_id}/status",
    response_model=SpecRead,
    summary="Activate or deactivate a specification (ADMIN only)",
    description="Inactive specifications are hidden from students.",
    responses={
        403: {"description": "Administrator privileges required"},
        404: {"description": "Specification not found"},
    },
)
async def update_spec_status(
    spec_id: uuid.UUID,
    payload: SpecStatusUpdate,
    actor: AdminUser,
    service: InstanceSpecServiceDep,
) -> SpecRead:
    spec = await service.set_status(
        spec_id=spec_id, is_active=payload.is_active, actor=actor
    )
    return SpecRead.model_validate(spec)


@router.delete(
    "/{spec_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a specification (ADMIN only)",
    description=(
        "Refused with 409 when instance requests or instances still reference "
        "the specification - deactivate it instead."
    ),
    responses={
        403: {"description": "Administrator privileges required"},
        404: {"description": "Specification not found"},
        409: {"description": "Specification is referenced by existing records"},
    },
)
async def delete_spec(
    spec_id: uuid.UUID,
    actor: AdminUser,
    service: InstanceSpecServiceDep,
) -> Response:
    await service.delete_spec(spec_id=spec_id, actor=actor)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
