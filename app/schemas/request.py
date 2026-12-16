"""Schemas for the instance request / approval workflow.

Covers the student API (``/api/v1/requests``) and the admin API
(``/api/v1/admin/requests``):

* ``RequestCreate``        body of ``POST /api/v1/requests``
* ``RequestApproval``      body of ``POST /admin/requests/{id}/approve`` (optional)
* ``RequestRejection``     body of ``POST /admin/requests/{id}/reject`` - the
                           reason is **required** (business rule 4)
* ``RequestCancel``        optional body of ``PATCH /requests/{id}/cancel``
* ``RequestRead``          representation returned to students and admins
* ``RequestEventRead``     one immutable ``request_events`` row

Status values mirror ``RequestStatus`` and the database CHECK constraint.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import Field, field_validator

from app.schemas.base import ORMSchema, SchemaBase
from app.schemas.user import PaginationMeta

RequestStatusLiteral = Literal[
    "PENDING",
    "APPROVED",
    "REJECTED",
    "PROVISIONING",
    "COMPLETED",
    "FAILED",
    "CANCELLED",
]

#: Statuses a student may filter on (the admin API accepts the same list).
REQUEST_STATUSES: tuple[str, ...] = (
    "PENDING",
    "APPROVED",
    "REJECTED",
    "PROVISIONING",
    "COMPLETED",
    "FAILED",
    "CANCELLED",
)

#: Longest rejection reason / comment accepted by the API.
MAX_COMMENT_LENGTH = 2000


def _clean_optional(value: str | None) -> str | None:
    """Strip a free-text field and normalise blank strings to ``None``."""
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


class RequestCreate(SchemaBase):
    """Body of ``POST /api/v1/requests``.

    Only ``spec_id``, ``name`` and (optionally) ``purpose`` are accepted: the
    owner, the ``PENDING`` status and the specification snapshot are all decided
    server-side, so a client cannot smuggle in ``status`` or ``user_id``.
    """

    spec_id: uuid.UUID = Field(description="Active specification to request.")
    name: str = Field(
        min_length=1,
        max_length=100,
        description="Instance name (unique per student while active).",
        examples=["bsc-thesis-api"],
    )
    purpose: str | None = Field(
        default=None,
        max_length=MAX_COMMENT_LENGTH,
        description="Why the instance is needed (shown to the reviewer).",
        examples=["Final-year project: REST API + PostgreSQL for the thesis."],
    )

    @field_validator("name")
    @classmethod
    def _clean_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("name must not be blank")
        return cleaned

    @field_validator("purpose")
    @classmethod
    def _clean_purpose(cls, value: str | None) -> str | None:
        return _clean_optional(value)


class RequestApproval(SchemaBase):
    """Body of ``POST /api/v1/admin/requests/{request_id}/approve``.

    The body is optional.  ``server_id`` pins the target host for the
    provisioning job; when omitted the healthiest server matching the
    specification type is selected automatically.  ``comment`` is stored on the
    approval event.
    """

    server_id: uuid.UUID | None = Field(
        default=None,
        description="Target server for the provisioning job (auto-selected when omitted).",
    )
    comment: str | None = Field(default=None, max_length=MAX_COMMENT_LENGTH)

    @field_validator("comment")
    @classmethod
    def _clean_comment(cls, value: str | None) -> str | None:
        return _clean_optional(value)


class RequestRejection(SchemaBase):
    """Body of ``POST /api/v1/admin/requests/{request_id}/reject``.

    A rejection without an explanation is not accepted (business rule 4).
    """

    reason: str = Field(
        min_length=1,
        max_length=MAX_COMMENT_LENGTH,
        description="Why the request was rejected (required).",
        examples=["Quota exceeded for this semester - please re-apply next term."],
    )

    @field_validator("reason")
    @classmethod
    def _clean_reason(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("a rejection reason is required")
        return cleaned


class RequestCancel(SchemaBase):
    """Optional body of ``PATCH /api/v1/requests/{request_id}/cancel``."""

    comment: str | None = Field(default=None, max_length=MAX_COMMENT_LENGTH)

    @field_validator("comment")
    @classmethod
    def _clean_cancel_comment(cls, value: str | None) -> str | None:
        return _clean_optional(value)


class RequestSpecSnapshot(ORMSchema):
    """Specification values frozen at submission / approval time."""

    spec_id: uuid.UUID
    name: str
    instance_type: Literal["CONTAINER", "VM"]
    cpu_cores: int
    memory_mb: int
    storage_gb: int
    description: str | None = None
    is_active: bool | None = None
    captured_at: datetime | None = None


class RequestRead(ORMSchema):
    """Representation of an instance request."""

    id: uuid.UUID
    user_id: uuid.UUID
    spec_id: uuid.UUID
    name: str
    purpose: str | None = None
    status: RequestStatusLiteral
    reviewed_by: uuid.UUID | None = None
    reviewed_at: datetime | None = None
    rejection_reason: str | None = None
    spec_snapshot: dict = Field(
        default_factory=dict,
        description="Frozen specification values (never re-read from the catalogue).",
    )
    created_at: datetime
    updated_at: datetime


class RequestEventRead(ORMSchema):
    """One row of the immutable status history."""

    id: uuid.UUID
    request_id: uuid.UUID
    actor_id: uuid.UUID | None = None
    old_status: RequestStatusLiteral | None = None
    new_status: RequestStatusLiteral
    comment: str | None = None
    created_at: datetime


class RequestListQuery(SchemaBase):
    """Query parameters shared by ``GET /requests`` and ``GET /admin/requests``."""

    page: int = Field(default=1, ge=1)
    limit: int = Field(default=20, ge=1, le=100)
    status: RequestStatusLiteral | None = Field(
        default=None, description="Filter by request status."
    )
    spec_id: uuid.UUID | None = Field(
        default=None, description="Filter by requested specification."
    )
    search: str | None = Field(
        default=None,
        max_length=100,
        description="Case-insensitive match on name, purpose or specification name.",
    )

    @property
    def offset(self) -> int:
        return (self.page - 1) * self.limit


class AdminRequestListQuery(RequestListQuery):
    """Query parameters for ``GET /api/v1/admin/requests`` (adds a student filter)."""

    user_id: uuid.UUID | None = Field(default=None, description="Filter by student.")


class PaginatedRequests(SchemaBase):
    items: list[RequestRead]
    pagination: PaginationMeta


class PaginatedRequestEvents(SchemaBase):
    items: list[RequestEventRead]
    pagination: PaginationMeta


__all__ = [
    "AdminRequestListQuery",
    "PaginatedRequestEvents",
    "PaginatedRequests",
    "REQUEST_STATUSES",
    "RequestApproval",
    "RequestCancel",
    "RequestCreate",
    "RequestEventRead",
    "RequestListQuery",
    "RequestRead",
    "RequestRejection",
    "RequestSpecSnapshot",
    "RequestStatusLiteral",
]
