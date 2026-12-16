"""User-management schemas (admin-facing).

``UserPublic`` (in :mod:`app.schemas.auth`) is reused for responses so a
password hash can never be serialized.
"""

from __future__ import annotations

from pydantic import EmailStr, Field, field_validator

from app.schemas.auth import UserPublic
from app.schemas.base import SchemaBase

_STRONG_PASSWORD = Field(
    min_length=8,
    max_length=128,
    description="At least 8 characters. Stored only as an Argon2id hash.",
)


class StudentCreate(SchemaBase):
    """Body of ``POST /api/v1/users``.

    ``role`` is intentionally **absent**: every account created here is a
    STUDENT, decided server-side.
    """

    username: str = Field(
        min_length=3,
        max_length=50,
        pattern=r"^[A-Za-z0-9._-]+$",
        description="Unique login handle (letters, digits, dot, underscore, dash).",
        examples=["jdoe"],
    )
    email: EmailStr = Field(description="Unique email address.", examples=["jdoe@uni.edu"])
    password: str = _STRONG_PASSWORD
    full_name: str = Field(
        min_length=1, max_length=150, examples=["Jane Doe"]
    )
    is_active: bool = Field(default=True, description="Whether the account can log in.")

    @field_validator("username")
    @classmethod
    def _normalise_username(cls, value: str) -> str:
        return value.strip().lower()

    @field_validator("full_name")
    @classmethod
    def _strip_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("full_name must not be blank")
        return cleaned


class StudentUpdate(SchemaBase):
    """Body of ``PUT /api/v1/users/{user_id}`` (full replacement of editable fields).

    Every field is required, matching PUT semantics. ``role`` and
    ``password_hash`` are not part of the model at all.
    """

    username: str = Field(min_length=3, max_length=50, pattern=r"^[A-Za-z0-9._-]+$")
    email: EmailStr
    full_name: str = Field(min_length=1, max_length=150)

    @field_validator("username")
    @classmethod
    def _normalise_username(cls, value: str) -> str:
        return value.strip().lower()

    @field_validator("full_name")
    @classmethod
    def _strip_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("full_name must not be blank")
        return cleaned


class UserStatusUpdate(SchemaBase):
    """Body of ``PATCH /api/v1/users/{user_id}/status``."""

    is_active: bool = Field(description="True to activate, False to deactivate.")


class UserListQuery(SchemaBase):
    """Query parameters for ``GET /api/v1/users``."""

    limit: int = Field(default=20, ge=1, le=100, description="Page size (1-100).")
    page: int = Field(default=1, ge=1, description="1-based page number.")
    search: str | None = Field(
        default=None,
        max_length=100,
        description="Case-insensitive match on username, email or full name.",
    )
    is_active: bool | None = Field(
        default=None, description="Filter by account status."
    )

    @property
    def offset(self) -> int:
        return (self.page - 1) * self.limit


class PaginationMeta(SchemaBase):
    """Paging metadata returned alongside a page of results."""

    page: int
    limit: int
    total: int
    pages: int
    has_next: bool
    has_previous: bool


class PaginatedUsers(SchemaBase):
    """Paginated list response for ``GET /api/v1/users``."""

    items: list[UserPublic]
    pagination: PaginationMeta


__all__ = [
    "StudentCreate",
    "StudentUpdate",
    "UserStatusUpdate",
    "UserListQuery",
    "PaginationMeta",
    "PaginatedUsers",
]
