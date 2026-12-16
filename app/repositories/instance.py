"""Repository for the ``instances`` table (deployed containers / VMs).

``instances.request_id`` is UNIQUE, which is the last line of defence against
duplicate provisioning: even if two workers raced past every other guard, the
database admits exactly one instance row per request.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import func, select

from app.db.base import Base
from app.models.enums import InstanceStatus
from app.models.instance import Instance
from app.repositories.base import BaseRepository


class InstanceRepository(BaseRepository[Instance]):
    model = Instance

    async def get_by_request(
        self, request_id: uuid.UUID, *, for_update: bool = False
    ) -> Instance | None:
        """The instance provisioned for ``request_id`` (at most one)."""
        stmt = select(Instance).where(Instance.request_id == request_id)
        if for_update:
            stmt = stmt.with_for_update()
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def get_by_request_locked(
        self, request_id: uuid.UUID, *, parent: Base | None = None
    ) -> Instance | None:
        """Fetch the instance holding its row lock.

        ``parent`` (the request) is locked first when it is passed in, because
        the job runner always locks ``instance_requests -> provisioning_jobs ->
        instances``.  Locking in the same order everywhere is what keeps the
        worker and the request-cancellation path deadlock-free.
        """
        if parent is not None:
            await self.session.refresh(parent, with_for_update=True)
        return await self.get_by_request(request_id, for_update=True)

    async def get_by_provider_id(
        self, *, server_id: uuid.UUID, provider_instance_id: str
    ) -> Instance | None:
        """Look an instance up by the provider's own identifier."""
        result = await self.session.execute(
            select(Instance).where(
                Instance.server_id == server_id,
                Instance.provider_instance_id == provider_instance_id,
            )
        )
        return result.scalar_one_or_none()

    async def list_for_user(
        self, user_id: uuid.UUID, *, limit: int = 100, offset: int = 0
    ) -> Sequence[Instance]:
        """Instances owned by ``user_id`` (newest first)."""
        stmt = (
            select(Instance)
            .where(Instance.user_id == user_id)
            .order_by(Instance.created_at.desc(), Instance.id)
            .limit(limit)
            .offset(offset)
        )
        return (await self.session.execute(stmt)).scalars().all()

    async def count_for_server(self, server_id: uuid.UUID) -> int:
        stmt = (
            select(func.count())
            .select_from(Instance)
            .where(Instance.server_id == server_id)
        )
        return int((await self.session.execute(stmt)).scalar_one())

    async def mark_deleted(
        self, instance: Instance, *, deleted_at: object
    ) -> Instance:
        """Soft-delete an instance (``DELETED`` <=> ``deleted_at IS NOT NULL``)."""
        instance.status = InstanceStatus.DELETED.value
        instance.deleted_at = deleted_at  # type: ignore[assignment]
        await self.session.flush()
        return instance


__all__ = ["InstanceRepository"]
