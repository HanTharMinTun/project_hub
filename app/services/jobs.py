"""Provisioning job management service (ADMIN only).

Read side
---------
* ``GET /api/v1/jobs``             filter / paginate the provisioning queue;
* ``GET /api/v1/jobs/{job_id}``    one job **plus its execution history**.

Write side
----------
* ``POST /api/v1/jobs/{job_id}/retry`` puts a ``FAILED`` job back into
  ``QUEUED`` and hands it to the background worker.  The very same row is
  reused, so the provider reconciliation data (``provider_job_id``) survives and
  a retry can never create a second container/VM.

The retry is intentionally the *only* mutating endpoint: jobs are executed by the
worker pool, never inside an HTTP handler, so no route ever waits for Docker or
Proxmox.

Execution history is read from ``audit_logs`` (``entity_type =
'provisioning_job'``): every claim, provider id, success, failure and retry is
appended there, which keeps the trail complete even though the job row itself
only carries its current status.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.models.enums import JobStatus, RequestStatus
from app.models.provisioning_job import ProvisioningJob
from app.models.user import User
from app.repositories.audit_log import AuditLogRepository
from app.repositories.provisioning_job import ProvisioningJobRepository
from app.repositories.request import InstanceRequestRepository
from app.schemas.job import (
    JOB_STATUSES,
    JobDetail,
    JobEventRead,
    JobListQuery,
    JobRead,
    PaginatedJobs,
)
from app.schemas.user import PaginationMeta
from app.services.job_queue import job_queue
from app.services.job_workflow import (
    DuplicateActiveJobError,
    JobNotFoundError,
    JobNotRetryableError,
    is_retryable,
)

logger = get_logger(__name__)

#: ``audit_logs.entity_type`` used for every job history entry.
HISTORY_ENTITY = "provisioning_job"

#: Request states from which a retry makes no sense any more.
DEAD_REQUEST_STATUSES = frozenset(
    {
        RequestStatus.COMPLETED.value,
        RequestStatus.CANCELLED.value,
        RequestStatus.REJECTED.value,
    }
)


def _pagination(page: int, limit: int, total: int) -> PaginationMeta:
    pages = (total + limit - 1) // limit if total else 0
    return PaginationMeta(
        page=page,
        limit=limit,
        total=total,
        pages=pages,
        has_next=page < pages,
        has_previous=page > 1,
    )


def _status_or_default(value: Any, default: str | None) -> str | None:
    """Keep the history schema honest even if an old audit row lacks a status."""
    return value if value in JOB_STATUSES else default


class ProvisioningJobService:
    def __init__(
        self,
        session: AsyncSession,
        *,
        enqueue: Callable[[uuid.UUID], bool] | None = None,
    ) -> None:
        self.session = session
        self.jobs = ProvisioningJobRepository(session)
        self.requests = InstanceRequestRepository(session)
        self.audit = AuditLogRepository(session)
        self._enqueue = enqueue or job_queue.enqueue

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------
    async def list_jobs(self, query: JobListQuery) -> PaginatedJobs:
        """Paginated listing with status / operation / request / server filters."""
        filters = {
            "status": query.status,
            "operation": query.operation,
            "request_id": query.request_id,
            "server_id": query.server_id,
        }
        total = await self.jobs.count(**filters)
        items = await self.jobs.search(
            **filters, limit=query.limit, offset=query.offset
        )
        return PaginatedJobs(
            items=[JobRead.model_validate(item) for item in items],
            pagination=_pagination(query.page, query.limit, total),
        )

    async def get_job(self, job_id: uuid.UUID) -> ProvisioningJob:
        """One job or ``404``."""
        job = await self.jobs.get(job_id)
        if job is None:
            raise JobNotFoundError(job_id)
        return job

    async def get_job_detail(self, job_id: uuid.UUID) -> JobDetail:
        """One job plus its full execution history (oldest first)."""
        return await self._detail(await self.get_job(job_id))

    # ------------------------------------------------------------------
    # Retry
    # ------------------------------------------------------------------
    async def retry_job(self, job_id: uuid.UUID, *, actor: User) -> JobDetail:
        """Re-queue a ``FAILED`` job without risking a duplicate resource.

        Guarantees:

        1. the row is locked, so two concurrent retries serialise and the second
           one sees ``QUEUED`` and is refused (``409 job_not_retryable``);
        2. only ``FAILED`` jobs can be retried - a queued, running or already
           successful job is never re-executed;
        3. a job whose request is ``COMPLETED``/``CANCELLED``/``REJECTED`` is
           refused, and so is a retry while another job of the same request is
           still active (``409 duplicate_active_job``);
        4. ``provider_job_id`` is kept, so the worker can adopt an existing
           container/VM instead of creating a new one;
        5. the job is handed to the background worker *after* the commit, so the
           HTTP response never waits for the provider.
        """
        job = await self.jobs.get_for_update(job_id)
        if job is None:
            raise JobNotFoundError(job_id)
        if not is_retryable(job.status):
            raise JobNotRetryableError(job.status)

        if job.request_id is not None:
            request = await self.requests.get_for_update(job.request_id)
            if request is not None and request.status in DEAD_REQUEST_STATUSES:
                raise JobNotRetryableError(
                    job.status,
                    reason=f"the owning request is {request.status}",
                )
            if await self.jobs.exists_active_for_request(
                job.request_id, exclude_id=job.id
            ):
                raise DuplicateActiveJobError(job.request_id)

        previous_status = job.status
        await self.jobs.apply_status(job, JobStatus.QUEUED)
        await self.audit.record(
            action="job.retried",
            actor_id=actor.id,
            entity_type=HISTORY_ENTITY,
            entity_id=job.id,
            details={
                "status": JobStatus.QUEUED.value,
                "previous_status": previous_status,
                "provider_job_id": job.provider_job_id,
                "retried_by": str(actor.id),
            },
        )
        await self.session.commit()
        await self.session.refresh(job)

        # Only now dispatch: the worker runs in its own session, so it must see
        # the committed QUEUED row.
        dispatched = self._enqueue(job.id)
        logger.info(
            "Admin %s re-queued job %s (%s, dispatched=%s)",
            actor.id,
            job.id,
            previous_status,
            dispatched,
        )
        return await self._detail(job)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------
    async def _detail(self, job: ProvisioningJob) -> JobDetail:
        rows = await self.audit.list_for_entity(
            entity_type=HISTORY_ENTITY,
            entity_id=job.id,
            limit=200,
            oldest_first=True,
        )
        base = JobRead.model_validate(job)
        return JobDetail(
            **base.model_dump(),
            history=[self._history_entry(row) for row in rows],
        )

    @staticmethod
    def _history_entry(row: Any) -> JobEventRead:
        details = row.details or {}
        return JobEventRead(
            id=row.id,
            action=row.action,
            status=_status_or_default(details.get("status"), JobStatus.QUEUED.value),
            previous_status=_status_or_default(details.get("previous_status"), None),
            provider_job_id=details.get("provider_job_id"),
            error_message=details.get("error_message"),
            actor_id=row.actor_id,
            created_at=row.created_at,
        )


__all__ = ["ProvisioningJobService"]

