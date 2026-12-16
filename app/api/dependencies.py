"""Shared FastAPI dependencies (services, DB session, auth).

Usage in a route::

    from app.api.dependencies import CurrentUser, AdminUser, StudentUser

    @router.get("/me")
    async def me(user: CurrentUser) -> UserPublic: ...

``CurrentUser`` already rejects **inactive** accounts, so every authenticated
route inherits that protection.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    AdminRequiredError,
    InvalidTokenError,
    StudentRequiredError,
)
from app.core.security import (
    InvalidTokenError as InvalidJWTError,
    TokenExpiredError,
    decode_token,
)
from app.db.session import get_db_session
from app.models.enums import UserRole
from app.models.user import User
from app.services.auth import AuthService
from app.services.database_health import DatabaseHealthService
from app.services.health import HealthService
from app.services.instance_specs import InstanceSpecService
from app.services.jobs import ProvisioningJobService
from app.services.requests import InstanceRequestService
from app.services.servers import ServerService
from app.services.users import UserService

# ``auto_error=False`` lets us raise our own consistent JSON error body.
bearer_scheme = HTTPBearer(auto_error=False, description="JWT access token")


# ----------------------------------------------------------------------
# Service providers
# ----------------------------------------------------------------------
def get_health_service() -> HealthService:
    """Provide a ``HealthService`` instance (stateless, safe to construct)."""
    return HealthService()


def get_database_health_service() -> DatabaseHealthService:
    """Provide a ``DatabaseHealthService`` bound to the shared engine."""
    return DatabaseHealthService()


def get_auth_service(
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> AuthService:
    """Provide an ``AuthService`` bound to the request's DB session."""
    return AuthService(session)


def get_user_service(
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> UserService:
    """Provide a ``UserService`` bound to the request's DB session."""
    return UserService(session)


def get_server_service(
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ServerService:
    """Provide a ``ServerService`` bound to the request's DB session."""
    return ServerService(session)


def get_instance_spec_service(
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> InstanceSpecService:
    """Provide an ``InstanceSpecService`` bound to the request's DB session."""
    return InstanceSpecService(session)


def get_request_service(
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> InstanceRequestService:
    """Provide an ``InstanceRequestService`` bound to the request's DB session."""
    return InstanceRequestService(session)


def get_job_service(
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> ProvisioningJobService:
    """Provide a ``ProvisioningJobService`` bound to the request's DB session."""
    return ProvisioningJobService(session)


# ----------------------------------------------------------------------
# Type aliases
# ----------------------------------------------------------------------
DbSession = Annotated[AsyncSession, Depends(get_db_session)]
HealthServiceDep = Annotated[HealthService, Depends(get_health_service)]
DatabaseHealthServiceDep = Annotated[
    DatabaseHealthService, Depends(get_database_health_service)
]
AuthServiceDep = Annotated[AuthService, Depends(get_auth_service)]
UserServiceDep = Annotated[UserService, Depends(get_user_service)]
ServerServiceDep = Annotated[ServerService, Depends(get_server_service)]
InstanceSpecServiceDep = Annotated[
    InstanceSpecService, Depends(get_instance_spec_service)
]
RequestServiceDep = Annotated[
    InstanceRequestService, Depends(get_request_service)
]
JobServiceDep = Annotated[ProvisioningJobService, Depends(get_job_service)]
BearerCredentials = Annotated[
    HTTPAuthorizationCredentials | None, Depends(bearer_scheme)
]


# ----------------------------------------------------------------------
# Current user (authentication)
# ----------------------------------------------------------------------
async def get_current_user(
    credentials: BearerCredentials,
    auth_service: AuthServiceDep,
) -> User:
    """Resolve the authenticated user from the ``Authorization: Bearer`` header.

    * missing/malformed header -> 401 ``invalid_token``
    * expired access token     -> 401 ``authentication_error``
    * inactive account         -> 401 ``inactive_user``
    """
    if credentials is None or not credentials.credentials:
        raise InvalidTokenError("Not authenticated")

    try:
        payload = decode_token(credentials.credentials, expected_type="access")
    except TokenExpiredError as exc:
        raise InvalidTokenError("Access token has expired") from exc
    except InvalidJWTError as exc:
        raise InvalidTokenError from exc

    try:
        user_id = uuid.UUID(str(payload["sub"]))
    except (KeyError, ValueError) as exc:  # pragma: no cover - decode_token guards this
        raise InvalidTokenError("Invalid token subject") from exc

    return await auth_service.get_active_user(user_id)


CurrentUser = Annotated[User, Depends(get_current_user)]


# ----------------------------------------------------------------------
# Role-based authorization
# ----------------------------------------------------------------------
def require_role(*roles: UserRole):
    """Factory for a dependency allowing any of ``roles``.

    Roles are read from the **database record**, never from token claims, so a
    role change takes effect immediately and cannot be forged by a client.
    """

    allowed = {role.value for role in roles}

    async def _dependency(user: CurrentUser) -> User:
        if user.role not in allowed:
            if UserRole.ADMIN in roles:
                raise AdminRequiredError()
            raise StudentRequiredError()
        return user

    return _dependency


require_admin = require_role(UserRole.ADMIN)
require_student = require_role(UserRole.STUDENT)

AdminUser = Annotated[User, Depends(require_admin)]
StudentUser = Annotated[User, Depends(require_student)]


__all__ = [
    "DbSession",
    "HealthServiceDep",
    "DatabaseHealthServiceDep",
    "AuthServiceDep",
    "UserServiceDep",
    "CurrentUser",
    "AdminUser",
    "StudentUser",
    "get_current_user",
    "require_admin",
    "require_student",
    "require_role",
    "get_db_session",
    "get_health_service",
    "get_database_health_service",
    "get_auth_service",
    "get_user_service",
    "ServerServiceDep",
    "InstanceSpecServiceDep",
    "RequestServiceDep",
    "JobServiceDep",
    "get_server_service",
    "get_instance_spec_service",
    "get_request_service",
    "get_job_service",
]
