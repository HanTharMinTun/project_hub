"""ORM models mapping the pre-existing ``project_hub`` schema.

Importing this package registers every model on ``Base.metadata`` which is
required for Alembic autogenerate and relationship resolution.
"""

from app.db.base import Base
from app.models.audit_log import AuditLog
from app.models.enums import (
    InstanceStatus,
    InstanceType,
    JobOperation,
    JobStatus,
    ProviderType,
    RequestStatus,
    ServerStatus,
    UserRole,
)
from app.models.instance import Instance
from app.models.instance_spec import InstanceSpec
from app.models.provisioning_job import ProvisioningJob
from app.models.refresh_token import RefreshToken
from app.models.request import InstanceRequest
from app.models.request_event import RequestEvent
from app.models.server import Server
from app.models.user import User

__all__ = [
    "Base",
    "User",
    "Server",
    "InstanceSpec",
    "InstanceRequest",
    "RequestEvent",
    "ProvisioningJob",
    "Instance",
    "AuditLog",
    "RefreshToken",
    "UserRole",
    "ProviderType",
    "ServerStatus",
    "InstanceType",
    "RequestStatus",
    "JobOperation",
    "JobStatus",
    "InstanceStatus",
]
