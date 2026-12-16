"""Repository for ``request_events`` (append-only status history).

Events are never updated or deleted: the table is the audit trail of every
status change, so this repository only appends and reads.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import func, select

from app.models.request_event import RequestEvent
from app.repositories.base import BaseRepository


class RequestEventRepository(BaseRepository[RequestEvent]):
    model = RequestEvent

    async def append(
        self,
        *,
        request_id: uuid.UUID,
        actor_id: uuid.UUID | None,
        old_status: str | None,
        new_status: str,
        comment: str | None = None,
    ) -> RequestEvent:
        """Append one history row (flushed with the caller's transaction)."""
        return await self.add(
            RequestEvent(
                request_id=request_id,
                actor_id=actor_id,
                old_status=old_status,
                new_status=new_status,
                comment=comment,
            )
        )

    async def list_for_request(
        self,
        request_id: uuid.UUID,
        *,
        oldest_first: bool = True,
        limit: int = 20,
        offset: int = 0,
    ) -> Sequence[RequestEvent]:
        """Paginated history for one request."""
        order = (
            (RequestEvent.created_at.asc(), RequestEvent.id.asc())
            if oldest_first
            else (RequestEvent.created_at.desc(), RequestEvent.id.desc())
        )
        stmt = (
            select(RequestEvent)
            .where(RequestEvent.request_id == request_id)
            .order_by(*order)
            .limit(limit)
            .offset(offset)
        )
        return (await self.session.execute(stmt)).scalars().all()

    async def count_for_request(self, request_id: uuid.UUID) -> int:
        stmt = (
            select(func.count())
            .select_from(RequestEvent)
            .where(RequestEvent.request_id == request_id)
        )
        return int((await self.session.execute(stmt)).scalar_one())


__all__ = ["RequestEventRepository"]
