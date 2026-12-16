"""Application-level exceptions and their HTTP handling.

Kept in the core layer so both routes and services can raise them without
depending on FastAPI internals.
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse


class AppError(Exception):
    """Base class for errors that map to a JSON HTTP response."""

    status_code: int = status.HTTP_400_BAD_REQUEST
    code: str = "app_error"

    def __init__(self, message: str, *, details: Any | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details


class DatabaseUnavailable(AppError):
    """Raised when a database-backed endpoint cannot reach PostgreSQL.

    Carries the already-built :class:`DatabaseHealthResponse` payload so the
    ``503`` body keeps the same shape as the success case.
    """

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    code = "database_unavailable"

    def __init__(self, payload: Any) -> None:
        super().__init__("Database is unavailable", details=payload)
        self.payload = payload


# ----------------------------------------------------------------------
# Authentication / authorization
# ----------------------------------------------------------------------
class AuthenticationError(AppError):
    """Invalid credentials, missing/expired token, or inactive account.

    The message is intentionally generic so callers cannot distinguish
    "wrong password" from "unknown account".
    """

    status_code = status.HTTP_401_UNAUTHORIZED
    code = "authentication_error"

    def __init__(self, message: str = "Invalid authentication credentials") -> None:
        super().__init__(message)


class InvalidCredentialsError(AuthenticationError):
    code = "invalid_credentials"

    def __init__(self) -> None:
        super().__init__("Incorrect email or password")


class InactiveUserError(AuthenticationError):
    code = "inactive_user"

    def __init__(self) -> None:
        super().__init__("This account has been deactivated")


class TokenRevokedError(AuthenticationError):
    code = "token_revoked"

    def __init__(self) -> None:
        super().__init__("Refresh token has been revoked")


class InvalidTokenError(AuthenticationError):
    code = "invalid_token"

    def __init__(self, message: str = "Could not validate credentials") -> None:
        super().__init__(message)


class PermissionDeniedError(AppError):
    """Authenticated, but the role does not allow the operation."""

    status_code = status.HTTP_403_FORBIDDEN
    code = "permission_denied"

    def __init__(self, message: str = "You do not have permission to do this") -> None:
        super().__init__(message)


class AdminRequiredError(PermissionDeniedError):
    code = "admin_required"

    def __init__(self) -> None:
        super().__init__("Administrator privileges required")


class StudentRequiredError(PermissionDeniedError):
    code = "student_required"

    def __init__(self) -> None:
        super().__init__("Student privileges required")


# ----------------------------------------------------------------------
# Resources & conflicts
# ----------------------------------------------------------------------
class NotFoundError(AppError):
    """The requested resource does not exist."""

    status_code = status.HTTP_404_NOT_FOUND
    code = "not_found"

    def __init__(self, message: str = "Resource not found") -> None:
        super().__init__(message)


class UserNotFoundError(NotFoundError):
    code = "user_not_found"

    def __init__(self, identifier: object = "") -> None:
        suffix = f": {identifier}" if identifier else ""
        super().__init__(f"User not found{suffix}")


class ConflictError(AppError):
    """The request conflicts with existing state (e.g. a duplicate)."""

    status_code = status.HTTP_409_CONFLICT
    code = "conflict"

    def __init__(
        self, message: str = "Resource already exists", *, field: str | None = None
    ) -> None:
        super().__init__(message, details={"field": field} if field else None)


class DuplicateUsernameError(ConflictError):
    code = "duplicate_username"

    def __init__(self) -> None:
        super().__init__("Username is already taken", field="username")


class DuplicateEmailError(ConflictError):
    code = "duplicate_email"

    def __init__(self) -> None:
        super().__init__("Email is already registered", field="email")


class BusinessRuleError(AppError):
    """The request is well-formed but violates a business rule."""

    status_code = getattr(
        status, "HTTP_422_UNPROCESSABLE_CONTENT", 422
    )  # 422; the constant name changed in newer Starlette
    code = "business_rule_violation"

    def __init__(self, message: str) -> None:
        super().__init__(message)


class SelfDeactivationError(BusinessRuleError):
    code = "self_deactivation_forbidden"

    def __init__(self) -> None:
        super().__init__("Administrators cannot deactivate their own account")


# ----------------------------------------------------------------------
# Infrastructure resources
# ----------------------------------------------------------------------
class ServerNotFoundError(NotFoundError):
    code = "server_not_found"

    def __init__(self, identifier: object = "") -> None:
        suffix = f": {identifier}" if identifier else ""
        super().__init__(f"Server not found{suffix}")


class SpecNotFoundError(NotFoundError):
    code = "spec_not_found"

    def __init__(self, identifier: object = "") -> None:
        suffix = f": {identifier}" if identifier else ""
        super().__init__(f"Instance specification not found{suffix}")


class DuplicateServerError(ConflictError):
    code = "duplicate_server"

    def __init__(self) -> None:
        super().__init__(
            "A server with this name and provider type already exists",
            field="name",
        )


class DuplicateSpecNameError(ConflictError):
    code = "duplicate_spec_name"

    def __init__(self) -> None:
        super().__init__("An instance specification with this name exists", field="name")


class ResourceInUseError(ConflictError):
    """Deletion is blocked because other rows still reference the resource."""

    code = "resource_in_use"

    def __init__(self, message: str, *, in_use_by: dict[str, int] | None = None) -> None:
        super().__init__(message)
        if in_use_by is not None:
            self.details = {"in_use_by": in_use_by}


def register_exception_handlers(app: FastAPI) -> None:
    """Attach JSON handlers for :class:`AppError` subclasses."""

    @app.exception_handler(DatabaseUnavailable)
    async def _database_unavailable(
        _request: Request, exc: DatabaseUnavailable
    ) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=exc.payload.model_dump(mode="json"),
        )

    @app.exception_handler(AppError)
    async def _app_error(_request: Request, exc: AppError) -> JSONResponse:
        body: dict[str, Any] = {"code": exc.code, "message": exc.message}
        if exc.details is not None:
            body["details"] = exc.details
        headers: dict[str, str] = {}
        if exc.status_code == status.HTTP_401_UNAUTHORIZED:
            # RFC 6750: 401 responses must advertise the auth scheme.
            headers["WWW-Authenticate"] = "Bearer"
        return JSONResponse(
            status_code=exc.status_code, content=body, headers=headers
        )
