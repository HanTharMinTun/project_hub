"""``provisioning_jobs`` table - Docker/Proxmox async operations."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, CreatedAtMixin, check_in, uuid_pk
from app.models.enums import (
    JOB_OPERATION_VALUES,
    JOB_STATUS_VALUES,
    JobOperation,
    JobStatus,
)

if TYPE_CHECKING:  # pragma: no cover
    from app.models.request import InstanceRequest
    from app.models.server import Server


class ProvisioningJob(CreatedAtMixin, Base):
    __tablename__ = "provisioning_jobs"
    __table_args__ = (
        # NOTE: the live database names this constraint ``provisioning_jobs_check``
        # (PostgreSQL's default name for the first unnamed CHECK on the table).
        CheckConstraint(
            "completed_at IS NULL OR started_at IS NULL OR completed_at >= started_at",
            name="provisioning_jobs_check",
        ),
        CheckConstraint(
            check_in("operation", JOB_OPERATION_VALUES),
            name="provisioning_jobs_operation_check",
        ),
        CheckConstraint(
            check_in("status", JOB_STATUS_VALUES),
            name="provisioning_jobs_status_check",
        ),
        Index("idx_jobs_status", "status"),
        Index("idx_jobs_request", "request_id"),
        Index("idx_jobs_server", "server_id"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()

    # ``request_id`` is nullable; ``server_id`` is required (both RESTRICT).
    request_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("instance_requests.id", ondelete="RESTRICT"),
        nullable=True,
    )
    server_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("servers.id", ondelete="RESTRICT"),
        nullable=False,
    )

    operation: Mapped[str] = mapped_column(
        String(30), nullable=False, default=JobOperation.CREATE.value
    )
    status: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default=JobStatus.QUEUED.value,
        server_default=text("'QUEUED'::character varying"),
    )
    provider_job_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)

    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    request: Mapped["InstanceRequest | None"] = relationship(
        back_populates="provisioning_jobs", foreign_keys=[request_id]
    )
    server: Mapped["Server"] = relationship(foreign_keys=[server_id])

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"<ProvisioningJob id={self.id} op={self.operation} status={self.status}>"
        )
