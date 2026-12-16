"""Repository for ``provisioning_jobs`` (Docker / Proxmox work queue).

The table *is* the queue: approval enqueues exactly one ``CREATE`` job per
approved request in the same transaction as the status change, and background
workers claim rows atomically with

    UPDATE provisioning_jobs SET status = 'RUNNING' ... WHERE status = 'QUEUED'

or ``SELECT ... FOR UPDATE SKIP LOCKED``, so a job is executed exactly once even
with several workers (or several application processes) running.

``server_id`` is mandatory on the table, so the target host is either pinned by
the admin or selected here from the available servers.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import case, func, or_, select, update

from app.models.enums import (
    InstanceType,
    JobOperation,
    JobStatus,
    ProviderType,
    ServerStatus,
)
from app.models.provisioning_job import ProvisioningJob
from app.models.server import Server
from app.repositories.base import BaseRepository


def _now() -> datetime:
    """Timezone-aware UTC timestamp (matches the ``TIMESTAMPTZ`` columns)."""
    return datetime.now(timezone.utc)


def provider_for(instance_type: str) -> ProviderType:
    """Map a specification type onto the provider that can realise it."""
    return (
        ProviderType.PROXMOX
        if instance_type == InstanceType.VM.value
        else ProviderType.DOCKER
    )



class ProvisioningJobRepository(BaseRepository[ProvisioningJob]):
    model = ProvisioningJob

    async def create_job(
        self,
        *,
        request_id: uuid.UUID,
        server_id: uuid.UUID,
        operation: str = JobOperation.CREATE.value,
        status: str = JobStatus.QUEUED.value,
    ) -> ProvisioningJob:
        """Enqueue a job - flushed, **not** committed (same transaction)."""
        return await self.add(
            ProvisioningJob(
                request_id=request_id,
                server_id=server_id,
                operation=operation,
                status=status,
            )
        )

    async def list_for_request(self, request_id: uuid.UUID) -> Sequence[ProvisioningJob]:
        result = await self.session.execute(
            select(ProvisioningJob)
            .where(ProvisioningJob.request_id == request_id)
            .order_by(ProvisioningJob.created_at.asc(), ProvisioningJob.id.asc())
        )
        return result.scalars().all()

    async def get_for_update(self, job_id: uuid.UUID) -> ProvisioningJob | None:
        """Fetch a job holding a ``SELECT ... FOR UPDATE`` row lock.

        Used by the retry endpoint so two concurrent retries serialise: the
        second one observes the re-queued status instead of enqueuing twice.
        """
        result = await self.session.execute(
            select(ProvisioningJob)
            .where(ProvisioningJob.id == job_id)
            .with_for_update()
        )
        return result.scalar_one_or_none()

    async def exists_active_for_request(
        self, request_id: uuid.UUID, *, exclude_id: uuid.UUID | None = None
    ) -> bool:
        """Whether the request already has a QUEUED/RUNNING job."""
        stmt = select(ProvisioningJob.id).where(
            ProvisioningJob.request_id == request_id,
            ProvisioningJob.status.in_(
                (JobStatus.QUEUED.value, JobStatus.RUNNING.value)
            ),
        )
        if exclude_id is not None:
            stmt = stmt.where(ProvisioningJob.id != exclude_id)
        return (await self.session.execute(stmt.limit(1))).first() is not None

    # ------------------------------------------------------------------
    # Claiming (exactly-once execution)
    # ------------------------------------------------------------------
    async def claim(self, job_id: uuid.UUID) -> ProvisioningJob | None:
        """Atomically move **this** job ``QUEUED -> RUNNING``.

        Returns ``None`` when another worker got there first (or the job was
        cancelled / already finished).  The conditional ``UPDATE`` is the only
        way in, which is what makes duplicate execution impossible.
        """
        result = await self.session.execute(
            update(ProvisioningJob)
            .where(
                ProvisioningJob.id == job_id,
                ProvisioningJob.status == JobStatus.QUEUED.value,
            )
            .values(
                status=JobStatus.RUNNING.value,
                started_at=_now(),
                completed_at=None,
                error_message=None,
            )
            .returning(ProvisioningJob.id)
            .execution_options(synchronize_session=False)
        )
        if result.scalar_one_or_none() is None:
            return None
        return await self.session.get(ProvisioningJob, job_id, populate_existing=True)

    async def claim_next(self) -> ProvisioningJob | None:
        """Claim the oldest QUEUED job, skipping rows another worker holds."""
        stmt = (
            select(ProvisioningJob)
            .where(ProvisioningJob.status == JobStatus.QUEUED.value)
            .order_by(ProvisioningJob.created_at.asc(), ProvisioningJob.id.asc())
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        job = (await self.session.execute(stmt)).scalar_one_or_none()
        if job is None:
            return None
        job.status = JobStatus.RUNNING.value
        job.started_at = _now()
        job.completed_at = None
        job.error_message = None
        await self.session.flush()
        return job

    async def requeue_stale(self, *, older_than_seconds: int) -> list[uuid.UUID]:
        """Re-queue RUNNING jobs left behind by a crashed or killed worker.

        Only rows whose ``started_at`` is older than the lease are touched, so a
        live worker in another process is never robbed of its job.  The provider
        id is deliberately kept: the next attempt uses it to adopt a resource
        that was already created instead of creating a duplicate.
        """
        cutoff = _now() - timedelta(seconds=max(older_than_seconds, 0))
        result = await self.session.execute(
            update(ProvisioningJob)
            .where(
                ProvisioningJob.status == JobStatus.RUNNING.value,
                or_(
                    ProvisioningJob.started_at.is_(None),
                    ProvisioningJob.started_at < cutoff,
                ),
            )
            .values(
                status=JobStatus.QUEUED.value,
                started_at=None,
                completed_at=None,
                error_message=(
                    "Interrupted while RUNNING (worker stopped) - re-queued "
                    "for another attempt"
                ),
            )
            .returning(ProvisioningJob.id)
            .execution_options(synchronize_session=False)
        )
        return list(result.scalars().all())

    # ------------------------------------------------------------------
    # Status writes
    # ------------------------------------------------------------------
    async def apply_status(
        self,
        job: ProvisioningJob,
        status: JobStatus,
        *,
        provider_job_id: str | None = None,
        error_message: str | None = None,
    ) -> ProvisioningJob:
        """Set the status plus the timestamps that belong to it.

        Timestamps are derived here (never by the caller) so the
        ``completed_at >= started_at`` CHECK can never be violated by accident.
        """
        job.status = status.value
        if status is JobStatus.RUNNING:
            job.started_at = job.started_at or _now()
            job.completed_at = None
            job.error_message = None
        elif status is JobStatus.QUEUED:
            job.started_at = None
            job.completed_at = None
            job.error_message = None
        else:  # SUCCESS / FAILED / CANCELLED
            job.completed_at = _now()
            job.error_message = error_message if status is JobStatus.FAILED else None
        if provider_job_id is not None:
            job.provider_job_id = provider_job_id
        await self.session.flush()
        return job

    async def cancel_queued_for_request(
        self, request_id: uuid.UUID
    ) -> list[ProvisioningJob]:
        """Cancel every QUEUED job of a request (used when it is withdrawn).

        RUNNING jobs are left alone - the worker notices the cancelled request
        itself and leaves the provider untouched.
        """
        result = await self.session.execute(
            select(ProvisioningJob)
            .where(
                ProvisioningJob.request_id == request_id,
                ProvisioningJob.status == JobStatus.QUEUED.value,
            )
            .with_for_update()
        )
        jobs = list(result.scalars().all())
        for job in jobs:
            await self.apply_status(job, JobStatus.CANCELLED)
        return jobs

    # ------------------------------------------------------------------
    # Search + pagination (GET /api/v1/jobs)
    # ------------------------------------------------------------------
    def _filters(
        self,
        *,
        status: str | None,
        operation: str | None,
        request_id: uuid.UUID | None,
        server_id: uuid.UUID | None,
    ) -> list[Any]:
        clauses: list[Any] = []
        if status is not None:
            clauses.append(ProvisioningJob.status == status)
        if operation is not None:
            clauses.append(ProvisioningJob.operation == operation)
        if request_id is not None:
            clauses.append(ProvisioningJob.request_id == request_id)
        if server_id is not None:
            clauses.append(ProvisioningJob.server_id == server_id)
        return clauses

    async def search(
        self,
        *,
        status: str | None = None,
        operation: str | None = None,
        request_id: uuid.UUID | None = None,
        server_id: uuid.UUID | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> Sequence[ProvisioningJob]:
        """Filtered, newest-first, paginated listing."""
        stmt = select(ProvisioningJob)
        for clause in self._filters(
            status=status,
            operation=operation,
            request_id=request_id,
            server_id=server_id,
        ):
            stmt = stmt.where(clause)
        stmt = (
            stmt.order_by(ProvisioningJob.created_at.desc(), ProvisioningJob.id.desc())
            .limit(limit)
            .offset(offset)
        )
        return (await self.session.execute(stmt)).scalars().all()

    async def count(
        self,
        *,
        status: str | None = None,
        operation: str | None = None,
        request_id: uuid.UUID | None = None,
        server_id: uuid.UUID | None = None,
    ) -> int:
        """Total rows matching the same filters (used for pagination)."""
        stmt = select(func.count()).select_from(ProvisioningJob)
        for clause in self._filters(
            status=status,
            operation=operation,
            request_id=request_id,
            server_id=server_id,
        ):
            stmt = stmt.where(clause)
        return int((await self.session.execute(stmt)).scalar_one())

    async def select_server_for(
        self, instance_type: str
    ) -> Server | None:
        """Pick the best server able to host ``instance_type``.

        Order of preference: servers of the matching provider type, then by
        status (ONLINE > MAINTENANCE > OFFLINE) and finally by the fewest
        unfinished jobs, so load is spread across the fleet.
        """
        provider = provider_for(instance_type)
        pending_jobs = (
            select(func.count(ProvisioningJob.id))
            .where(
                ProvisioningJob.server_id == Server.id,
                ProvisioningJob.status.in_(
                    (JobStatus.QUEUED.value, JobStatus.RUNNING.value)
                ),
            )
            .correlate(Server)
            .scalar_subquery()
        )
        status_rank = case(
            (Server.status == ServerStatus.ONLINE.value, 0),
            (Server.status == ServerStatus.MAINTENANCE.value, 1),
            else_=2,
        )
        stmt = (
            select(Server)
            .where(Server.provider_type == provider.value)
            .order_by(status_rank, pending_jobs.asc(), Server.created_at.asc())
            .limit(1)
        )
        return (await self.session.execute(stmt)).scalar_one_or_none()


__all__ = ["ProvisioningJobRepository", "provider_for"]
