"""Repository for the ``instance_requests`` table.

Only SQL lives here.  The "who may see what" rules are expressed as explicit
filters (``user_id``, ``status``, ...) so the service layer stays in charge of
policy, and ``get_for_update`` provides the row lock the approval flow needs to
serialise concurrent reviewers.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Sequence
from typing import Any

from sqlalchemy import func, or_, select

from app.models.instance_spec import InstanceSpec
from app.models.request import InstanceRequest
from app.repositories.base import BaseRepository


class InstanceRequestRepository(BaseRepository[InstanceRequest]):
    model = InstanceRequest

    # ------------------------------------------------------------------
    # Lookups
    # ------------------------------------------------------------------
    async def get_for_update(self, request_id: uuid.UUID) -> InstanceRequest | None:
        """Fetch a request holding a ``SELECT ... FOR UPDATE`` row lock.

        Concurrent reviewers therefore serialise: the second one waits for the
        first transaction to commit and then observes the new status, which is
        what makes duplicate approvals impossible.
        """
        result = await self.session.execute(
            select(InstanceRequest)
            .where(InstanceRequest.id == request_id)
            .with_for_update()
        )
        return result.scalar_one_or_none()

    async def get_owned(
        self, request_id: uuid.UUID, *, user_id: uuid.UUID
    ) -> InstanceRequest | None:
        """Fetch a request only when it belongs to ``user_id``."""
        result = await self.session.execute(
            select(InstanceRequest).where(
                InstanceRequest.id == request_id,
                InstanceRequest.user_id == user_id,
            )
        )
        return result.scalar_one_or_none()

    async def get_owned_for_update(
        self, request_id: uuid.UUID, *, user_id: uuid.UUID
    ) -> InstanceRequest | None:
        """Owner-scoped fetch with a row lock (used by cancel)."""
        result = await self.session.execute(
            select(InstanceRequest)
            .where(
                InstanceRequest.id == request_id,
                InstanceRequest.user_id == user_id,
            )
            .with_for_update()
        )
        return result.scalar_one_or_none()

    async def exists_active_name(
        self,
        *,
        user_id: uuid.UUID,
        name: str,
        active_statuses: Iterable[str],
        exclude_id: uuid.UUID | None = None,
    ) -> bool:
        """Whether the student already holds an active request with this name."""
        stmt = select(InstanceRequest.id).where(
            InstanceRequest.user_id == user_id,
            func.lower(InstanceRequest.name) == name.lower(),
            InstanceRequest.status.in_(tuple(active_statuses)),
        )
        if exclude_id is not None:
            stmt = stmt.where(InstanceRequest.id != exclude_id)
        return (await self.session.execute(stmt.limit(1))).first() is not None

    # ------------------------------------------------------------------
    # Search + pagination
    # ------------------------------------------------------------------
    def _filters(
        self,
        *,
        user_id: uuid.UUID | None,
        status: str | None,
        spec_id: uuid.UUID | None,
        search: str | None,
    ) -> list[Any]:
        clauses: list[Any] = []
        if user_id is not None:
            clauses.append(InstanceRequest.user_id == user_id)
        if status is not None:
            clauses.append(InstanceRequest.status == status)
        if spec_id is not None:
            clauses.append(InstanceRequest.spec_id == spec_id)
        if search:
            pattern = f"%{search.strip().lower()}%"
            clauses.append(
                or_(
                    func.lower(InstanceRequest.name).like(pattern),
                    func.lower(func.coalesce(InstanceRequest.purpose, "")).like(
                        pattern
                    ),
                    InstanceRequest.spec_id.in_(
                        select(InstanceSpec.id).where(
                            func.lower(InstanceSpec.name).like(pattern)
                        )
                    ),
                )
            )
        return clauses

    async def search(
        self,
        *,
        user_id: uuid.UUID | None = None,
        status: str | None = None,
        spec_id: uuid.UUID | None = None,
        search: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> Sequence[InstanceRequest]:
        """Filtered, ordered (newest first) and paginated listing."""
        stmt = select(InstanceRequest)
        for clause in self._filters(
            user_id=user_id, status=status, spec_id=spec_id, search=search
        ):
            stmt = stmt.where(clause)
        stmt = (
            stmt.order_by(InstanceRequest.created_at.desc(), InstanceRequest.id)
            .limit(limit)
            .offset(offset)
        )
        return (await self.session.execute(stmt)).scalars().all()

    async def count(
        self,
        *,
        user_id: uuid.UUID | None = None,
        status: str | None = None,
        spec_id: uuid.UUID | None = None,
        search: str | None = None,
    ) -> int:
        """Total rows matching the same filters (used for pagination)."""
        stmt = select(func.count()).select_from(InstanceRequest)
        for clause in self._filters(
            user_id=user_id, status=status, spec_id=spec_id, search=search
        ):
            stmt = stmt.where(clause)
        return int((await self.session.execute(stmt)).scalar_one())


__all__ = ["InstanceRequestRepository"]
