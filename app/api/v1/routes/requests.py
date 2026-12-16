"""Student-facing instance request endpoints.

    POST  /api/v1/requests                        submit a request (STUDENT)
    GET   /api/v1/requests                        list **own** requests (STUDENT)
    GET   /api/v1/requests/{request_id}           view one of **own** requests
    GET   /api/v1/requests/{request_id}/history   status history of an own request
    PATCH /api/v1/requests/{request_id}/cancel    withdraw a PENDING/APPROVED request

Every route depends on ``StudentUser`` (a STUDENT gets the data, an ADMIN gets
``403 student_required``, an anonymous caller ``401``) and every query is scoped
to the authenticated user, so a request belonging to somebody else is reported
as ``404`` rather than disclosing its existence.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query, status

from app.api.dependencies import RequestServiceDep, StudentUser
from app.schemas.request import (
    PaginatedRequestEvents,
    PaginatedRequests,
    RequestCancel,
    RequestCreate,
    RequestListQuery,
    RequestRead,
    RequestStatusLiteral,
)

router = APIRouter(prefix="/requests", tags=["requests"])


def list_query(
    page: int = Query(1, ge=1, description="1-based page number."),
    limit: int = Query(20, ge=1, le=100, description="Page size (1-100)."),
    status_filter: RequestStatusLiteral | None = Query(
        None, alias="status", description="Filter by request status."
    ),
    spec_id: uuid.UUID | None = Query(None, description="Filter by specification."),
    search: str | None = Query(
        None,
        max_length=100,
        description="Case-insensitive match on request name, purpose or spec name.",
    ),
) -> RequestListQuery:
    """Validate and package the list query parameters."""
    return RequestListQuery(
        page=page,
        limit=limit,
        status=status_filter,
        spec_id=spec_id,
        search=search,
    )


@router.post(
    "",
    response_model=RequestRead,
    status_code=status.HTTP_201_CREATED,
    summary="Submit an instance request (STUDENT only)",
    description=(
        "Only **active** specifications can be requested. The request is created "
        "as PENDING, the specification values are frozen into `spec_snapshot` and "
        "the first `request_events` row is written in the same transaction."
    ),
    responses={
        403: {"description": "Student privileges required"},
        404: {"description": "Specification not found"},
        409: {
            "description": (
                "Specification is inactive (`spec_inactive`) or an active request "
                "with this name already exists (`duplicate_active_request`)"
            )
        },
    },
)
async def create_request(
    payload: RequestCreate,
    actor: StudentUser,
    service: RequestServiceDep,
) -> RequestRead:
    request = await service.create_request(payload=payload, actor=actor)
    return RequestRead.model_validate(request)


@router.get(
    "",
    response_model=PaginatedRequests,
    summary="List your own instance requests (STUDENT only)",
    responses={403: {"description": "Student privileges required"}},
)
async def list_requests(
    actor: StudentUser,
    service: RequestServiceDep,
    query: RequestListQuery = Depends(list_query),
) -> PaginatedRequests:
    return await service.list_requests(query, actor=actor)


@router.get(
    "/{request_id}",
    response_model=RequestRead,
    summary="View one of your own requests (STUDENT only)",
    responses={
        403: {"description": "Student privileges required"},
        404: {"description": "Request not found (or not owned by the caller)"},
    },
)
async def get_request(
    request_id: uuid.UUID,
    actor: StudentUser,
    service: RequestServiceDep,
) -> RequestRead:
    request = await service.get_request(request_id, actor=actor)
    return RequestRead.model_validate(request)


@router.get(
    "/{request_id}/history",
    response_model=PaginatedRequestEvents,
    summary="Status history of one of your requests (STUDENT only)",
    description=(
        "Returns the `request_events` rows oldest-first, so the whole lifecycle "
        "(submission, approval/rejection, cancellation, ...) is visible."
    ),
    responses={
        403: {"description": "Student privileges required"},
        404: {"description": "Request not found (or not owned by the caller)"},
    },
)
async def get_request_history(
    request_id: uuid.UUID,
    actor: StudentUser,
    service: RequestServiceDep,
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
) -> PaginatedRequestEvents:
    return await service.get_history(
        request_id, actor=actor, page=page, limit=limit
    )


@router.patch(
    "/{request_id}/cancel",
    response_model=RequestRead,
    summary="Cancel one of your own requests (STUDENT only)",
    description=(
        "Allowed while the request is PENDING or APPROVED. Once provisioning has "
        "started (or the request is already in a terminal state) the transition is "
        "refused with `409 invalid_status_transition`."
    ),
    responses={
        403: {"description": "Student privileges required"},
        404: {"description": "Request not found (or not owned by the caller)"},
        409: {"description": "The request can no longer be cancelled"},
    },
)
async def cancel_request(
    request_id: uuid.UUID,
    actor: StudentUser,
    service: RequestServiceDep,
    payload: RequestCancel | None = None,
) -> RequestRead:
    request = await service.cancel_request(
        request_id,
        actor=actor,
        comment=payload.comment if payload is not None else None,
    )
    return RequestRead.model_validate(request)
