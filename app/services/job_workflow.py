"""Provisioning job status machine - the single source of truth for job states.

The five statuses live in ``provisioning_jobs.status`` (see
:class:`app.models.enums.JobStatus`).  Every write that changes a job status -
the approval enqueue, the worker claiming the row, the success/failure callbacks
and the admin retry - goes through the helpers in this module, so an illegal
move can never reach the database.

    QUEUED ──claim──▶ RUNNING ──▶ SUCCESS
       │                 └─────▶ FAILED ──retry──▶ QUEUED
       └──cancel──▶ CANCELLED

``SUCCESS`` and ``CANCELLED`` are terminal.  ``FAILED`` is *not* a dead end: a
retry puts the very same row (and therefore the same provider reconciliation
data) back into ``QUEUED`` - that is what makes retrying idempotent instead of
spawning a second container/VM.
"""

from __future__ import annotations

from app.core.exceptions import AppError
from app.models.enums import JobStatus

#: ``current status -> statuses it may move to``.
ALLOWED_JOB_TRANSITIONS: dict[JobStatus, frozenset[JobStatus]] = {
    JobStatus.QUEUED: frozenset({JobStatus.RUNNING, JobStatus.CANCELLED}),
    JobStatus.RUNNING: frozenset(
        {JobStatus.SUCCESS, JobStatus.FAILED, JobStatus.CANCELLED}
    ),
    # A failed job may be re-queued (retry) - everything else is terminal.
    JobStatus.FAILED: frozenset({JobStatus.QUEUED}),
    JobStatus.SUCCESS: frozenset(),
    JobStatus.CANCELLED: frozenset(),
}

#: Statuses a job may be retried from.
RETRYABLE_STATUSES: frozenset[JobStatus] = frozenset({JobStatus.FAILED})

#: Statuses that occupy the "one active job per request" slot.
ACTIVE_STATUSES: frozenset[JobStatus] = frozenset(
    {JobStatus.QUEUED, JobStatus.RUNNING}
)

#: Statuses no worker will ever pick up again.
TERMINAL_STATUSES: frozenset[JobStatus] = frozenset(
    {JobStatus.SUCCESS, JobStatus.FAILED, JobStatus.CANCELLED}
)


# ----------------------------------------------------------------------
# Errors
# ----------------------------------------------------------------------
class JobNotFoundError(AppError):
    """The provisioning job does not exist."""

    status_code = 404
    code = "job_not_found"

    def __init__(self, identifier: object = "") -> None:
        suffix = f": {identifier}" if identifier else ""
        super().__init__(f"Provisioning job not found{suffix}")


class JobNotRetryableError(AppError):
    """Only ``FAILED`` jobs can be retried, and never for a dead request.

    ``409`` (not ``422``): the request is well-formed but the job is in a
    conflicting state (queued, running or already finished).
    """

    status_code = 409
    code = "job_not_retryable"

    def __init__(
        self,
        current: str,
        *,
        reason: str | None = None,
        allowed: frozenset[JobStatus] | None = None,
    ) -> None:
        allowed_values = sorted(s.value for s in (allowed or RETRYABLE_STATUSES))
        message = f"Cannot retry a job in status {current}"
        if reason:
            message += f" - {reason}"
        else:
            message += f" (only {', '.join(allowed_values)} jobs can be retried)"
        super().__init__(message)
        self.details = {
            "current_status": current,
            "retryable_statuses": allowed_values,
        }


class DuplicateActiveJobError(AppError):
    """Another job of the same request is still queued or running.

    Retrying now would race the worker that is already working on the request,
    which is exactly how duplicate containers are created - so it is refused.
    """

    status_code = 409
    code = "duplicate_active_job"

    def __init__(self, request_id: object = "") -> None:
        suffix = f": {request_id}" if request_id else ""
        super().__init__(
            "Another provisioning job for this request is still active "
            f"(QUEUED/RUNNING){suffix} - wait for it to finish first"
        )
        self.details = {"request_id": str(request_id) if request_id else None}




# ----------------------------------------------------------------------
# Transition helpers
# ----------------------------------------------------------------------
def coerce_status(value: str | JobStatus) -> JobStatus:
    """Return the :class:`JobStatus` for ``value``."""
    return value if isinstance(value, JobStatus) else JobStatus(value)


def allowed_targets(status: str | JobStatus) -> frozenset[JobStatus]:
    """Statuses reachable from ``status``."""
    return ALLOWED_JOB_TRANSITIONS.get(coerce_status(status), frozenset())


def can_transition(current: str | JobStatus, target: str | JobStatus) -> bool:
    """Whether ``current -> target`` is a legal job transition."""
    return coerce_status(target) in allowed_targets(current)


def is_retryable(status: str | JobStatus) -> bool:
    """Whether a job in ``status`` may be retried."""
    return coerce_status(status) in RETRYABLE_STATUSES


def is_active(status: str | JobStatus) -> bool:
    """Whether a job in ``status`` is still waiting for / being worked on."""
    return coerce_status(status) in ACTIVE_STATUSES


def is_terminal(status: str | JobStatus) -> bool:
    """Whether a job in ``status`` has finished for good."""
    return coerce_status(status) in TERMINAL_STATUSES


def ensure_transition(current: str | JobStatus, target: str | JobStatus) -> None:
    """Raise :class:`JobNotRetryableError` unless ``current -> target`` is legal.

    Retries are the only externally triggered transition, so the error body is
    phrased in retry terms; workers use :func:`can_transition` instead because
    an illegal move there is a no-op, not a client error.
    """
    if not can_transition(current, target):
        raise JobNotRetryableError(
            str(current),
            reason=f"cannot move to {coerce_status(target).value}",
            allowed=RETRYABLE_STATUSES,
        )


__all__ = [
    "ACTIVE_STATUSES",
    "ALLOWED_JOB_TRANSITIONS",
    "DuplicateActiveJobError",
    "JobNotFoundError",
    "JobNotRetryableError",
    "RETRYABLE_STATUSES",
    "TERMINAL_STATUSES",
    "allowed_targets",
    "can_transition",
    "coerce_status",
    "ensure_transition",
    "is_active",
    "is_retryable",
    "is_terminal",
]
