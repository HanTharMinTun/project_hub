"""Schemas for asynchronous provisioning job management.

Covers ``/api/v1/jobs`` (ADMIN only):

* ``JobRead``        one ``provisioning_jobs`` row (status, provider id, timing)
* ``JobEventRead``   one entry of the job's execution history (``audit_logs``)
* ``JobDetail``      ``JobRead`` + the full, oldest-first execution history
* ``JobListQuery``   filters for ``GET /api/v1/jobs``
* ``PaginatedJobs``  a page of jobs

Status and operation values mirror :class:`app.models.enums.JobStatus` /
:class:`app.models.enums.JobOperation` and the database CHECK constraints.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import Field

from app.schemas.base import ORMSchema, SchemaBase
from app.schemas.user import PaginationMeta

JobStatusLiteral = Literal["QUEUED", "RUNNING", "SUCCESS", "FAILED", "CANCELLED"]
JobOperationLiteral = Literal["CREATE", "DELETE"]

#: Every job status, in lifecycle order (also used for validation messages).
JOB_STATUSES: tuple[str, ...] = ("QUEUED", "RUNNING", "SUCCESS", "FAILED", "CANCELLED")

#: Operations a job can carry.
JOB_OPERATIONS: tuple[str, ...] = ("CREATE", "DELETE")


class JobRead(ORMSchema):
    """Representation of a single provisioning job."""

    id: uuid.UUID
    request_id: uuid.UUID | None = None
    server_id: uuid.UUID
    operation: JobOperationLiteral
    status: JobStatusLiteral
    provider_job_id: str | None = Field(
        default=None,
        description="Identifier returned by Docker/Proxmox for the resource.",
    )
    error_message: str | None = Field(
        default=None, description="Last failure reason (cleared by a retry)."
    )
    started_at: datetime | None = None
    completed_at: datetime | None = None
    created_at: datetime


class JobEventRead(SchemaBase):
    """One step of a job's execution history.

    Derived from ``audit_logs`` rows scoped to the job (``entity_type =
    'provisioning_job'``), so the history is complete even when the job row
    itself only ever holds its current status.
    """

    id: uuid.UUID
    action: str = Field(examples=["job.queued", "job.started", "job.succeeded"])
    status: JobStatusLiteral = Field(description="Job status after this step.")
    previous_status: JobStatusLiteral | None = None
    provider_job_id: str | None = None
    error_message: str | None = None
    actor_id: uuid.UUID | None = None
    created_at: datetime


class JobDetail(JobRead):
    """A job plus its execution history (oldest first)."""

    history: list[JobEventRead] = Field(default_factory=list)


class JobListQuery(SchemaBase):
    """Query parameters for ``GET /api/v1/jobs``."""

    page: int = Field(default=1, ge=1)
    limit: int = Field(default=20, ge=1, le=100)
    status: JobStatusLiteral | None = Field(
        default=None, description="Filter by job status."
    )
    operation: JobOperationLiteral | None = Field(
        default=None, description="Filter by operation (CREATE/DELETE)."
    )
    request_id: uuid.UUID | None = Field(
        default=None, description="Only jobs of this instance request."
    )
    server_id: uuid.UUID | None = Field(
        default=None, description="Only jobs targeting this server."
    )

    @property
    def offset(self) -> int:
        return (self.page - 1) * self.limit


class PaginatedJobs(SchemaBase):
    items: list[JobRead]
    pagination: PaginationMeta


__all__ = [
    "JOB_OPERATIONS",
    "JOB_STATUSES",
    "JobDetail",
    "JobEventRead",
    "JobListQuery",
    "JobOperationLiteral",
    "JobRead",
    "JobStatusLiteral",
    "PaginatedJobs",
]
