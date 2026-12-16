"""Request status machine - the single source of truth for allowed transitions.

The seven statuses live in ``instance_requests.status`` (see
:class:`app.models.enums.RequestStatus`).  Every write that changes a status -
approval, rejection, cancellation and the provisioning callbacks of a later
stage - must go through :func:`transition`, so an invalid transition can never
reach the database and every change is recorded exactly once in
``request_events``.

    PENDING ──approve──▶ APPROVED ──▶ PROVISIONING ──▶ COMPLETED
       │                    │              └─────────▶ FAILED
       ├──reject──▶ REJECTED│
       └──cancel──▶ CANCELLED ◀──cancel────┘

Terminal states (``COMPLETED``, ``REJECTED``, ``CANCELLED``) accept no further
transitions.  ``FAILED`` is terminal for every caller **except** the job worker:
retrying a failed provisioning job reopens the request as ``PROVISIONING`` so
the retried attempt can complete it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.core.exceptions import AppError
from app.models.enums import RequestStatus
from app.models.request_event import RequestEvent

if TYPE_CHECKING:  # pragma: no cover
    from app.models.request import InstanceRequest
    from app.models.user import User

#: ``current status -> statuses it may move to``.
ALLOWED_TRANSITIONS: dict[RequestStatus, frozenset[RequestStatus]] = {
    RequestStatus.PENDING: frozenset(
        {RequestStatus.APPROVED, RequestStatus.REJECTED, RequestStatus.CANCELLED}
    ),
    # A student may still withdraw an approved request before work starts.
    RequestStatus.APPROVED: frozenset(
        {RequestStatus.PROVISIONING, RequestStatus.CANCELLED}
    ),
    RequestStatus.PROVISIONING: frozenset(
        {RequestStatus.COMPLETED, RequestStatus.FAILED}
    ),
    # A failed request may be reopened by retrying its provisioning job - the
    # worker moves it back to PROVISIONING when the retried attempt starts.
    # Nothing else may leave FAILED (it stays terminal for every other caller).
    RequestStatus.FAILED: frozenset({RequestStatus.PROVISIONING}),
    # Remaining terminal states.
    RequestStatus.COMPLETED: frozenset(),
    RequestStatus.REJECTED: frozenset(),
    RequestStatus.CANCELLED: frozenset(),
}

#: Statuses in which a student may still withdraw the request.
CANCELLABLE_STATUSES: frozenset[RequestStatus] = frozenset(
    status
    for status, targets in ALLOWED_TRANSITIONS.items()
    if RequestStatus.CANCELLED in targets
)

#: Statuses that occupy a "slot" for the per-student name uniqueness rule.
ACTIVE_STATUSES: frozenset[RequestStatus] = frozenset(
    {
        RequestStatus.PENDING,
        RequestStatus.APPROVED,
        RequestStatus.PROVISIONING,
        RequestStatus.COMPLETED,
    }
)

#: Statuses a reviewer still has to act on.
REVIEWABLE_STATUSES: frozenset[RequestStatus] = frozenset({RequestStatus.PENDING})

# ----------------------------------------------------------------------
# Errors
# ----------------------------------------------------------------------
class RequestNotFoundError(AppError):
    """The request does not exist - or is not visible to the caller.

    Students only ever see their own requests, so another student's request is
    reported as ``404`` (not ``403``) to avoid disclosing its existence.
    """

    status_code = 404
    code = "request_not_found"

    def __init__(self, identifier: object = "") -> None:
        suffix = f": {identifier}" if identifier else ""
        super().__init__(f"Instance request not found{suffix}")


class InvalidStatusTransitionError(AppError):
    """The requested transition is not allowed from the current status.

    ``409`` (not ``422``) because the body is valid but the resource is in a
    conflicting state.
    """

    status_code = 409
    code = "invalid_status_transition"

    def __init__(
        self,
        current: str,
        target: str,
        *,
        allowed: frozenset[RequestStatus] | None = None,
    ) -> None:
        allowed_targets = sorted(s.value for s in (allowed or frozenset()))
        message = f"Cannot move request from {current} to {target}"
        if allowed_targets:
            message += f" (allowed: {', '.join(allowed_targets)})"
        else:
            message += " - the request is in a terminal state"
        super().__init__(message)
        self.details = {
            "current_status": current,
            "target_status": target,
            "allowed_transitions": allowed_targets,
        }


class DuplicateApprovalError(AppError):
    """The request was already approved / processed - not repeatable."""

    status_code = 409
    code = "duplicate_approval"

    def __init__(self, current: str) -> None:
        super().__init__(f"Request has already been processed (status: {current})")
        self.details = {"current_status": current}


class InactiveSpecError(AppError):
    """Students may only request **active** specifications."""

    status_code = 409
    code = "spec_inactive"

    def __init__(self, spec_id: object = "") -> None:
        suffix = f": {spec_id}" if spec_id else ""
        super().__init__(
            f"Instance specification is not available for requests{suffix}"
        )


class DuplicateActiveRequestError(AppError):
    """The student already has an active request with this name."""

    status_code = 409
    code = "duplicate_active_request"

    def __init__(self, name: str) -> None:
        super().__init__(
            f"An active request named {name!r} already exists - "
            "cancel it or choose another name"
        )
        self.details = {"field": "name", "name": name}


class ProvisioningJobError(AppError):
    """No usable server was found to run the provisioning job."""

    status_code = 409
    code = "provisioning_unavailable"

    def __init__(self, message: str, *, details: dict | None = None) -> None:
        super().__init__(message, details=details)


# ----------------------------------------------------------------------
# Transition helpers
# ----------------------------------------------------------------------
def coerce_status(value: str | RequestStatus) -> RequestStatus:
    """Return the :class:`RequestStatus` for ``value``."""
    return value if isinstance(value, RequestStatus) else RequestStatus(value)


def allowed_targets(status: str | RequestStatus) -> frozenset[RequestStatus]:
    """Statuses reachable from ``status``."""
    return ALLOWED_TRANSITIONS.get(coerce_status(status), frozenset())


def can_transition(current: str | RequestStatus, target: str | RequestStatus) -> bool:
    """Whether ``current -> target`` is a legal transition."""
    return coerce_status(target) in allowed_targets(current)


def is_cancellable(status: str | RequestStatus) -> bool:
    """Whether a student may still withdraw a request in ``status``."""
    return coerce_status(status) in CANCELLABLE_STATUSES


def ensure_transition(current: str | RequestStatus, target: str | RequestStatus) -> None:
    """Raise :class:`InvalidStatusTransitionError` unless the move is legal."""
    if not can_transition(current, target):
        raise InvalidStatusTransitionError(
            str(current), str(target), allowed=allowed_targets(current)
        )


def transition(
    request: "InstanceRequest",
    target: str | RequestStatus,
    *,
    actor: "User | None" = None,
    comment: str | None = None,
) -> RequestEvent:
    """Move ``request`` to ``target`` and build the matching history row.

    The caller owns the transaction: the status mutation and the
    ``request_events`` INSERT are flushed together, so a failure anywhere in the
    surrounding operation rolls back both (business rules 5 and 7).
    """
    new_status = coerce_status(target)
    old_status = request.status
    ensure_transition(old_status, new_status)

    request.status = new_status.value
    return RequestEvent(
        request_id=request.id,
        actor_id=actor.id if actor is not None else None,
        old_status=old_status,
        new_status=new_status.value,
        comment=comment,
    )


__all__ = [
    "ACTIVE_STATUSES",
    "ALLOWED_TRANSITIONS",
    "CANCELLABLE_STATUSES",
    "DuplicateActiveRequestError",
    "DuplicateApprovalError",
    "InactiveSpecError",
    "InvalidStatusTransitionError",
    "ProvisioningJobError",
    "REVIEWABLE_STATUSES",
    "RequestNotFoundError",
    "allowed_targets",
    "can_transition",
    "coerce_status",
    "ensure_transition",
    "is_cancellable",
    "transition",
]
