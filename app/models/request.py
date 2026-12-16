"""``instance_requests`` table - student requests and admin approvals."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin, check_in, uuid_pk
from app.models.enums import REQUEST_STATUS_VALUES, RequestStatus

if TYPE_CHECKING:  # pragma: no cover
    from app.models.instance import Instance
    from app.models.instance_spec import InstanceSpec
    from app.models.provisioning_job import ProvisioningJob
    from app.models.request_event import RequestEvent
    from app.models.user import User


class InstanceRequest(TimestampMixin, Base):
    __tablename__ = "instance_requests"
    __table_args__ = (
        CheckConstraint(
            check_in("status", REQUEST_STATUS_VALUES),
            name="instance_requests_status_check",
        ),
        Index("idx_requests_user", "user_id"),
        Index("idx_requests_status", "status"),
        Index("idx_requests_created", text("created_at DESC")),
        Index("idx_requests_reviewer", "reviewed_by"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()

    # --- Foreign keys (all ON DELETE RESTRICT in the live schema) ---------
    user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    spec_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("instance_specs.id", ondelete="RESTRICT"),
        nullable=False,
    )
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=True,
    )

    # --- Attributes -------------------------------------------------------
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    purpose: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default=RequestStatus.PENDING.value,
        server_default=text("'PENDING'::character varying"),
    )
    reviewed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    rejection_reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Immutable snapshot of the spec at submission time
    spec_snapshot: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )

    # --- Relationships ----------------------------------------------------
    user: Mapped["User"] = relationship(
        back_populates="requests", foreign_keys=[user_id]
    )
    reviewer: Mapped["User | None"] = relationship(
        back_populates="reviewed_requests", foreign_keys=[reviewed_by]
    )
    spec: Mapped["InstanceSpec"] = relationship(
        back_populates="requests", foreign_keys=[spec_id]
    )
    events: Mapped[list["RequestEvent"]] = relationship(
        back_populates="request",
        foreign_keys="RequestEvent.request_id",
        passive_deletes=True,
    )
    provisioning_jobs: Mapped[list["ProvisioningJob"]] = relationship(
        back_populates="request",
        foreign_keys="ProvisioningJob.request_id",
        passive_deletes=True,
    )
    # ``request_id`` is UNIQUE in ``instances`` -> one-to-one.
    instance: Mapped["Instance | None"] = relationship(
        back_populates="request",
        foreign_keys="Instance.request_id",
        uselist=False,
        passive_deletes=True,
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<InstanceRequest id={self.id} name={self.name!r} status={self.status}>"
