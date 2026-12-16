"""Repository for ``refresh_tokens`` (rotation + revocation state)."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import select, update

from app.models.refresh_token import RefreshToken
from app.repositories.base import BaseRepository


class RefreshTokenRepository(BaseRepository[RefreshToken]):
    model = RefreshToken

    async def get_by_jti(self, jti: str) -> RefreshToken | None:
        result = await self.session.execute(
            select(RefreshToken).where(RefreshToken.jti == jti)
        )
        return result.scalar_one_or_none()

    async def create(
        self,
        *,
        user_id: uuid.UUID,
        jti: str,
        expires_at: datetime,
        family_id: uuid.UUID | None = None,
        user_agent: str | None = None,
        ip_address: str | None = None,
    ) -> RefreshToken:
        """Persist a newly issued refresh token."""
        record = RefreshToken(
            user_id=user_id,
            jti=jti,
            family_id=family_id or uuid.uuid4(),
            expires_at=expires_at,
            user_agent=(user_agent or "")[:255] or None,
            ip_address=(ip_address or "")[:45] or None,
        )
        return await self.add(record)

    async def revoke(
        self,
        record: RefreshToken,
        *,
        reason: str,
        replaced_by_jti: str | None = None,
    ) -> RefreshToken:
        """Revoke a single token record (idempotent)."""
        if record.revoked_at is None:
            record.revoked_at = datetime.now(timezone.utc)
            record.revoked_reason = reason[:50]
        if replaced_by_jti:
            record.replaced_by_jti = replaced_by_jti
        await self.session.flush()
        return record

    async def revoke_family(self, family_id: uuid.UUID, *, reason: str) -> int:
        """Revoke every still-active token in a rotation family.

        Used when a revoked/rotated refresh token is presented again, which
        strongly suggests token theft: the whole session chain is terminated.
        """
        stmt = (
            update(RefreshToken)
            .where(
                RefreshToken.family_id == family_id,
                RefreshToken.revoked_at.is_(None),
            )
            .values(
                revoked_at=datetime.now(timezone.utc),
                revoked_reason=reason[:50],
            )
        )
        result = await self.session.execute(stmt)
        await self.session.flush()
        return int(result.rowcount or 0)

    async def revoke_all_for_user(
        self, user_id: uuid.UUID, *, reason: str
    ) -> int:
        """Revoke every active token for a user (e.g. forced logout)."""
        stmt = (
            update(RefreshToken)
            .where(
                RefreshToken.user_id == user_id,
                RefreshToken.revoked_at.is_(None),
            )
            .values(
                revoked_at=datetime.now(timezone.utc),
                revoked_reason=reason[:50],
            )
        )
        result = await self.session.execute(stmt)
        await self.session.flush()
        return int(result.rowcount or 0)
