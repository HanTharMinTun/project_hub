"""Provisioning job endpoints (ADMIN only).

    GET  /api/v1/jobs                  list / filter / paginate provisioning jobs
    GET  /api/v1/jobs/{job_id}         one job + its full execution history
    POST /api/v1/jobs/{job_id}/retry   re-queue a FAILED job

Jobs are executed by the background worker pool (see
:mod:`app.services.job_runner` / :mod:`app.services.job_queue`), so none of these
handlers talks to Docker or Proxmox and none of them waits for a provider: the
retry only flips ``FAILED -> QUEUED``, commits and dispatches.

Every route depends on ``AdminUser``: a STUDENT receives ``403
admin_required`` and an anonymous caller ``401``.
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, Query, status

from app.api.dependencies import AdminUser, JobServiceDep
from app.schemas.job import (
    JobDetail,
    JobListQuery,
    JobOperationLiteral,
    JobStatusLiteral,
    PaginatedJobs,
)

router = APIRouter(prefix="/jobs", tags=["jobs"])


def list_query(
    page: int = Query(1, ge=1, description="1-based page number."),
    limit: int = Query(20, ge=1, le=100, description="Page size (1-100)."),
    status_filter: JobStatusLiteral | None = Query(
        None, alias="status", description="Filter by job status."
    ),
    operation: JobOperationLiteral | None = Query(
        None, description="Filter by operation (CREATE or DELETE)."
    ),
    request_id: uuid.UUID | None = Query(
        None, description="Only jobs of this instance request."
    ),
    server_id: uuid.UUID | None = Query(
        None, description="Only jobs targeting this server."
    ),
) -> JobListQuery:
    """Validate and package the job list query parameters."""
    return JobListQuery(
        page=page,
        limit=limit,
        status=status_filter,
        operation=operation,
        request_id=request_id,
        server_id=server_id,
    )


@router.get(
    "",
    response_model=PaginatedJobs,
    summary="List provisioning jobs (ADMIN only)",
    description=(
        "Newest first. Filter by `status`, `operation`, `request_id` or "
        "`server_id`. This is the queue view: `QUEUED`/`RUNNING` rows are the "
        "work the background workers still have to do."
    ),
    responses={403: {"description": "Administrator privileges required"}},
)
async def list_jobs(
    actor: AdminUser,
    service: JobServiceDep,
    query: JobListQuery = Depends(list_query),
) -> PaginatedJobs:
    return await service.list_jobs(query)


@router.get(
    "/{job_id}",
    response_model=JobDetail,
    summary="View a provisioning job and its execution history (ADMIN only)",
    description=(
        "Returns the job (status, provider id, timings, last error) plus the "
        "chronological history of every step: queued, started, provider id "
        "recorded, succeeded/failed, retried. The history survives restarts "
        "because it is stored in `audit_logs`."
    ),
    responses={
        403: {"description": "Administrator privileges required"},
        404: {"description": "Job not found"},
    },
)
async def get_job(
    job_id: uuid.UUID,
    actor: AdminUser,
    service: JobServiceDep,
) -> JobDetail:
    return await service.get_job_detail(job_id)


@router.post(
    "/{job_id}/retry",
    response_model=JobDetail,
    status_code=status.HTTP_200_OK,
    summary="Retry a failed provisioning job (ADMIN only)",
    description=(
        "Moves a `FAILED` job back to `QUEUED` and hands it to a background "
        "worker - the response does not wait for Docker/Proxmox. The same job "
        "row is reused, so `provider_job_id` is kept and the retry adopts an "
        "already created container/VM instead of creating a duplicate. Only "
        "`FAILED` jobs can be retried (`409 job_not_retryable`); a job whose "
        "request is already COMPLETED/CANCELLED/REJECTED, or that has another "
        "active job for the same request, is refused as well."
    ),
    responses={
        403: {"description": "Administrator privileges required"},
        404: {"description": "Job not found"},
        409: {
            "description": (
                "The job is not retryable (`job_not_retryable`) or another job "
                "of the same request is still active (`duplicate_active_job`)"
            )
        },
    },
)
async def retry_job(
    job_id: uuid.UUID,
    actor: AdminUser,
    service: JobServiceDep,
) -> JobDetail:
    return await service.retry_job(job_id, actor=actor)


__all__ = ["router"]
