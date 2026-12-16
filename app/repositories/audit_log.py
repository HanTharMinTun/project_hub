"""Repository for ``audit_logs`` (append-only activity trail)."""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select

from app.models.audit_log import AuditLog
from app.repositories.base import BaseRepository


class AuditLogRepository(BaseRepository[AuditLog]):
    model = AuditLog

    async def record(
        self,
        *,
        action: str,
        actor_id: uuid.UUID | None = None,
        entity_type: str | None = None,
        entity_id: uuid.UUID | None = None,
        details: dict[str, Any] | None = None,
    ) -> AuditLog:
        """Append one audit entry (flushed with the caller's transaction)."""
        entry = AuditLog(
            actor_id=actor_id,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            details=details or {},
        )
        self.session.add(entry)
        await self.session.flush()
        return entry

    async def list_for_entity(
        self,
        *,
        entity_type: str,
        entity_id: uuid.UUID,
        limit: int = 100,
        oldest_first: bool = False,
    ) -> list[AuditLog]:
        """History for one entity; ``oldest_first`` gives a chronological trail.

        Provisioning jobs use this to expose their full execution history -
        every status change is an audit row, so the trail survives process
        restarts and worker crashes.
        """
        order = (
            (AuditLog.created_at.asc(), AuditLog.id.asc())
            if oldest_first
            else (AuditLog.created_at.desc(), AuditLog.id.desc())
        )
        result = await self.session.execute(
            select(AuditLog)
            .where(
                AuditLog.entity_type == entity_type,
                AuditLog.entity_id == entity_id,
            )
            .order_by(*order)
            .limit(limit)
        )
        return list(result.scalars().all())

