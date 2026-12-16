"""``request_events`` table - immutable status-history for a request."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from sqlalchemy import ForeignKey, Index, String, Text
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, CreatedAtMixin, uuid_pk

if TYPE_CHECKING:  # pragma: no cover
    from app.models.request import InstanceRequest


class RequestEvent(CreatedAtMixin, Base):
    __tablename__ = "request_events"
    __table_args__ = (Index("idx_request_events_request", "request_id", "created_at"),)

    id: Mapped[uuid.UUID] = uuid_pk()

    request_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("instance_requests.id", ondelete="RESTRICT"),
        nullable=False,
    )
    # Actor is nullable + ON DELETE SET NULL in the live schema.
    actor_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )

    old_status: Mapped[str | None] = mapped_column(String(30), nullable=True)
    new_status: Mapped[str] = mapped_column(String(30), nullable=False)
    comment: Mapped[str | None] = mapped_column(Text, nullable=True)

    request: Mapped["InstanceRequest"] = relationship(
        back_populates="events", foreign_keys=[request_id]
    )

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"<RequestEvent id={self.id} request={self.request_id} "
            f"{self.old_status}->{self.new_status}>"
        )
