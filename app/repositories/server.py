"""Repository for the ``servers`` table (Docker / Proxmox hosts)."""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import func, select

from app.models.enums import ServerStatus
from app.models.instance import Instance
from app.models.provisioning_job import ProvisioningJob
from app.models.server import Server
from app.repositories.base import BaseRepository


class ServerRepository(BaseRepository[Server]):
    model = Server

    async def get_by_name_and_provider(
        self, name: str, provider_type: str
    ) -> Server | None:
        result = await self.session.execute(
            select(Server).where(
                func.lower(Server.name) == name.lower(),
                Server.provider_type == provider_type,
            )
        )
        return result.scalar_one_or_none()

    async def exists_name_provider(
        self,
        name: str,
        provider_type: str,
        *,
        exclude_id: uuid.UUID | None = None,
    ) -> bool:
        stmt = select(Server.id).where(
            func.lower(Server.name) == name.lower(),
            Server.provider_type == provider_type,
        )
        if exclude_id is not None:
            stmt = stmt.where(Server.id != exclude_id)
        return (await self.session.execute(stmt.limit(1))).first() is not None

    def _filters(
        self,
        *,
        provider_type: str | None,
        status: str | None,
        search: str | None,
    ) -> list:
        clauses = []
        if provider_type is not None:
            clauses.append(Server.provider_type == provider_type)
        if status is not None:
            clauses.append(Server.status == status)
        if search:
            pattern = f"%{search.strip().lower()}%"
            clauses.append(
                (func.lower(Server.name).like(pattern))
                | (func.lower(Server.host).like(pattern))
            )
        return clauses

    async def search(
        self,
        *,
        provider_type: str | None = None,
        status: str | None = None,
        search: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> Sequence[Server]:
        stmt = select(Server)
        for clause in self._filters(
            provider_type=provider_type, status=status, search=search
        ):
            stmt = stmt.where(clause)
        stmt = (
            stmt.order_by(Server.created_at.desc(), Server.id).limit(limit).offset(offset)
        )
        return (await self.session.execute(stmt)).scalars().all()

    async def count(
        self,
        *,
        provider_type: str | None = None,
        status: str | None = None,
        search: str | None = None,
    ) -> int:
        stmt = select(func.count()).select_from(Server)
        for clause in self._filters(
            provider_type=provider_type, status=status, search=search
        ):
            stmt = stmt.where(clause)
        return int((await self.session.execute(stmt)).scalar_one())

    async def reference_counts(self, server_id: uuid.UUID) -> dict[str, int]:
        """How many rows reference this server (used to block deletion)."""
        instances = (
            await self.session.execute(
                select(func.count())
                .select_from(Instance)
                .where(Instance.server_id == server_id)
            )
        ).scalar_one()
        jobs = (
            await self.session.execute(
                select(func.count())
                .select_from(ProvisioningJob)
                .where(ProvisioningJob.server_id == server_id)
            )
        ).scalar_one()
        return {"instances": int(instances), "provisioning_jobs": int(jobs)}

    async def set_status(self, server: Server, status: str) -> Server:
        server.status = status
        await self.session.flush()
        return server
