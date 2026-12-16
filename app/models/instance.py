"""``instances`` table - deployed Docker containers and Proxmox VMs."""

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
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin, check_in, uuid_pk
from app.models.enums import (
    INSTANCE_STATUS_VALUES,
    INSTANCE_TYPE_VALUES,
    InstanceStatus,
    InstanceType,
)

if TYPE_CHECKING:  # pragma: no cover
    from app.models.instance_spec import InstanceSpec
    from app.models.request import InstanceRequest
    from app.models.server import Server
    from app.models.user import User


class Instance(TimestampMixin, Base):
    __tablename__ = "instances"
    __table_args__ = (
        UniqueConstraint(
            "server_id",
            "provider_instance_id",
            name="instances_server_id_provider_instance_id_key",
        ),
        # ``request_id`` is UNIQUE in the live schema (declared inline below).
        CheckConstraint(
            check_in("instance_type", INSTANCE_TYPE_VALUES),
            name="instances_instance_type_check",
        ),
        CheckConstraint(
            check_in("status", INSTANCE_STATUS_VALUES), name="instances_status_check"
        ),
        # Soft-delete invariant: DELETED <=> deleted_at IS NOT NULL.
        # The live database names this constraint ``instances_check``.
        CheckConstraint(
            "(status = 'DELETED' AND deleted_at IS NOT NULL)"
            " OR (status <> 'DELETED' AND deleted_at IS NULL)",
            name="instances_check",
        ),
        Index("idx_instances_user", "user_id"),
        Index("idx_instances_server", "server_id"),
        Index("idx_instances_status", "status"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()

    # --- Foreign keys (all ON DELETE RESTRICT in the live schema) ---------
    request_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("instance_requests.id", ondelete="RESTRICT"),
        nullable=False,
        unique=True,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="RESTRICT"),
        nullable=False,
    )
    server_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("servers.id", ondelete="RESTRICT"),
        nullable=False,
    )
    spec_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("instance_specs.id", ondelete="RESTRICT"),
        nullable=False,
    )

    # --- Attributes -------------------------------------------------------
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    instance_type: Mapped[str] = mapped_column(
        String(20), nullable=False, default=InstanceType.CONTAINER.value
    )
    # Docker container ID or Proxmox VMID
    provider_instance_id: Mapped[str] = mapped_column(String(255), nullable=False)
    ip_address: Mapped[str | None] = mapped_column(String(45), nullable=True)
    status: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default=InstanceStatus.CREATING.value,
        server_default=text("'CREATING'::character varying"),
    )
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # --- Relationships ----------------------------------------------------
    user: Mapped["User"] = relationship(back_populates="instances")
    server: Mapped["Server"] = relationship(back_populates="instances")
    spec: Mapped["InstanceSpec"] = relationship(back_populates="instances")
    request: Mapped["InstanceRequest"] = relationship(back_populates="instance")

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Instance id={self.id} name={self.name!r} status={self.status}>"
