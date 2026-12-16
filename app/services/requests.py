"""Instance request & approval workflow service.

Student side
------------
* submit a request for an **active** specification (a snapshot of the spec is
  frozen into ``spec_snapshot`` so later catalogue edits cannot rewrite history);
* list / view **only their own** requests (``404`` for anybody else's);
* read the status history from ``request_events``;
* withdraw a request while it is still ``PENDING`` or ``APPROVED``.

Admin side
----------
* list and filter every request;
* approve - which flips the status **and** enqueues exactly one ``CREATE``
  ``provisioning_jobs`` row inside a *single* transaction, taking a
  ``SELECT ... FOR UPDATE`` lock so a double approval is impossible;
* reject - which requires a reason that is stored on the request and event.

Invariants enforced here (business rules of the stage):

1. only active specs can be requested;
2. students only ever see their own requests;
3. only ADMIN routes reach ``approve`` / ``reject`` (``AdminUser`` dependency);
4. rejection requires a non-blank reason;
5. every status change appends one ``request_events`` row;
6. approval creates a provisioning job;
7. status change + job creation share one transaction;
8. duplicate approvals are rejected (lock + transition check);
9. ``spec_snapshot`` preserves the specification values;
10. every transition is validated against :data:`ALLOWED_TRANSITIONS`.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ServerNotFoundError, SpecNotFoundError
from app.core.logging import get_logger
from app.models.enums import JobOperation, JobStatus, RequestStatus, ServerStatus
from app.models.instance_spec import InstanceSpec
from app.models.provisioning_job import ProvisioningJob
from app.models.request import InstanceRequest
from app.models.server import Server
from app.models.user import User
from app.repositories.audit_log import AuditLogRepository
from app.repositories.instance_spec import InstanceSpecRepository
from app.repositories.provisioning_job import ProvisioningJobRepository, provider_for
from app.repositories.request import InstanceRequestRepository
from app.repositories.request_event import RequestEventRepository
from app.repositories.server import ServerRepository
from app.schemas.request import (
    AdminRequestListQuery,
    PaginatedRequestEvents,
    PaginatedRequests,
    RequestApproval,
    RequestCreate,
    RequestEventRead,
    RequestListQuery,
    RequestRead,
)
from app.schemas.user import PaginationMeta
from app.services.request_workflow import (
    ACTIVE_STATUSES,
    DuplicateActiveRequestError,
    DuplicateApprovalError,
    InactiveSpecError,
    ProvisioningJobError,
    RequestNotFoundError,
    coerce_status,
    ensure_transition,
    transition,
)

logger = get_logger(__name__)

ENTITY = "instance_request"


def _now() -> datetime:
    """Timezone-aware UTC timestamp (matches the ``TIMESTAMPTZ`` columns)."""
    return datetime.now(timezone.utc)


def spec_snapshot(spec: InstanceSpec, *, captured_by: uuid.UUID | None = None) -> dict[str, Any]:
    """Freeze the specification values into a JSONB-ready dictionary.

    The snapshot is written on submission and refreshed on approval, but it is
    never derived from the live catalogue when reading a request - that is what
    makes ``spec_snapshot`` an immutable record of *what was requested*.
    """
    snapshot: dict[str, Any] = {
        "spec_id": str(spec.id),
        "name": spec.name,
        "instance_type": spec.instance_type,
        "cpu_cores": spec.cpu_cores,
        "memory_mb": spec.memory_mb,
        "storage_gb": spec.storage_gb,
        "description": spec.description,
        "is_active": spec.is_active,
        "captured_at": _now().isoformat(),
    }
    if captured_by is not None:
        snapshot["captured_by"] = str(captured_by)
    return snapshot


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


class InstanceRequestService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.requests = InstanceRequestRepository(session)
        self.events = RequestEventRepository(session)
        self.jobs = ProvisioningJobRepository(session)
        self.specs = InstanceSpecRepository(session)
        self.servers = ServerRepository(session)
        self.audit = AuditLogRepository(session)


    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------
    async def _audit(
        self,
        *,
        action: str,
        actor: User,
        request: InstanceRequest,
        details: dict | None = None,
    ) -> None:
        await self.audit.record(
            action=action,
            actor_id=actor.id,
            entity_type=ENTITY,
            entity_id=request.id,
            details=details or {},
        )

    async def _commit(self) -> None:
        """Commit the unit of work; the caller's ``except`` path rolls back."""
        await self.session.commit()

    async def _ok_or_404(self, spec_id: uuid.UUID) -> InstanceSpec:
        """Return the spec or ``404``; inactive specs are handled separately."""
        spec = await self.specs.get(spec_id)
        if spec is None:
            raise SpecNotFoundError(spec_id)
        return spec

    async def _owned_or_404(
        self, request_id: uuid.UUID, *, user: User, for_update: bool = False
    ) -> InstanceRequest:
        """Owner-scoped fetch - another student's request is a ``404``."""
        request = (
            await self.requests.get_owned_for_update(request_id, user_id=user.id)
            if for_update
            else await self.requests.get_owned(request_id, user_id=user.id)
        )
        if request is None:
            raise RequestNotFoundError(request_id)
        return request

    async def _any_or_404(
        self, request_id: uuid.UUID, *, for_update: bool = False
    ) -> InstanceRequest:
        request = (
            await self.requests.get_for_update(request_id)
            if for_update
            else await self.requests.get(request_id)
        )
        if request is None:
            raise RequestNotFoundError(request_id)
        return request

    async def _refresh(self, request: InstanceRequest) -> InstanceRequest:
        """Reload server-side defaults (``updated_at``) after a commit."""
        await self.session.refresh(request)
        return request

    @staticmethod
    def _to_read(request: InstanceRequest) -> RequestRead:
        return RequestRead.model_validate(request)

    # ------------------------------------------------------------------
    # Student: create
    # ------------------------------------------------------------------
    async def create_request(
        self, *, payload: RequestCreate, actor: User
    ) -> InstanceRequest:
        """Submit a request for an active specification.

        The row is created as ``PENDING`` with a frozen ``spec_snapshot`` and an
        opening ``request_events`` row (``NULL -> PENDING``) so the history is
        complete from the very first moment.
        """
        spec = await self._ok_or_404(payload.spec_id)
        if not spec.is_active:
            raise InactiveSpecError(spec.id)

        active_values = tuple(s.value for s in ACTIVE_STATUSES)
        if await self.requests.exists_active_name(
            user_id=actor.id, name=payload.name, active_statuses=active_values
        ):
            raise DuplicateActiveRequestError(payload.name)

        request = InstanceRequest(
            user_id=actor.id,
            spec_id=spec.id,
            name=payload.name,
            purpose=payload.purpose,
            status=RequestStatus.PENDING.value,
            spec_snapshot=spec_snapshot(spec, captured_by=actor.id),
        )
        self.session.add(request)
        await self.session.flush()
        await self.session.refresh(request)

        await self.events.append(
            request_id=request.id,
            actor_id=actor.id,
            old_status=None,
            new_status=RequestStatus.PENDING.value,
            comment="Request submitted",
        )
        await self._audit(
            action="request.created",
            actor=actor,
            request=request,
            details={
                "name": request.name,
                "spec_id": str(spec.id),
                "instance_type": spec.instance_type,
                "status": request.status,
            },
        )
        await self._commit()
        await self._refresh(request)
        logger.info(
            "Student %s created request %s for spec %s",
            actor.id,
            request.id,
            spec.id,
        )
        return request

    # ------------------------------------------------------------------
    # Student: read
    # ------------------------------------------------------------------
    async def get_request(
        self, request_id: uuid.UUID, *, actor: User
    ) -> InstanceRequest:
        """Owner-scoped read - another student's request is ``404``."""
        return await self._owned_or_404(request_id, user=actor)

    async def list_requests(
        self, query: RequestListQuery, *, actor: User
    ) -> PaginatedRequests:
        """Paginated listing restricted to the caller's own requests."""
        filters = {
            "user_id": actor.id,  # never taken from the query string
            "status": query.status,
            "spec_id": query.spec_id,
            "search": query.search,
        }
        total = await self.requests.count(**filters)
        items = await self.requests.search(
            **filters, limit=query.limit, offset=query.offset
        )
        return PaginatedRequests(
            items=[self._to_read(item) for item in items],
            pagination=_pagination(query.page, query.limit, total),
        )

    async def get_history(
        self, request_id: uuid.UUID, *, actor: User, page: int = 1, limit: int = 20
    ) -> PaginatedRequestEvents:
        """Status history of one of the caller's own requests (oldest first)."""
        await self._owned_or_404(request_id, user=actor)
        return await self._history(request_id, page=page, limit=limit)

    # ------------------------------------------------------------------
    # Student: cancel
    # ------------------------------------------------------------------
    async def cancel_request(
        self,
        request_id: uuid.UUID,
        *,
        actor: User,
        comment: str | None = None,
    ) -> InstanceRequest:
        """Withdraw a ``PENDING``/``APPROVED`` request.

        Validated by the status machine: once provisioning has started (or the
        request is already terminal) the transition is refused with ``409``.
        """
        request = await self._owned_or_404(request_id, user=actor, for_update=True)
        event = transition(
            request,
            RequestStatus.CANCELLED,
            actor=actor,
            comment=comment or "Request cancelled by the student",
        )
        await self.session.flush()
        self.session.add(event)
        await self.session.flush()

        # A job that has not been claimed yet must not keep running towards a
        # cancelled request - cancel it in the same transaction.  A RUNNING job
        # is left alone: the worker checks the request status and aborts.
        cancelled_jobs = await self.jobs.cancel_queued_for_request(request.id)

        await self._audit(
            action="request.cancelled",
            actor=actor,
            request=request,
            details={
                "previous_status": event.old_status,
                "comment": event.comment,
                "cancelled_jobs": [str(job.id) for job in cancelled_jobs],
            },
        )
        await self._commit()
        await self._refresh(request)
        logger.info("Student %s cancelled request %s", actor.id, request.id)
        return request

    # ------------------------------------------------------------------
    # Admin: read
    # ------------------------------------------------------------------
    async def admin_get_request(self, request_id: uuid.UUID) -> InstanceRequest:
        """Admins can read any request."""
        return await self._any_or_404(request_id)

    async def admin_get_history(
        self, request_id: uuid.UUID, *, page: int = 1, limit: int = 20
    ) -> PaginatedRequestEvents:
        await self._any_or_404(request_id)
        return await self._history(request_id, page=page, limit=limit)

    async def admin_list_requests(
        self, query: AdminRequestListQuery
    ) -> PaginatedRequests:
        """Unrestricted listing with status / student / spec / text filters."""
        filters = {
            "user_id": query.user_id,
            "status": query.status,
            "spec_id": query.spec_id,
            "search": query.search,
        }
        total = await self.requests.count(**filters)
        items = await self.requests.search(
            **filters, limit=query.limit, offset=query.offset
        )
        return PaginatedRequests(
            items=[self._to_read(item) for item in items],
            pagination=_pagination(query.page, query.limit, total),
        )

    async def admin_get_jobs(self, request_id: uuid.UUID) -> list[ProvisioningJob]:
        """Provisioning jobs created for a request (usually exactly one)."""
        await self._any_or_404(request_id)
        return list(await self.jobs.list_for_request(request_id))

    # ------------------------------------------------------------------
    # Admin: approve
    # ------------------------------------------------------------------
    async def _resolve_server(
        self, *, spec: InstanceSpec, server_id: uuid.UUID | None
    ) -> Server:
        """Pick the server for the job: pinned by the admin or auto-selected."""
        if server_id is not None:
            server = await self.servers.get(server_id)
            if server is None:
                raise ServerNotFoundError(server_id)
            return server

        server = await self.jobs.select_server_for(spec.instance_type)
        if server is None:
            raise ProvisioningJobError(
                "No server is registered for this specification type, so the "
                "approval cannot be provisioned - register one first or pass "
                "server_id explicitly",
                details={"instance_type": spec.instance_type},
            )
        return server

    async def _history(
        self, request_id: uuid.UUID, *, page: int, limit: int
    ) -> PaginatedRequestEvents:
        """Paginated status history (oldest first) - caller checks access."""
        total = await self.events.count_for_request(request_id)
        rows = await self.events.list_for_request(
            request_id, limit=limit, offset=(page - 1) * limit
        )
        return PaginatedRequestEvents(
            items=[RequestEventRead.model_validate(row) for row in rows],
            pagination=_pagination(page, limit, total),
        )

    async def approve_request(
        self,
        request_id: uuid.UUID,
        *,
        actor: User,
        payload: RequestApproval | None = None,
    ) -> InstanceRequest:
        """Approve a pending request **and** enqueue its provisioning job.

        Everything below happens in *one* transaction (business rule 7):

        1. the request row is locked (``SELECT ... FOR UPDATE``), which makes a
           concurrent second approval wait and then fail rule 8;
        2. the ``PENDING -> APPROVED`` transition is validated (rule 10) and its
           ``request_events`` row is appended (rule 5);
        3. ``spec_snapshot`` is refreshed from the catalogue (rule 9);
        4. exactly one ``CREATE``/``QUEUED`` ``provisioning_jobs`` row is written
           for the selected or auto-selected server (rule 6);
        5. the audit trail entry is appended;
        6. a single ``COMMIT`` publishes all of it atomically - or none of it.

        Any failure (no server, unknown server, invalid transition) rolls the
        whole unit of work back, so an ``APPROVED`` request can never exist
        without its job.
        """
        approval = payload or RequestApproval()
        request = await self._any_or_404(request_id, for_update=True)

        if request.status != RequestStatus.PENDING.value:
            # Distinguish "already approved" from any other illegal move.
            if request.status in (
                RequestStatus.APPROVED.value,
                RequestStatus.PROVISIONING.value,
                RequestStatus.COMPLETED.value,
            ):
                raise DuplicateApprovalError(request.status)
            ensure_transition(request.status, RequestStatus.APPROVED)

        spec = await self._ok_or_404(request.spec_id)
        # A specification deactivated while the request awaited review can no
        # longer be provisioned (business rule 1) - refuse before anything else.
        if not spec.is_active:
            raise InactiveSpecError(spec.id)
        server = await self._resolve_server(
            spec=spec, server_id=approval.server_id
        )

        event = transition(
            request,
            RequestStatus.APPROVED,
            actor=actor,
            comment=approval.comment or "Request approved",
        )
        request.reviewed_by = actor.id
        request.reviewed_at = _now()
        request.rejection_reason = None
        # Refresh the snapshot with the values that were actually approved.
        request.spec_snapshot = spec_snapshot(spec, captured_by=actor.id)

        await self.session.flush()
        self.session.add(event)
        await self.session.flush()

        job = await self.jobs.create_job(
            request_id=request.id,
            server_id=server.id,
            operation=JobOperation.CREATE.value,
        )
        # First entry of the job's own execution history (the rest is written by
        # the background worker), in the same transaction as the job itself.
        await self.audit.record(
            action="job.queued",
            actor_id=actor.id,
            entity_type="provisioning_job",
            entity_id=job.id,
            details={
                "status": JobStatus.QUEUED.value,
                "operation": job.operation,
                "request_id": str(request.id),
                "server_id": str(server.id),
            },
        )

        await self._audit(
            action="request.approved",
            actor=actor,
            request=request,
            details={
                "previous_status": event.old_status,
                "new_status": event.new_status,
                "server_id": str(server.id),
                "job_id": str(job.id),
                "instance_type": spec.instance_type,
                "comment": event.comment,
            },
        )
        await self._commit()
        await self._refresh(request)
        logger.info(
            "Admin %s approved request %s -> job %s on server %s",
            actor.id,
            request.id,
            job.id,
            server.id,
        )
        return request

    # ------------------------------------------------------------------
    # Admin: reject
    # ------------------------------------------------------------------
    async def reject_request(
        self,
        request_id: uuid.UUID,
        *,
        actor: User,
        payload: RequestRejection,
    ) -> InstanceRequest:
        """Reject a pending request - a reason is mandatory (business rule 4).

        Rejection creates no provisioning job and leaves ``spec_snapshot``
        untouched, so the declined request remains an exact record of what was
        asked for.
        """
        reason = payload.reason.strip()
        if not reason:  # pragma: no cover - RequestRejection already rejects
            raise InvalidStatusTransitionError(
                str(RequestStatus.PENDING), str(RequestStatus.REJECTED)
            )

        request = await self._any_or_404(request_id, for_update=True)
        if request.status != RequestStatus.PENDING.value:
            if request.status in (
                RequestStatus.APPROVED.value,
                RequestStatus.PROVISIONING.value,
                RequestStatus.COMPLETED.value,
            ):
                raise DuplicateApprovalError(request.status)
            ensure_transition(request.status, RequestStatus.REJECTED)

        event = transition(
            request,
            RequestStatus.REJECTED,
            actor=actor,
            comment=reason,
        )
        request.reviewed_by = actor.id
        request.reviewed_at = _now()
        request.rejection_reason = reason

        await self.session.flush()
        self.session.add(event)
        await self.session.flush()

        await self._audit(
            action="request.rejected",
            actor=actor,
            request=request,
            details={
                "previous_status": event.old_status,
                "new_status": event.new_status,
                "reason": reason,
            },
        )
        await self._commit()
        await self._refresh(request)
        logger.info("Admin %s rejected request %s", actor.id, request.id)
        return request


# Re-exported so callers only depend on this module.
__all__ = [
    "InstanceRequestService",
    "coerce_status",
    "spec_snapshot",
]
