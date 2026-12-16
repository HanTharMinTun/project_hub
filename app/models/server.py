"""``servers`` table - Docker Engine and Proxmox hosts."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from sqlalchemy import (
    CheckConstraint,
    Index,
    Integer,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin, check_in, uuid_pk
from app.models.enums import (
    PROVIDER_TYPE_VALUES,
    SERVER_STATUS_VALUES,
    ProviderType,
    ServerStatus,
)

if TYPE_CHECKING:  # pragma: no cover
    from app.models.instance import Instance


class Server(TimestampMixin, Base):
    __tablename__ = "servers"
    __table_args__ = (
        UniqueConstraint("name", "provider_type", name="servers_name_provider_type_key"),
        CheckConstraint(
            check_in("provider_type", PROVIDER_TYPE_VALUES),
            name="servers_provider_type_check",
        ),
        CheckConstraint(
            check_in("status", SERVER_STATUS_VALUES), name="servers_status_check"
        ),
        CheckConstraint("port BETWEEN 1 AND 65535", name="servers_port_check"),
        Index("idx_servers_provider", "provider_type"),
        Index("idx_servers_status", "status"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    provider_type: Mapped[str] = mapped_column(
        String(20), nullable=False, default=ProviderType.DOCKER.value
    )
    host: Mapped[str] = mapped_column(String(255), nullable=False)
    port: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=ServerStatus.OFFLINE.value,
        server_default=text("'OFFLINE'::character varying"),
    )

    instances: Mapped[list["Instance"]] = relationship(
        back_populates="server",
        foreign_keys="Instance.server_id",
        passive_deletes=True,
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Server id={self.id} name={self.name!r} type={self.provider_type}>"
