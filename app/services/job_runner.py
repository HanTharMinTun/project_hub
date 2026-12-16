"""Background execution of provisioning jobs (Docker containers / Proxmox VMs).

The HTTP handlers never touch a provider: they enqueue a ``provisioning_jobs``
row (approval) or re-queue a failed one (retry) and return immediately.  This
module is the *worker side* - :class:`JobRunner` claims one job and performs the
slow, network-bound work.

Design notes
------------
* **Exactly-once execution.**  The transition ``QUEUED -> RUNNING`` is a single
  conditional ``UPDATE``; whoever loses the race gets ``None`` and does nothing.
* **No transaction is held across provider I/O.**  Each step (claim, remember
  provider id, finalise, fail) is a short, self-contained transaction, so a slow
  Docker/Proxmox call never blocks a database connection.
* **Idempotent retries.**  A retried job keeps its ``provider_job_id`` and uses a
  deterministic provider name (``<request name>-<request id prefix>``), so a
  retry *adopts* an already created resource instead of creating a second one.
  ``instances.request_id`` is UNIQUE as the final backstop, and an existing
  ``instances`` row short-circuits the whole provider call.
* **Errors are data.**  Provider failures and unexpected exceptions are recorded
  on the job (``FAILED`` + ``error_message``), in the audit trail and, when the
  request was mid-provisioning, as a ``PROVISIONING -> FAILED`` event.  The
  worker itself never propagates them.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import get_logger
from app.db.session import AsyncSessionLocal
from app.infrastructure.base import (
    InfrastructureError,
    ProviderClient,
    ProviderInstance,
)
from app.infrastructure.health import build_provider_client
from app.models.enums import (
    InstanceStatus,
    InstanceType,
    JobOperation,
    JobStatus,
    RequestStatus,
)
from app.models.instance import Instance
from app.models.provisioning_job import ProvisioningJob
from app.repositories.audit_log import AuditLogRepository
from app.repositories.instance import InstanceRepository
from app.repositories.instance_spec import InstanceSpecRepository
from app.repositories.provisioning_job import ProvisioningJobRepository
from app.repositories.request import InstanceRequestRepository
from app.repositories.request_event import RequestEventRepository
from app.repositories.server import ServerRepository
from app.services.request_workflow import can_transition, transition

logger = get_logger(__name__)

#: ``audit_logs.entity_type`` used for every job history entry.
ENTITY = "provisioning_job"

#: ``error_message`` is TEXT, but a message this long is already noise.
MAX_ERROR_LENGTH = 1000

AsyncSessionFactory = Callable[[], AsyncSession]


def utcnow() -> datetime:
    """Timezone-aware UTC timestamp (matches the ``TIMESTAMPTZ`` columns)."""
    return datetime.now(timezone.utc)


def provider_instance_name(*, name: str, request_id: uuid.UUID) -> str:
    """Deterministic provider-side name for the resource of a request.

    Determinism is the idempotency key of a retried ``CREATE``: the same request
    always maps to the same provider name, so a retry can *find* the container a
    previous attempt created instead of creating a second one.
    """
    return f"{name}-{str(request_id)[:8]}"


def image_for(instance_type: str) -> str:
    """Default image for a specification type (the catalogue has no image)."""
    if instance_type == InstanceType.VM.value:
        return settings.DEFAULT_VM_IMAGE
    return settings.DEFAULT_CONTAINER_IMAGE


def instance_status_for(provider_status: str | None) -> str:
    """Map a provider status onto the ``instances.status`` vocabulary."""
    normalized = (provider_status or "").strip().upper()
    if normalized in {"RUNNING", "STARTED", "ACTIVE", "OK"}:
        return InstanceStatus.RUNNING.value
    return InstanceStatus.CREATING.value


def _is_provider_failure(exc: BaseException) -> bool:
    """Whether ``exc`` came from talking to Docker/Proxmox (vs. our own code).

    Provider clients are third-party-ish adapters: they may raise
    :class:`InfrastructureError`, the SDK's own exception type, or an
    ``OSError``/timeout/``RuntimeError``.  All of those mean "the provider did
    not answer", so the worker treats them as a provider failure.  Errors that
    indicate a bug in *our* code (``AttributeError``, ``TypeError``, ...) are
    never swallowed by reconciliation.
    """
    if isinstance(exc, InfrastructureError):
        return True
    if isinstance(exc, (asyncio.CancelledError, KeyboardInterrupt, SystemExit)):
        return False
    if isinstance(exc, (OSError, TimeoutError, RuntimeError)):
        return True
    return hasattr(exc, "status_code") or "provider" in type(exc).__name__.lower()


class ProviderReconciliationError(InfrastructureError):
    """The provider cannot confirm whether a previous attempt created a resource.

    Raised instead of blindly creating again: a duplicate container is worse
    than a failed job that an administrator can retry once the provider is
    reachable.
    """


@dataclass(slots=True)
class _JobContext:
    """Everything a worker needs, read once and detached from the ORM session."""

    job_id: uuid.UUID
    operation: str
    provider_job_id: str | None
    server_id: uuid.UUID
    provider_type: str
    host: str
    port: int
    server_node: str | None = None  # Proxmox node the host belongs to
    request_id: uuid.UUID | None = None
    request_name: str | None = None
    request_status: str | None = None
    request_user_id: uuid.UUID | None = None
    request_spec_id: uuid.UUID | None = None
    instance_type: str = InstanceType.CONTAINER.value
    cpu_cores: int = 1
    memory_mb: int = 512
    storage_gb: int = 5
    spec_snapshot: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class _InstanceView:
    """Detached snapshot of an ``instances`` row."""

    id: uuid.UUID
    provider_instance_id: str
    status: str
    ip_address: str | None = None



class JobRunner:
    """Claims and executes one provisioning job at a time.

    ``session_factory`` and ``provider_factory`` are injected so tests can run
    the runner against a mock infrastructure provider (no real Docker/Proxmox
    endpoint is required).
    """

    def __init__(
        self,
        *,
        session_factory: AsyncSessionFactory | None = None,
        provider_factory: Callable[[str, str, int], ProviderClient] | None = None,
        provider_timeout: float | None = None,
    ) -> None:
        self._session_factory = session_factory or AsyncSessionLocal
        self._provider_factory = provider_factory
        self._provider_timeout = provider_timeout

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    async def run(self, job_id: uuid.UUID | None = None) -> uuid.UUID | None:
        """Claim and execute a job; returns the claimed id (or ``None``).

        ``job_id=None`` claims the oldest queued job instead, which is how an
        idle worker picks up work enqueued by another process.
        """
        claimed = await self._claim(job_id)
        if claimed is None:
            return None
        try:
            await self._execute(claimed)
        except asyncio.CancelledError:
            # Shutdown in the middle of a job: hand it back to the queue so it
            # is retried after the restart instead of looking "running" forever.
            logger.warning("Job %s interrupted by shutdown - re-queued", claimed)
            await self._release(claimed)
            raise
        except Exception as exc:  # noqa: BLE001 - a worker must never die
            logger.exception("Job %s failed with an unexpected error", claimed)
            await self._fail(claimed, exc)
        return claimed

    async def requeue_stale_jobs(self) -> list[uuid.UUID]:
        """Re-queue jobs abandoned by a crashed worker (called on startup)."""
        async with self._session_factory() as session:
            jobs = ProvisioningJobRepository(session)
            requeued = await jobs.requeue_stale(
                older_than_seconds=settings.JOB_STALE_AFTER_SECONDS
            )
            if requeued:
                audit = AuditLogRepository(session)
                for job_id in requeued:
                    await audit.record(
                        action="job.requeued",
                        entity_type=ENTITY,
                        entity_id=job_id,
                        details={
                            "status": JobStatus.QUEUED.value,
                            "previous_status": JobStatus.RUNNING.value,
                            "error_message": (
                                "Interrupted while RUNNING - re-queued after restart"
                            ),
                        },
                    )
            await session.commit()
        if requeued:
            logger.warning(
                "Re-queued %s interrupted job(s): %s", len(requeued), requeued
            )
        return requeued

    # ------------------------------------------------------------------
    # Claiming
    # ------------------------------------------------------------------
    async def _claim(self, job_id: uuid.UUID | None) -> uuid.UUID | None:
        """``QUEUED -> RUNNING`` in one transaction, with its history row."""
        async with self._session_factory() as session:
            jobs = ProvisioningJobRepository(session)
            job = await (jobs.claim(job_id) if job_id else jobs.claim_next())
            if job is None:
                await session.rollback()
                return None
            await AuditLogRepository(session).record(
                action="job.started",
                entity_type=ENTITY,
                entity_id=job.id,
                details={
                    "status": JobStatus.RUNNING.value,
                    "previous_status": JobStatus.QUEUED.value,
                    "operation": job.operation,
                    "server_id": str(job.server_id),
                    "provider_job_id": job.provider_job_id,
                },
            )
            claimed_id = job.id
            await session.commit()
        logger.info("Job %s claimed - status RUNNING", claimed_id)
        return claimed_id

    # ------------------------------------------------------------------
    # Context / provider
    # ------------------------------------------------------------------
    async def _context(self, job_id: uuid.UUID) -> _JobContext | None:
        """Read everything the job needs into a detached snapshot."""
        async with self._session_factory() as session:
            job = await ProvisioningJobRepository(session).get(job_id)
            if job is None:
                return None
            server = await ServerRepository(session).get(job.server_id)
            if server is None:  # pragma: no cover - FKs are RESTRICT
                raise InfrastructureError(f"Server {job.server_id} no longer exists")
            request = None
            spec = None
            if job.request_id is not None:
                request = await InstanceRequestRepository(session).get(job.request_id)
                if request is not None:
                    spec = await InstanceSpecRepository(session).get(request.spec_id)
            snapshot = dict(request.spec_snapshot or {}) if request is not None else {}

            instance_type = str(
                snapshot.get("instance_type")
                or (
                    spec.instance_type
                    if spec is not None
                    else InstanceType.CONTAINER.value
                )
            )
            return _JobContext(
                job_id=job.id,
                operation=job.operation,
                provider_job_id=job.provider_job_id,
                server_id=server.id,
                provider_type=server.provider_type,
                host=server.host,
                port=server.port,
                server_node=getattr(server, "node", None),
                request_id=request.id if request is not None else None,
                request_name=request.name if request is not None else None,
                request_status=request.status if request is not None else None,
                request_user_id=request.user_id if request is not None else None,
                request_spec_id=request.spec_id if request is not None else None,
                instance_type=instance_type,
                cpu_cores=int(
                    snapshot.get("cpu_cores")
                    or (spec.cpu_cores if spec is not None else 1)
                ),
                memory_mb=int(
                    snapshot.get("memory_mb")
                    or (spec.memory_mb if spec is not None else 512)
                ),
                storage_gb=int(
                    snapshot.get("storage_gb")
                    or (spec.storage_gb if spec is not None else 5)
                ),
                spec_snapshot=snapshot,
            )

    def _build_provider(self, ctx: _JobContext) -> ProviderClient:
        # Resolved on every call (not stored) so tests can swap the factory and
        # so a long-lived worker always uses the current infrastructure wiring.
        factory = self._provider_factory or build_provider_client
        try:
            return factory(
                ctx.provider_type, ctx.host, ctx.port, node=ctx.server_node
            )
        except TypeError:
            # Custom factories in tests use the 3-argument form.
            return factory(ctx.provider_type, ctx.host, ctx.port)

    async def _call(self, awaitable: Any, *, what: str) -> Any:
        """Await a provider call with a hard timeout (never blocks forever)."""
        timeout = self._provider_timeout or settings.JOB_PROVIDER_TIMEOUT_SECONDS
        try:
            return await asyncio.wait_for(awaitable, timeout=timeout)
        except (TimeoutError, asyncio.TimeoutError) as exc:
            raise InfrastructureError(
                f"Provider call timed out after {timeout:g}s while trying to {what}"
            ) from exc

    # ------------------------------------------------------------------
    # Dispatch
    # ------------------------------------------------------------------
    async def _execute(self, job_id: uuid.UUID) -> None:
        ctx = await self._context(job_id)
        if ctx is None:  # pragma: no cover - the row was claimed a moment ago
            return
        if ctx.operation == JobOperation.CREATE.value:
            if not await self._open_request(ctx):
                return
            await self._create(ctx)
        elif ctx.operation == JobOperation.DELETE.value:
            await self._delete(ctx)
        else:  # pragma: no cover - the CHECK constraint guards this
            raise InfrastructureError(f"Unsupported job operation {ctx.operation!r}")

    async def _open_request(self, ctx: _JobContext) -> bool:
        """Move the owning request to ``PROVISIONING``; ``False`` = do not work.

        The request row is locked while it is inspected, so a cancellation that
        lands at the same moment is always observed by one side or the other.
        """
        if ctx.request_id is None:
            raise InfrastructureError("A CREATE job must reference an instance request")

        abort_reason: str | None = None
        async with self._session_factory() as session:
            request = await InstanceRequestRepository(session).get_for_update(
                ctx.request_id
            )
            if request is None:
                raise InfrastructureError(
                    f"Instance request {ctx.request_id} no longer exists"
                )
            current = request.status
            if current == RequestStatus.PROVISIONING.value:
                pass  # retry of a failed job - already where we need to be
            elif can_transition(current, RequestStatus.PROVISIONING):
                event = transition(
                    request,
                    RequestStatus.PROVISIONING,
                    comment="Provisioning started by the background worker",
                )
                session.add(event)
                await session.flush()
                logger.info(
                    "Request %s -> PROVISIONING (job %s)", request.id, ctx.job_id
                )
            else:
                abort_reason = f"the request is {current}"
            await session.commit()

        if abort_reason is not None:
            logger.warning(
                "Job %s cancelled before touching the provider: %s",
                ctx.job_id,
                abort_reason,
            )
            await self._cancel(ctx.job_id, reason=abort_reason)
            return False
        return True

    # ------------------------------------------------------------------
    # CREATE
    # ------------------------------------------------------------------
    async def _create(self, ctx: _JobContext) -> None:
        """Create the resource *exactly once*, even across retries.

        Guards, in order:

        0. a ``GET /jobs`` issued while this job was queued may hold the
           validated ``provider_job_id`` (a "written-ahead" idempotency record);
           adopt what it points at instead of creating anything;
        1. an existing ``instances`` row means the work is already done;
        2. a resource left by a previous attempt is adopted;
        3. only then is the provider asked to create.
        """
        validated = await self._write_ahead_provider_id(ctx.job_id)
        if validated is not None:
            ctx.provider_job_id = validated

        existing = await self._instance_for(ctx.request_id)
        if existing is not None:
            # The resource is already recorded: a retry must not create a second
            # container/VM, it only has to finish the bookkeeping.
            logger.info(
                "Job %s: request %s already has instance %s - adopting it",
                ctx.job_id,
                ctx.request_id,
                existing.provider_instance_id,
            )
            await self._finish_create(
                ctx,
                provider_instance_id=existing.provider_instance_id,
                provider_instance=None,
                adopted=True,
            )
            return

        provider = self._build_provider(ctx)
        try:
            adopted = await self._reconcile(ctx, provider)
            if adopted is not None:
                await self._remember_provider_id(
                    ctx.job_id, adopted.provider_instance_id
                )
                await self._finish_create(
                    ctx,
                    provider_instance_id=adopted.provider_instance_id,
                    provider_instance=adopted,
                    adopted=True,
                )
                return

            name = provider_instance_name(
                name=ctx.request_name or "instance",
                request_id=ctx.request_id,  # type: ignore[arg-type]
            )
            created = await self._call(
                provider.create_instance(
                    name=name,
                    image=image_for(ctx.instance_type),
                    cpu_cores=ctx.cpu_cores,
                    memory_mb=ctx.memory_mb,
                    storage_gb=ctx.storage_gb,
                ),
                what="create the instance",
            )
        finally:
            await self._close_provider(provider)

        if created is None:  # pragma: no cover - providers always return a value
            raise InfrastructureError("Provider returned no instance for a CREATE job")
        # Record the provider id before anything else can fail: a later retry
        # can then verify this exact resource instead of creating another one.
        await self._remember_provider_id(ctx.job_id, created.provider_instance_id)
        await self._finish_create(
            ctx,
            provider_instance_id=created.provider_instance_id,
            provider_instance=created,
            adopted=False,
        )

    async def _reconcile(
        self, ctx: _JobContext, provider: ProviderClient
    ) -> ProviderInstance | None:
        """Find a resource created by a *previous* attempt of this job.

        Returns ``None`` when the provider is sure nothing exists yet.
        """
        if ctx.provider_job_id:
            found: ProviderInstance | None = None
            verify_error: Exception | None = None
            try:
                found = await self._call(
                    provider.get_instance(ctx.provider_job_id),
                    what="verify the instance created by a previous attempt",
                )
            except Exception as exc:  # noqa: BLE001 - any provider failure counts
                verify_error = exc
            if verify_error is not None:
                try:
                    found = await self._lookup_by_name(ctx, provider)
                except Exception as name_error:  # noqa: BLE001 - see below
                    if not _is_provider_failure(name_error):
                        raise
                    raise ProviderReconciliationError(
                        "Cannot verify whether a previous attempt already created "
                        f"resource {ctx.provider_job_id!r}: lookup by id failed "
                        f"({verify_error}) and lookup by name failed ({name_error}). "
                        "Refusing to create a possible duplicate - retry once the "
                        "provider is reachable."
                    ) from name_error
                if found is not None:
                    logger.warning(
                        "Job %s: lookup by id failed (%s) but the instance was "
                        "found by name (%s)",
                        ctx.job_id,
                        verify_error,
                        found.provider_instance_id,
                    )
                    return found
                # The provider answered both lookups and neither found a
                # resource: nothing has been created, so "next resource" is
                # unknown rather than checked - creating again could duplicate.
                raise ProviderReconciliationError(
                    "Cannot confirm the outcome of a previous attempt for job "
                    f"{ctx.job_id}: resource {ctx.provider_job_id!r} could not be "
                    "verified by id and no instance with the request's name was "
                    "found. Refusing to create a possible duplicate - inspect the "
                    "provider and retry once it is consistent."
                ) from verify_error
            if found is not None:
                logger.warning(
                    "Job %s: reusing resource %s from a previous attempt",
                    ctx.job_id,
                    found.provider_instance_id,
                )
            return found

        return await self._lookup_by_name(ctx, provider)

    async def _lookup_by_name(
        self, ctx: _JobContext, provider: ProviderClient
    ) -> ProviderInstance | None:
        """Idempotency lookup by the deterministic provider name."""
        name = provider_instance_name(
            name=ctx.request_name or "instance",
            request_id=ctx.request_id,  # type: ignore[arg-type]
        )
        try:
            return await self._call(
                provider.find_instance_by_name(name),
                what="look for an existing instance with the same name",
            )
        except Exception as exc:  # noqa: BLE001 - any provider failure counts
            if not _is_provider_failure(exc):
                raise
            # The provider cannot enumerate its resources (scaffold clients do
            # this).  ``instances.request_id`` UNIQUE still guarantees at most one
            # instance row per request.
            logger.debug(
                "Provider lookup by name unavailable for job %s: %s", ctx.job_id, exc
            )
            return None

    async def _write_ahead_provider_id(self, job_id: uuid.UUID) -> str | None:
        """Provider id already recorded for a job that has not started yet.

        The job history is append-only in normal operation, so this normally
        returns ``None``.  It still reads the *latest* id strictly *before* the
        worker's own ``job.started`` entry, which makes execution safe even if a
        stale ``provider_job_id`` is ever present when the job is queued.
        """
        async with self._session_factory() as session:
            jobs = ProvisioningJobRepository(session)
            job = await jobs.get(job_id)
            if job is None or job.status != JobStatus.QUEUED.value:
                return None
            started = await AuditLogRepository(session).list_for_entity(
                entity_type=ENTITY, entity_id=job_id, limit=1, oldest_first=False
            )
            if not started or started[0].action != "job.started":
                return None
            history = await AuditLogRepository(session).list_for_entity(
                entity_type=ENTITY, entity_id=job_id, limit=200, oldest_first=True
            )
            latest: str | None = None
            for entry in history:
                if entry.action == "job.started":
                    break
                details = entry.details or {}
                if details.get("provider_job_id"):
                    latest = str(details["provider_job_id"])
            if latest is not None:
                logger.warning(
                    "Job %s has a provider id (%s) recorded before it started - "
                    "the worker will adopt that resource instead of creating one",
                    job_id,
                    latest,
                )
            return latest
        return None

    async def _remember_provider_id(
        self, job_id: uuid.UUID, provider_instance_id: str
    ) -> None:
        """Persist ``provider_job_id`` in its own transaction (crash safety)."""
        async with self._session_factory() as session:
            jobs = ProvisioningJobRepository(session)
            job = await jobs.get_for_update(job_id)
            if job is None or job.status != JobStatus.RUNNING.value:
                await session.rollback()
                return
            await jobs.apply_status(
                job,
                JobStatus.RUNNING,
                provider_job_id=provider_instance_id,
            )
            await AuditLogRepository(session).record(
                action="job.provider_recorded",
                entity_type=ENTITY,
                entity_id=job.id,
                details={
                    "status": JobStatus.RUNNING.value,
                    "provider_job_id": provider_instance_id,
                },
            )
            await session.commit()

    # ------------------------------------------------------------------
    # DELETE
    # ------------------------------------------------------------------
    async def _delete(self, ctx: _JobContext) -> None:
        instance = await self._instance_for(ctx.request_id)
        if instance is None:
            # Nothing was ever provisioned (or it is already gone): the desired
            # end state holds, so the job is a success - not an error.
            logger.info(
                "Job %s: request %s has no instance to delete - nothing to do",
                ctx.job_id,
                ctx.request_id,
            )
            await self._mark(
                ctx.job_id,
                JobStatus.SUCCESS,
                action="job.succeeded",
                details={"reason": "no instance to delete"},
            )
            return
        if instance.status == InstanceStatus.DELETED.value:
            await self._mark(
                ctx.job_id,
                JobStatus.SUCCESS,
                action="job.succeeded",
                provider_job_id=instance.provider_instance_id,
                details={"reason": "instance was already deleted"},
            )
            return

        provider = self._build_provider(ctx)
        provider_instance_id = instance.provider_instance_id
        try:
            await self._call(
                provider.delete_instance(provider_instance_id),
                what="delete the instance",
            )
        except InfrastructureError as exc:
            # Deleting twice must not fail: if the resource is gone, we are done.
            gone = False
            try:
                gone = (
                    await self._call(
                        provider.get_instance(provider_instance_id),
                        what="verify the instance is gone",
                    )
                ) is None
            except InfrastructureError:
                gone = False
            if not gone:
                raise
            logger.info(
                "Job %s: provider already removed %s (%s)",
                ctx.job_id,
                provider_instance_id,
                exc,
            )
        finally:
            await self._close_provider(provider)

        await self._finish_delete(ctx, provider_instance_id=provider_instance_id)

    @staticmethod
    async def _close_provider(provider: ProviderClient) -> None:
        """Release provider resources (e.g. the HTTP client's connections)."""
        closer = getattr(provider, "aclose", None)
        if closer is None:
            return
        try:
            await closer()
        except Exception:  # noqa: BLE001 - closing must never fail a job
            logger.debug("Provider client could not be closed", exc_info=True)


    # ------------------------------------------------------------------
    # Finalisation
    # ------------------------------------------------------------------
    async def _finish_create(
        self,
        ctx: _JobContext,
        *,
        provider_instance_id: str,
        provider_instance: ProviderInstance | None,
        adopted: bool,
    ) -> None:
        """Record the instance and close the job as ``SUCCESS`` - atomically."""
        ip_address = (
            provider_instance.ip_address if provider_instance is not None else None
        )
        status = instance_status_for(
            provider_instance.status if provider_instance is not None else None
        )
        try:
            async with self._session_factory() as session:
                jobs = ProvisioningJobRepository(session)
                # Lock order is always request -> job -> instance (the cancellation
                # path does the same), which keeps concurrent transactions
                # deadlock-free.
                instances = InstanceRepository(session)
                if ctx.request_id is not None:
                    request = await InstanceRequestRepository(session).get_for_update(
                        ctx.request_id
                    )
                else:  # pragma: no cover - CREATE jobs always have a request
                    request = None
                job = await jobs.get_for_update(ctx.job_id)
                if job is None or job.status != JobStatus.RUNNING.value:
                    await session.rollback()
                    logger.warning(
                        "Job %s is no longer RUNNING - not recording its instance",
                        ctx.job_id,
                    )
                    return

                instance = await instances.get_by_request_locked(
                    ctx.request_id, parent=request
                )
                if instance is None:
                    instance = Instance(
                        request_id=ctx.request_id,
                        user_id=ctx.request_user_id,
                        server_id=ctx.server_id,
                        spec_id=ctx.request_spec_id,
                        name=(ctx.request_name or "instance")[:100],
                        instance_type=ctx.instance_type,
                        provider_instance_id=provider_instance_id,
                        ip_address=ip_address,
                        status=status,
                    )
                    session.add(instance)
                    await session.flush()
                else:  # pragma: no cover - guarded by the UNIQUE constraint
                    provider_instance_id = instance.provider_instance_id

                await jobs.apply_status(
                    job, JobStatus.SUCCESS, provider_job_id=provider_instance_id
                )
                await AuditLogRepository(session).record(
                    action="job.succeeded",
                    entity_type=ENTITY,
                    entity_id=job.id,
                    details={
                        "status": JobStatus.SUCCESS.value,
                        "previous_status": JobStatus.RUNNING.value,
                        "provider_job_id": provider_instance_id,
                        "instance_id": str(instance.id),
                        "adopted_existing_resource": adopted,
                    },
                )
                await self._complete_request(
                    session,
                    request_id=ctx.request_id,
                    provider_instance_id=provider_instance_id,
                )
                await session.commit()
        except IntegrityError:
            # Someone else wrote the instance row first - the unique
            # ``instances.request_id`` caught it.  Finish idempotently.
            logger.warning(
                "Instance for request %s already exists - reconciling job %s",
                ctx.request_id,
                ctx.job_id,
            )
            existing = await self._instance_for(ctx.request_id)
            await self._mark(
                ctx.job_id,
                JobStatus.SUCCESS,
                action="job.succeeded",
                provider_job_id=(
                    existing.provider_instance_id if existing is not None else None
                ),
                details={"reconciled": True, "adopted_existing_resource": True},
                request_id=ctx.request_id,
                complete_request=True,
            )
            return

        logger.info(
            "Job %s SUCCESS - instance %s recorded for request %s",
            ctx.job_id,
            provider_instance_id,
            ctx.request_id,
        )

    async def _finish_delete(
        self, ctx: _JobContext, *, provider_instance_id: str
    ) -> None:
        """Soft-delete the instance and close the job as ``SUCCESS``."""
        async with self._session_factory() as session:
            jobs = ProvisioningJobRepository(session)
            instances = InstanceRepository(session)
            # Same lock order as ``_finish_create``: request -> job -> instance.
            request = (
                await InstanceRequestRepository(session).get_for_update(
                    ctx.request_id
                )
                if ctx.request_id is not None
                else None
            )
            job = await jobs.get_for_update(ctx.job_id)
            if job is None or job.status != JobStatus.RUNNING.value:
                await session.rollback()
                return
            instance = await instances.get_by_request_locked(
                ctx.request_id, parent=request
            )
            if instance is not None and instance.status != InstanceStatus.DELETED.value:
                await instances.mark_deleted(instance, deleted_at=utcnow())
            await jobs.apply_status(
                job, JobStatus.SUCCESS, provider_job_id=provider_instance_id
            )
            await AuditLogRepository(session).record(
                action="job.succeeded",
                entity_type=ENTITY,
                entity_id=job.id,
                details={
                    "status": JobStatus.SUCCESS.value,
                    "previous_status": JobStatus.RUNNING.value,
                    "provider_job_id": provider_instance_id,
                    "deleted": instance is not None,
                },
            )
            await session.commit()
        logger.info(
            "Job %s SUCCESS - instance %s torn down", ctx.job_id, provider_instance_id
        )

    async def _complete_request(
        self,
        session: AsyncSession,
        *,
        request_id: uuid.UUID | None,
        provider_instance_id: str,
    ) -> None:
        """``PROVISIONING -> COMPLETED`` plus its ``request_events`` row."""
        if request_id is None:
            return
        request = await InstanceRequestRepository(session).get_for_update(request_id)
        if request is None:  # pragma: no cover - FKs are RESTRICT
            return
        if can_transition(request.status, RequestStatus.COMPLETED):
            event = transition(
                request,
                RequestStatus.COMPLETED,
                comment=f"Provisioning finished (provider id {provider_instance_id})",
            )
            session.add(event)
            await session.flush()
        elif request.status != RequestStatus.COMPLETED.value:
            # The student withdrew the request while the provider was working.
            # The resource exists, so the job is a success - but the request
            # keeps its own (terminal) status and is logged as an orphan.
            logger.warning(
                "Request %s is %s - instance %s is not linked to a completed request",
                request.id,
                request.status,
                provider_instance_id,
            )


    # ------------------------------------------------------------------
    # Status helpers
    # ------------------------------------------------------------------
    async def _mark(
        self,
        job_id: uuid.UUID,
        status: JobStatus,
        *,
        action: str,
        provider_job_id: str | None = None,
        error_message: str | None = None,
        details: dict[str, Any] | None = None,
        request_id: uuid.UUID | None = None,
        complete_request: bool = False,
    ) -> None:
        """Close a RUNNING job with ``status`` and append its history entry."""
        async with self._session_factory() as session:
            jobs = ProvisioningJobRepository(session)
            job = await jobs.get_for_update(job_id)
            if job is None or job.status != JobStatus.RUNNING.value:
                await session.rollback()
                return
            await jobs.apply_status(
                job,
                status,
                provider_job_id=provider_job_id,
                error_message=error_message,
            )
            await AuditLogRepository(session).record(
                action=action,
                entity_type=ENTITY,
                entity_id=job.id,
                details={
                    "status": status.value,
                    "previous_status": JobStatus.RUNNING.value,
                    "provider_job_id": job.provider_job_id,
                    "error_message": job.error_message,
                    **(details or {}),
                },
            )
            if complete_request and status is JobStatus.SUCCESS:
                await self._complete_request(
                    session,
                    request_id=request_id,
                    provider_instance_id=job.provider_job_id or "",
                )
            await session.commit()

    async def _cancel(self, job_id: uuid.UUID, *, reason: str) -> None:
        """Cancel a job that must not run (the request is already terminal)."""
        await self._mark(
            job_id,
            JobStatus.CANCELLED,
            action="job.cancelled",
            details={"reason": reason},
        )

    async def _fail(self, job_id: uuid.UUID, exc: BaseException) -> None:
        """Record a failure on the job (and on the request, when appropriate)."""
        message = self._error_message(exc)
        async with self._session_factory() as session:
            jobs = ProvisioningJobRepository(session)
            job = await jobs.get(job_id)
            if job is None:
                await session.rollback()
                return
            # Lock order is always request -> job (see ``_finish_create``).
            request = None
            if job.request_id is not None:
                request = await InstanceRequestRepository(session).get_for_update(
                    job.request_id
                )
            job = await jobs.get_for_update(job_id)
            if job.status != JobStatus.RUNNING.value:
                await session.rollback()
                return
            await jobs.apply_status(job, JobStatus.FAILED, error_message=message)
            await AuditLogRepository(session).record(
                action="job.failed",
                entity_type=ENTITY,
                entity_id=job.id,
                details={
                    "status": JobStatus.FAILED.value,
                    "previous_status": JobStatus.RUNNING.value,
                    "provider_job_id": job.provider_job_id,
                    "error_message": message,
                },
            )
            if request is not None and can_transition(
                request.status, RequestStatus.FAILED
            ):
                event = transition(request, RequestStatus.FAILED, comment=message)
                session.add(event)
                await session.flush()
            await session.commit()
        logger.warning("Job %s FAILED: %s", job_id, message)

    async def _release(self, job_id: uuid.UUID) -> None:
        """Put an interrupted job back into ``QUEUED`` (graceful shutdown)."""
        async with self._session_factory() as session:
            jobs = ProvisioningJobRepository(session)
            job = await jobs.get_for_update(job_id)
            if job is None or job.status != JobStatus.RUNNING.value:
                await session.rollback()
                return
            await jobs.apply_status(job, JobStatus.QUEUED)
            await AuditLogRepository(session).record(
                action="job.requeued",
                entity_type=ENTITY,
                entity_id=job.id,
                details={
                    "status": JobStatus.QUEUED.value,
                    "previous_status": JobStatus.RUNNING.value,
                    "error_message": "Worker shut down while the job was running",
                },
            )
            await session.commit()

    async def _instance_for(
        self, request_id: uuid.UUID | None
    ) -> _InstanceView | None:
        """Detached snapshot of the instance belonging to ``request_id``."""
        if request_id is None:
            return None
        async with self._session_factory() as session:
            instance = await InstanceRepository(session).get_by_request(request_id)
            if instance is None:
                return None
            return _InstanceView(
                id=instance.id,
                provider_instance_id=instance.provider_instance_id,
                status=instance.status,
                ip_address=instance.ip_address,
            )

    @staticmethod
    def _error_message(exc: BaseException) -> str:
        """A short, log/DB friendly rendering of a failure."""
        text = str(exc).strip()
        if isinstance(exc, InfrastructureError) and text:
            message = text
        elif text:
            message = f"{type(exc).__name__}: {text}"
        else:  # pragma: no cover - exotic exceptions without a message
            message = type(exc).__name__
        return message[:MAX_ERROR_LENGTH]


__all__ = [
    "JobRunner",
    "ProviderReconciliationError",
    "image_for",
    "instance_status_for",
    "provider_instance_name",
    "utcnow",
]


