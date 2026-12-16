"""Generic async repository base.

Repositories are the **only** layer allowed to talk to the database.  They own
SQLAlchemy statements; services stay persistence-agnostic and testable.
"""

from __future__ import annotations

import uuid
from typing import Any, Generic, Sequence, TypeVar

from sqlalchemy import Select, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.base import Base

ModelT = TypeVar("ModelT", bound=Base)


class BaseRepository(Generic[ModelT]):
    """CRUD primitives shared by all concrete repositories."""

    model: type[ModelT]

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    # ------------------------------------------------------------------
    # Reads
    # ------------------------------------------------------------------
    async def get(self, entity_id: uuid.UUID | str) -> ModelT | None:
        """Fetch a single row by primary key."""
        return await self.session.get(self.model, entity_id)

    async def list(
        self,
        *,
        limit: int = 100,
        offset: int = 0,
        order_by: Any | None = None,
    ) -> Sequence[ModelT]:
        """Paginated listing (newest first by default when available)."""
        stmt: Select[tuple[ModelT]] = select(self.model)
        if order_by is not None:
            stmt = stmt.order_by(order_by)
        elif hasattr(self.model, "created_at"):
            stmt = stmt.order_by(self.model.created_at.desc())
        stmt = stmt.limit(limit).offset(offset)
        result = await self.session.execute(stmt)
        return result.scalars().all()

    async def count(self) -> int:
        """Total number of rows for the model."""
        result = await self.session.execute(select(func.count()).select_from(self.model))
        return int(result.scalar_one())

    async def exists(self, entity_id: uuid.UUID | str) -> bool:
        """Whether a row with the given primary key exists."""
        return await self.get(entity_id) is not None

    # ------------------------------------------------------------------
    # Writes (caller controls the transaction boundary)
    # ------------------------------------------------------------------
    async def add(self, entity: ModelT) -> ModelT:
        """Persist a new entity (flush assigns server defaults)."""
        self.session.add(entity)
        await self.session.flush()
        await self.session.refresh(entity)
        return entity

    async def update(self, entity: ModelT, **values: Any) -> ModelT:
        """Apply field updates to a managed entity."""
        for field, value in values.items():
            setattr(entity, field, value)
        await self.session.flush()
        await self.session.refresh(entity)
        return entity

    async def delete(self, entity: ModelT) -> None:
        """Delete an entity; the DB enforces ``ON DELETE RESTRICT`` rules."""
        await self.session.delete(entity)
        await self.session.flush()

    async def delete_by_id(self, entity_id: uuid.UUID | str) -> int:
        """Bulk delete by primary key, returning affected row count."""
        stmt = delete(self.model).where(self.model.id == entity_id)  # type: ignore[attr-defined]
        result = await self.session.execute(stmt)
        return int(result.rowcount or 0)
