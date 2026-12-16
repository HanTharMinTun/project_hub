"""Durable, in-process background queue for provisioning jobs.

Why not Celery/RQ?  Those need an extra broker (Redis/RabbitMQ) - infrastructure
this project deliberately does not have.  The ``provisioning_jobs`` table already
*is* a work queue, so the reliable approach here is a small worker pool that

1. keeps an in-process ``asyncio.Queue`` for instant dispatch (a retry enqueues
   the job id and a worker starts on it immediately), **and**
2. falls back to polling the table (``SELECT ... FOR UPDATE SKIP LOCKED``), which
   makes the queue durable across restarts and safe with several processes:
   a job enqueued by another worker/process is picked up within
   ``JOB_POLL_INTERVAL_SECONDS``.

On startup every job left ``RUNNING`` by a crashed worker is re-queued
(``job_runner.JobRunner.requeue_stale_jobs``), and on shutdown the worker tasks
are cancelled, which returns an in-flight job to ``QUEUED`` instead of leaving it
stuck.

Nothing here blocks a request handler: the workers are plain ``asyncio`` tasks
owned by the application lifespan, so the API keeps answering while the
Docker/Proxmox work happens in the background.
"""

from __future__ import annotations

import asyncio
import uuid

from app.core.config import settings
from app.core.logging import get_logger
from app.services.job_runner import JobRunner

logger = get_logger(__name__)


class BackgroundJobQueue:
    """A small pool of ``asyncio`` workers executing provisioning jobs."""

    def __init__(self, *, runner: JobRunner | None = None) -> None:
        self._runner = runner
        self._inbox: asyncio.Queue[uuid.UUID] | None = None
        self._workers: list[asyncio.Task[None]] = []

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    @property
    def running(self) -> bool:
        """Whether the worker pool is up."""
        return bool(self._workers)

    async def start(self) -> None:
        """Start the worker pool (idempotent) and recover interrupted jobs."""
        if self._workers:
            # Workers left over from a previous app instance in this process
            # (their loop is gone in tests, or they still serve the current
            # loop): reuse them instead of double-dispatching every job.
            logger.warning(
                "Provisioning job workers already running - not starting duplicates"
            )
            return
        if not settings.JOB_WORKERS_ENABLED:
            logger.info("Provisioning job workers disabled (JOB_WORKERS_ENABLED=false)")
            return

        self._runner = self._runner or JobRunner()
        self._inbox = asyncio.Queue()

        try:
            await self._runner.requeue_stale_jobs()
        except Exception:  # noqa: BLE001 - startup must not fail hard
            logger.exception("Could not re-queue stale provisioning jobs")

        for index in range(settings.JOB_WORKER_COUNT):
            self._workers.append(
                asyncio.create_task(
                    self._worker(index), name=f"provisioning-job-worker-{index}"
                )
            )
        logger.info(
            "Started %s provisioning job worker(s), poll interval %ss",
            len(self._workers),
            settings.JOB_POLL_INTERVAL_SECONDS,
        )

    async def stop(self) -> None:
        """Cancel the workers (an in-flight job goes back to ``QUEUED``)."""
        workers, self._workers = self._workers, []
        self._inbox = None
        if not workers:
            return
        if any(task.get_loop() is not asyncio.get_running_loop() for task in workers):
            # Started by another loop (e.g. a previous app instance in tests /
            # an embedded ASGI app): cancelling from here is impossible.  The
            # jobs are already durable in the table, so the next start recovers
            # them (``requeue_stale_jobs``).
            logger.warning(
                "Provisioning job workers belong to another event loop - "
                "leaving them to the owning loop"
            )
            return
        for task in workers:
            task.cancel()
        results = await asyncio.gather(*workers, return_exceptions=True)
        for result in results:
            if isinstance(result, Exception) and not isinstance(
                result, asyncio.CancelledError
            ):  # pragma: no cover - defensive
                logger.error(
                    "Provisioning job worker stopped with an error: %r", result
                )
        logger.info("Stopped %s provisioning job worker(s)", len(workers))

    # ------------------------------------------------------------------
    # Dispatch
    # ------------------------------------------------------------------
    def enqueue(self, job_id: uuid.UUID) -> bool:
        """Ask a worker to run ``job_id`` right away.

        Returns ``False`` when the pool is not running: the job stays ``QUEUED``
        and is picked up by the table poll as soon as a worker exists.
        """
        if self._inbox is None:
            logger.debug(
                "Job %s enqueued while no worker is running - left QUEUED", job_id
            )
            return False
        self._inbox.put_nowait(job_id)
        return True

    # ------------------------------------------------------------------
    # Worker internals
    # ------------------------------------------------------------------
    async def _worker(self, index: int) -> None:
        logger.debug("Provisioning job worker %s started", index)
        while True:
            job_id = await self._next_job_id()
            try:
                await self._runner.run(job_id)  # type: ignore[union-attr]
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - one bad job must not kill the pool
                logger.exception(
                    "Worker %s failed while executing job %s", index, job_id
                )

    async def _next_job_id(self) -> uuid.UUID | None:
        """Next job id from the inbox, or ``None`` to claim from the table."""
        assert self._inbox is not None  # noqa: S101 - invariant while running
        try:
            return await asyncio.wait_for(
                self._inbox.get(), timeout=settings.JOB_POLL_INTERVAL_SECONDS
            )
        except (TimeoutError, asyncio.TimeoutError):
            # Nothing was enqueued in-process: poll the table instead, which is
            # what makes the queue durable across restarts and processes.
            return None


#: Application-wide queue, started and stopped by the FastAPI lifespan.
job_queue = BackgroundJobQueue()


def get_job_queue() -> BackgroundJobQueue:
    """FastAPI-friendly accessor for the application-wide queue."""
    return job_queue


__all__ = ["BackgroundJobQueue", "get_job_queue", "job_queue"]

