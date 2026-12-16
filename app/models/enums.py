"""Enum-like constants mirroring the database CHECK constraints.

Stored as plain ``VARCHAR`` in PostgreSQL (the schema uses ``CHECK (... IN ...)``
lists rather than native enum types).  The ``StrEnum`` classes provide type
safety in Python, while the ``*_VALUES`` tuples drive the matching CHECK
constraints declared on each model.
"""

from __future__ import annotations

from enum import StrEnum


class UserRole(StrEnum):
    ADMIN = "ADMIN"
    STUDENT = "STUDENT"


class ProviderType(StrEnum):
    DOCKER = "DOCKER"
    PROXMOX = "PROXMOX"


class ServerStatus(StrEnum):
    ONLINE = "ONLINE"
    OFFLINE = "OFFLINE"
    MAINTENANCE = "MAINTENANCE"


class InstanceType(StrEnum):
    CONTAINER = "CONTAINER"
    VM = "VM"


class RequestStatus(StrEnum):
    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    PROVISIONING = "PROVISIONING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class JobOperation(StrEnum):
    CREATE = "CREATE"
    DELETE = "DELETE"


class JobStatus(StrEnum):
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class InstanceStatus(StrEnum):
    CREATING = "CREATING"
    RUNNING = "RUNNING"
    STOPPED = "STOPPED"
    ERROR = "ERROR"
    DELETING = "DELETING"
    DELETED = "DELETED"


# Ordered value tuples used to build CHECK constraints on the models.
USER_ROLE_VALUES: tuple[str, ...] = tuple(r.value for r in UserRole)
PROVIDER_TYPE_VALUES: tuple[str, ...] = tuple(p.value for p in ProviderType)
SERVER_STATUS_VALUES: tuple[str, ...] = tuple(s.value for s in ServerStatus)
INSTANCE_TYPE_VALUES: tuple[str, ...] = tuple(t.value for t in InstanceType)
REQUEST_STATUS_VALUES: tuple[str, ...] = tuple(s.value for s in RequestStatus)
JOB_OPERATION_VALUES: tuple[str, ...] = tuple(o.value for o in JobOperation)
JOB_STATUS_VALUES: tuple[str, ...] = tuple(s.value for s in JobStatus)
INSTANCE_STATUS_VALUES: tuple[str, ...] = tuple(s.value for s in InstanceStatus)
