"""``refresh_tokens`` table - server-side refresh-token state.

The eight original tables are left untouched by design.  Refresh rotation and
revocation need mutable server-side state (a stateless JWT cannot be revoked
before ``exp``), so this **new** table is introduced.

Lifecycle
---------
``login``      -> row created (``revoked_at IS NULL``)
``refresh``    -> old row gets ``revoked_at`` + ``replaced_by_jti`` (rotation)
``logout``     -> row gets ``revoked_at``
reuse detection -> every live row in the same ``family_id`` is revoked

Only the token's ``jti`` (a UUID) is stored - never the token itself.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import DateTime, ForeignKey, Index, String
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, CreatedAtMixin, uuid_pk

if TYPE_CHECKING:  # pragma: no cover
    from app.models.user import User


class RefreshToken(CreatedAtMixin, Base):
    __tablename__ = "refresh_tokens"
    __table_args__ = (
        Index("idx_refresh_tokens_user", "user_id"),
        Index("idx_refresh_tokens_jti", "jti", unique=True),
        Index("idx_refresh_tokens_family", "family_id"),
    )

    id: Mapped[uuid.UUID] = uuid_pk()

    # ON DELETE CASCADE: deleting a user removes their sessions.
    user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )

    jti: Mapped[str] = mapped_column(String(64), nullable=False)
    # All tokens descended from one login share a family (reuse detection).
    family_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    replaced_by_jti: Mapped[str | None] = mapped_column(String(64), nullable=True)

    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    revoked_reason: Mapped[str | None] = mapped_column(String(50), nullable=True)

    user_agent: Mapped[str | None] = mapped_column(String(255), nullable=True)
    ip_address: Mapped[str | None] = mapped_column(String(45), nullable=True)

    user: Mapped["User"] = relationship(back_populates="refresh_tokens")

    @property
    def is_active(self) -> bool:
        return self.revoked_at is None

    def __repr__(self) -> str:  # pragma: no cover
        state = "revoked" if self.revoked_at else "active"
        return f"<RefreshToken jti={self.jti} user={self.user_id} {state}>"
