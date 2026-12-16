"""Repository for the ``instance_specs`` table (resource catalogue)."""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import func, select

from app.models.instance import Instance
from app.models.instance_spec import InstanceSpec
from app.models.request import InstanceRequest
from app.repositories.base import BaseRepository


class InstanceSpecRepository(BaseRepository[InstanceSpec]):
    model = InstanceSpec

    async def get_by_name(self, name: str) -> InstanceSpec | None:
        result = await self.session.execute(
            select(InstanceSpec).where(func.lower(InstanceSpec.name) == name.lower())
        )
        return result.scalar_one_or_none()

    async def exists_name(
        self, name: str, *, exclude_id: uuid.UUID | None = None
    ) -> bool:
        stmt = select(InstanceSpec.id).where(
            func.lower(InstanceSpec.name) == name.lower()
        )
        if exclude_id is not None:
            stmt = stmt.where(InstanceSpec.id != exclude_id)
        return (await self.session.execute(stmt.limit(1))).first() is not None

    def _filters(
        self,
        *,
        instance_type: str | None,
        is_active: bool | None,
        search: str | None,
    ) -> list:
        clauses = []
        if instance_type is not None:
            clauses.append(InstanceSpec.instance_type == instance_type)
        if is_active is not None:
            clauses.append(InstanceSpec.is_active.is_(is_active))
        if search:
            pattern = f"%{search.strip().lower()}%"
            clauses.append(
                (func.lower(InstanceSpec.name).like(pattern))
                | (
                    func.lower(func.coalesce(InstanceSpec.description, "")).like(
                        pattern
                    )
                )
            )
        return clauses

    async def search(
        self,
        *,
        instance_type: str | None = None,
        is_active: bool | None = None,
        search: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> Sequence[InstanceSpec]:
        stmt = select(InstanceSpec)
        for clause in self._filters(
            instance_type=instance_type, is_active=is_active, search=search
        ):
            stmt = stmt.where(clause)
        stmt = (
            stmt.order_by(InstanceSpec.created_at.desc(), InstanceSpec.id)
            .limit(limit)
            .offset(offset)
        )
        return (await self.session.execute(stmt)).scalars().all()

    async def count(
        self,
        *,
        instance_type: str | None = None,
        is_active: bool | None = None,
        search: str | None = None,
    ) -> int:
        stmt = select(func.count()).select_from(InstanceSpec)
        for clause in self._filters(
            instance_type=instance_type, is_active=is_active, search=search
        ):
            stmt = stmt.where(clause)
        return int((await self.session.execute(stmt)).scalar_one())

    async def reference_counts(self, spec_id: uuid.UUID) -> dict[str, int]:
        """How many rows reference this spec (used to block deletion)."""
        requests = (
            await self.session.execute(
                select(func.count())
                .select_from(InstanceRequest)
                .where(InstanceRequest.spec_id == spec_id)
            )
        ).scalar_one()
        instances = (
            await self.session.execute(
                select(func.count())
                .select_from(Instance)
                .where(Instance.spec_id == spec_id)
            )
        ).scalar_one()
        return {"instance_requests": int(requests), "instances": int(instances)}

    async def set_active(self, spec: InstanceSpec, is_active: bool) -> InstanceSpec:
        spec.is_active = is_active
        await self.session.flush()
        return spec
