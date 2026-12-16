"""``users`` table - admin and student accounts."""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Index,
    String,
    Text,
    true,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, TimestampMixin, check_in, uuid_pk
from app.models.enums import USER_ROLE_VALUES, UserRole

if TYPE_CHECKING:  # pragma: no cover
    from app.models.instance import Instance
    from app.models.refresh_token import RefreshToken
    from app.models.request import InstanceRequest


class User(TimestampMixin, Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint(check_in("role", USER_ROLE_VALUES), name="users_role_check"),
        Index("idx_users_role", "role"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()
    username: Mapped[str] = mapped_column(String(50), unique=True, nullable=False)
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    full_name: Mapped[str] = mapped_column(String(150), nullable=False)
    role: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=UserRole.STUDENT.value,
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=true()
    )

    # Relationships -------------------------------------------------------
    # A user owns many requests; an admin reviews many requests.  The DB uses
    # two separate FKs to ``users`` (user_id, reviewed_by) with ON DELETE
    # RESTRICT, hence the explicit ``foreign_keys`` on each relationship.
    requests: Mapped[list["InstanceRequest"]] = relationship(
        back_populates="user",
        foreign_keys="InstanceRequest.user_id",
        passive_deletes=True,
    )
    reviewed_requests: Mapped[list["InstanceRequest"]] = relationship(
        back_populates="reviewer",
        foreign_keys="InstanceRequest.reviewed_by",
        passive_deletes=True,
    )
    instances: Mapped[list["Instance"]] = relationship(
        back_populates="user",
        foreign_keys="Instance.user_id",
        passive_deletes=True,
    )
    # Active/expired refresh-token records (ON DELETE CASCADE).
    refresh_tokens: Mapped[list["RefreshToken"]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<User id={self.id} username={self.username!r} role={self.role}>"
