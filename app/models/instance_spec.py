"""``instance_specs`` table - the catalogue of resource specifications."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Index,
    Integer,
    String,
    Text,
    true,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin, check_in, uuid_pk
from app.models.enums import INSTANCE_TYPE_VALUES, InstanceType

if TYPE_CHECKING:  # pragma: no cover
    from app.models.instance import Instance
    from app.models.request import InstanceRequest


class InstanceSpec(TimestampMixin, Base):
    __tablename__ = "instance_specs"
    __table_args__ = (
        CheckConstraint(
            check_in("instance_type", INSTANCE_TYPE_VALUES),
            name="instance_specs_instance_type_check",
        ),
        CheckConstraint("cpu_cores > 0", name="instance_specs_cpu_cores_check"),
        CheckConstraint("memory_mb > 0", name="instance_specs_memory_mb_check"),
        CheckConstraint("storage_gb > 0", name="instance_specs_storage_gb_check"),
        Index("idx_instance_specs_type", "instance_type"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    name: Mapped[str] = mapped_column(String(100), unique=True, nullable=False)
    instance_type: Mapped[str] = mapped_column(
        String(20), nullable=False, default=InstanceType.CONTAINER.value
    )
    cpu_cores: Mapped[int] = mapped_column(Integer, nullable=False)
    memory_mb: Mapped[int] = mapped_column(Integer, nullable=False)
    storage_gb: Mapped[int] = mapped_column(Integer, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=true()
    )

    requests: Mapped[list["InstanceRequest"]] = relationship(
        back_populates="spec",
        foreign_keys="InstanceRequest.spec_id",
        passive_deletes=True,
    )
    instances: Mapped[list["Instance"]] = relationship(
        back_populates="spec",
        foreign_keys="Instance.spec_id",
        passive_deletes=True,
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<InstanceSpec id={self.id} name={self.name!r} type={self.instance_type}>"
