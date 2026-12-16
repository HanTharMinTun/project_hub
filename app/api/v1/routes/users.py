"""Admin-only user management endpoints.

    POST  /api/v1/users                    create a STUDENT account
    GET   /api/v1/users                    list / search / paginate students
    GET   /api/v1/users/{user_id}          view one profile
    PUT   /api/v1/users/{user_id}          update profile fields
    PATCH /api/v1/users/{user_id}/status   activate / deactivate

Every route depends on ``AdminUser``, so a STUDENT receives ``403`` and an
unauthenticated caller ``401``.  Responses use ``UserPublic``, which has no
``password_hash`` field at all.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query, status
from pydantic import ValidationError

from app.api.dependencies import AdminUser, UserServiceDep
from app.core.exceptions import BusinessRuleError
from app.schemas.auth import UserPublic
from app.schemas.user import (
    PaginatedUsers,
    StudentCreate,
    StudentUpdate,
    UserListQuery,
    UserStatusUpdate,
)

router = APIRouter(prefix="/users", tags=["users"])


def list_query(
    page: int = Query(1, ge=1, description="1-based page number."),
    limit: int = Query(20, ge=1, le=100, description="Page size (1-100)."),
    search: str | None = Query(
        None,
        max_length=100,
        description="Case-insensitive match on username, email or full name.",
    ),
    is_active: bool | None = Query(None, description="Filter by account status."),
) -> UserListQuery:
    """Validate and package the list query parameters."""
    try:
        return UserListQuery(
            page=page, limit=limit, search=search, is_active=is_active
        )
    except ValidationError as exc:  # pragma: no cover - Query validates first
        raise BusinessRuleError(str(exc)) from exc


@router.post(
    "",
    response_model=UserPublic,
    status_code=status.HTTP_201_CREATED,
    summary="Create a student account (ADMIN only)",
    description=(
        "Creates a STUDENT account. The role is fixed server-side; a `role` "
        "field in the request body is ignored. Passwords are stored as Argon2id "
        "hashes and are never returned."
    ),
    responses={
        403: {"description": "Administrator privileges required"},
        409: {"description": "Username or email already exists"},
    },
)
async def create_user(
    payload: StudentCreate,
    actor: AdminUser,
    service: UserServiceDep,
) -> UserPublic:
    student = await service.create_student(payload=payload, actor=actor)
    return UserPublic.model_validate(student)


@router.get(
    "",
    response_model=PaginatedUsers,
    summary="List, search and paginate students (ADMIN only)",
    responses={403: {"description": "Administrator privileges required"}},
)
async def list_users(
    actor: AdminUser,
    service: UserServiceDep,
    query: UserListQuery = Depends(list_query),
    include_admins: bool = Query(False, description="Include ADMIN accounts."),
) -> PaginatedUsers:
    items, meta = await service.list_students(query, include_admins=include_admins)
    return PaginatedUsers(
        items=[UserPublic.model_validate(item) for item in items],
        pagination=meta,
    )


@router.get(
    "/{user_id}",
    response_model=UserPublic,
    summary="View a user profile (ADMIN only)",
    responses={
        403: {"description": "Administrator privileges required"},
        404: {"description": "User not found"},
    },
)
async def get_user(
    user_id: uuid.UUID,
    actor: AdminUser,
    service: UserServiceDep,
) -> UserPublic:
    user = await service.get_user(user_id)
    return UserPublic.model_validate(user)


@router.put(
    "/{user_id}",
    response_model=UserPublic,
    summary="Update a user profile (ADMIN only)",
    description=(
        "Full replacement of the editable fields (username, email, full_name). "
        "Role and password cannot be changed here."
    ),
    responses={
        403: {"description": "Administrator privileges required"},
        404: {"description": "User not found"},
        409: {"description": "Username or email already exists"},
    },
)
async def update_user(
    user_id: uuid.UUID,
    payload: StudentUpdate,
    actor: AdminUser,
    service: UserServiceDep,
) -> UserPublic:
    user = await service.update_student(user_id=user_id, payload=payload, actor=actor)
    return UserPublic.model_validate(user)


@router.patch(
    "/{user_id}/status",
    response_model=UserPublic,
    summary="Activate or deactivate an account (ADMIN only)",
    description=(
        "Deactivated accounts cannot log in, refresh tokens or use existing "
        "access tokens. An administrator cannot deactivate their own account."
    ),
    responses={
        403: {"description": "Administrator privileges required"},
        404: {"description": "User not found"},
        422: {"description": "Self-deactivation is not allowed"},
    },
)
async def update_status(
    user_id: uuid.UUID,
    payload: UserStatusUpdate,
    actor: AdminUser,
    service: UserServiceDep,
) -> UserPublic:
    user = await service.set_status(
        user_id=user_id, is_active=payload.is_active, actor=actor
    )
    return UserPublic.model_validate(user)
