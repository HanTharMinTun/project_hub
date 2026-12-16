"""Admin request review endpoints.

    GET  /api/v1/admin/requests                        list / filter every request
    GET  /api/v1/admin/requests/{request_id}           view any request
    GET  /api/v1/admin/requests/{request_id}/history   status history
    POST /api/v1/admin/requests/{request_id}/approve   approve + enqueue job
    POST /api/v1/admin/requests/{request_id}/reject    reject (reason required)

Every route depends on ``AdminUser``, so a STUDENT receives ``403
admin_required`` and an anonymous caller ``401``.  Approval atomically changes
the status and creates the provisioning job - see
:meth:`app.services.requests.InstanceRequestService.approve_request`.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query, status

from app.api.dependencies import AdminUser, RequestServiceDep
from app.schemas.request import (
    AdminRequestListQuery,
    PaginatedRequestEvents,
    PaginatedRequests,
    RequestApproval,
    RequestRead,
    RequestRejection,
    RequestStatusLiteral,
)

router = APIRouter(prefix="/admin/requests", tags=["admin-requests"])


def list_query(
    page: int = Query(1, ge=1, description="1-based page number."),
    limit: int = Query(20, ge=1, le=100, description="Page size (1-100)."),
    status_filter: RequestStatusLiteral | None = Query(
        None, alias="status", description="Filter by request status."
    ),
    user_id: uuid.UUID | None = Query(None, description="Filter by student."),
    spec_id: uuid.UUID | None = Query(None, description="Filter by specification."),
    search: str | None = Query(
        None,
        max_length=100,
        description="Case-insensitive match on request name, purpose or spec name.",
    ),
) -> AdminRequestListQuery:
    """Validate and package the admin list query parameters."""
    return AdminRequestListQuery(
        page=page,
        limit=limit,
        status=status_filter,
        user_id=user_id,
        spec_id=spec_id,
        search=search,
    )


@router.get(
    "",
    response_model=PaginatedRequests,
    summary="List all instance requests (ADMIN only)",
    responses={403: {"description": "Administrator privileges required"}},
)
async def list_requests(
    actor: AdminUser,
    service: RequestServiceDep,
    query: AdminRequestListQuery = Depends(list_query),
) -> PaginatedRequests:
    return await service.admin_list_requests(query)


@router.get(
    "/{request_id}",
    response_model=RequestRead,
    summary="View any instance request (ADMIN only)",
    responses={
        403: {"description": "Administrator privileges required"},
        404: {"description": "Request not found"},
    },
)
async def get_request(
    request_id: uuid.UUID,
    actor: AdminUser,
    service: RequestServiceDep,
) -> RequestRead:
    request = await service.admin_get_request(request_id)
    return RequestRead.model_validate(request)


@router.get(
    "/{request_id}/history",
    response_model=PaginatedRequestEvents,
    summary="Status history of any request (ADMIN only)",
    responses={
        403: {"description": "Administrator privileges required"},
        404: {"description": "Request not found"},
    },
)
async def get_request_history(
    request_id: uuid.UUID,
    actor: AdminUser,
    service: RequestServiceDep,
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
) -> PaginatedRequestEvents:
    return await service.admin_get_history(request_id, page=page, limit=limit)


@router.post(
    "/{request_id}/approve",
    response_model=RequestRead,
    summary="Approve a request and enqueue provisioning (ADMIN only)",
    description=(
        "Validates PENDING -> APPROVED, appends the `request_events` row, "
        "refreshes `spec_snapshot` and creates exactly one `CREATE`/`QUEUED` "
        "provisioning job - all inside a single database transaction. "
        "`server_id` pins the target host; when omitted the healthiest server "
        "matching the specification type is selected automatically. The "
        "specification must still be active; if any step fails nothing is "
        "written, so the request stays PENDING."
    ),
    responses={
        403: {"description": "Administrator privileges required"},
        404: {"description": "Request (or the given server) not found"},
        409: {
            "description": (
                "Already approved (`duplicate_approval`), not approvable from the "
                "current status (`invalid_status_transition`), specification "
                "deactivated since submission (`spec_inactive`) or no server "
                "available (`provisioning_unavailable`)"
            )
        },
    },
)
async def approve_request(
    request_id: uuid.UUID,
    actor: AdminUser,
    service: RequestServiceDep,
    payload: RequestApproval | None = None,
) -> RequestRead:
    request = await service.approve_request(
        request_id, actor=actor, payload=payload
    )
    return RequestRead.model_validate(request)


@router.post(
    "/{request_id}/reject",
    response_model=RequestRead,
    summary="Reject a request with a mandatory reason (ADMIN only)",
    description=(
        "The `reason` is required (blank is a `422`). It is stored on the request "
        "(`rejection_reason`) and on the `request_events` row. A rejected request "
        "keeps its `spec_snapshot` and gets no provisioning job."
    ),
    responses={
        403: {"description": "Administrator privileges required"},
        404: {"description": "Request not found"},
        409: {"description": "The request was already processed"},
        422: {"description": "A non-blank reason is required"},
    },
    status_code=status.HTTP_200_OK,
)
async def reject_request(
    request_id: uuid.UUID,
    payload: RequestRejection,
    actor: AdminUser,
    service: RequestServiceDep,
) -> RequestRead:
    request = await service.reject_request(
        request_id, actor=actor, payload=payload
    )
    return RequestRead.model_validate(request)
