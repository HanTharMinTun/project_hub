"""Authentication endpoints.

    POST /api/v1/auth/login    -> token pair
    POST /api/v1/auth/refresh  -> rotated token pair
    POST /api/v1/auth/logout   -> revoke refresh token
    GET  /api/v1/auth/me       -> current user (no password hash)

There is intentionally **no registration endpoint**: students cannot sign
themselves up, and nobody can self-assign a role.
"""

from __future__ import annotations

from fastapi import APIRouter, Request, status

from app.api.dependencies import AdminUser, AuthServiceDep, CurrentUser, StudentUser
from app.core.security import TokenPair
from app.schemas.auth import (
    LoginRequest,
    LogoutRequest,
    MessageResponse,
    RefreshRequest,
    TokenResponse,
    UserPublic,
)

router = APIRouter(prefix="/auth", tags=["auth"])


def _client_meta(request: Request) -> tuple[str | None, str | None]:
    """Extract user-agent and client IP for session auditing."""
    user_agent = request.headers.get("user-agent")
    ip = request.client.host if request.client else None
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        ip = forwarded.split(",")[0].strip()
    return user_agent, ip


def _token_response(pair: TokenPair) -> TokenResponse:
    return TokenResponse(
        access_token=pair.access_token,
        refresh_token=pair.refresh_token,
        token_type="bearer",
        expires_in=pair.expires_in,
    )


@router.post(
    "/login",
    response_model=TokenResponse,
    status_code=status.HTTP_200_OK,
    summary="Authenticate with email + password",
    description=(
        "Returns a short-lived access token and a rotating refresh token. "
        "Both unknown emails and wrong passwords return the same generic 401."
    ),
)
async def login(
    payload: LoginRequest,
    request: Request,
    auth_service: AuthServiceDep,
) -> TokenResponse:
    user_agent, ip = _client_meta(request)
    pair, _user = await auth_service.login(
        str(payload.email), payload.password, user_agent=user_agent, ip_address=ip
    )
    return _token_response(pair)


@router.post(
    "/refresh",
    response_model=TokenResponse,
    summary="Rotate a refresh token",
    description=(
        "Exchanges a valid refresh token for a new pair. The presented token is "
        "revoked; replaying it revokes the whole session family (reuse detection)."
    ),
)
async def refresh(
    payload: RefreshRequest,
    request: Request,
    auth_service: AuthServiceDep,
) -> TokenResponse:
    user_agent, ip = _client_meta(request)
    pair, _user = await auth_service.refresh(
        payload.refresh_token, user_agent=user_agent, ip_address=ip
    )
    return _token_response(pair)


@router.post(
    "/logout",
    response_model=MessageResponse,
    summary="Log out (revoke a refresh token)",
    description="Revokes the supplied refresh token. Idempotent by design.",
)
async def logout(
    payload: LogoutRequest,
    auth_service: AuthServiceDep,
) -> MessageResponse:
    await auth_service.logout(payload.refresh_token)
    return MessageResponse(detail="Successfully logged out")


@router.get(
    "/me",
    response_model=UserPublic,
    summary="Current authenticated user",
    responses={401: {"description": "Missing, invalid or expired access token"}},
)
async def read_current_user(user: CurrentUser) -> UserPublic:
    # ``UserPublic`` never exposes ``password_hash``.
    return UserPublic.model_validate(user)


@router.get(
    "/admin-check",
    response_model=UserPublic,
    summary="Admin-only probe",
    description="Requires role ADMIN. Useful for verifying `AdminUser` wiring.",
    responses={403: {"description": "Administrator privileges required"}},
)
async def admin_check(user: AdminUser) -> UserPublic:
    return UserPublic.model_validate(user)


@router.get(
    "/student-check",
    response_model=UserPublic,
    summary="Student-only probe",
    description="Requires role STUDENT. Useful for verifying `StudentUser` wiring.",
    responses={403: {"description": "Student privileges required"}},
)
async def student_check(user: StudentUser) -> UserPublic:
    return UserPublic.model_validate(user)
