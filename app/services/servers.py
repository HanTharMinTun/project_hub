"""Server management service (ADMIN only).

Rules enforced here:

* ``(name, provider_type)`` is unique - mirrors the database constraint;
* deletion is refused while any instance or provisioning job still references
  the server (all FKs are ``ON DELETE RESTRICT``);
* the health endpoint probes the endpoint and reports a sanitised result;
* every mutation is written to ``audit_logs`` in the same transaction.

Provider **credentials are never handled here** - the ``servers`` table stores
only host/port, and the provider clients read secrets from the environment.
"""

from __future__ import annotations

import uuid

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    DuplicateServerError,
    ResourceInUseError,
    ServerNotFoundError,
)
from app.core.logging import get_logger
from app.infrastructure.health import ProviderHealth, check_server_health
from app.models.server import Server
from app.models.user import User
from app.repositories.audit_log import AuditLogRepository
from app.repositories.server import ServerRepository
from app.schemas.server import (
    PaginatedServers,
    ServerCreate,
    ServerListQuery,
    ServerRead,
    ServerUpdate,
)
from app.schemas.user import PaginationMeta

logger = get_logger(__name__)

ENTITY = "server"


class ServerService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.servers = ServerRepository(session)
        self.audit = AuditLogRepository(session)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    async def _get_or_404(self, server_id: uuid.UUID) -> Server:
        server = await self.servers.get(server_id)
        if server is None:
            raise ServerNotFoundError(server_id)
        return server

    async def _audit(
        self, *, action: str, actor: User, server: Server, details: dict
    ) -> None:
        await self.audit.record(
            action=action,
            actor_id=actor.id,
            entity_type=ENTITY,
            entity_id=server.id,
            details=details,
        )

    async def _commit(self) -> None:
        try:
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            logger.warning("Integrity error on server write: %s", exc.orig)
            raise DuplicateServerError from exc

    # ------------------------------------------------------------------
    # Create
    # ------------------------------------------------------------------
    async def create_server(self, *, payload: ServerCreate, actor: User) -> Server:
        if await self.servers.exists_name_provider(payload.name, payload.provider_type):
            raise DuplicateServerError

        server = Server(
            name=payload.name,
            provider_type=payload.provider_type,
            host=payload.host,
            port=payload.port,
        )
        self.session.add(server)
        await self.session.flush()
        await self.session.refresh(server)

        await self._audit(
            action="server.created",
            actor=actor,
            server=server,
            details={
                "name": server.name,
                "provider_type": server.provider_type,
                "host": server.host,
                "port": server.port,
                "status": server.status,
            },
        )
        await self._commit()
        logger.info("Admin %s created server %s (%s)", actor.id, server.id, server.host)
        return server

    # ------------------------------------------------------------------
    # Read
    # ------------------------------------------------------------------
    async def get_server(self, server_id: uuid.UUID) -> Server:
        return await self._get_or_404(server_id)

    async def list_servers(self, query: ServerListQuery) -> PaginatedServers:
        filters = {
            "provider_type": query.provider_type,
            "status": query.status,
            "search": query.search,
        }
        total = await self.servers.count(**filters)
        items = await self.servers.search(
            **filters, limit=query.limit, offset=query.offset
        )
        pages = (total + query.limit - 1) // query.limit if total else 0
        return PaginatedServers(
            items=[ServerRead.model_validate(s) for s in items],
            pagination=PaginationMeta(
                page=query.page,
                limit=query.limit,
                total=total,
                pages=pages,
                has_next=query.page < pages,
                has_previous=query.page > 1,
            ),
        )

    # ------------------------------------------------------------------
    # Update
    # ------------------------------------------------------------------
    async def update_server(
        self, *, server_id: uuid.UUID, payload: ServerUpdate, actor: User
    ) -> Server:
        server = await self._get_or_404(server_id)

        if await self.servers.exists_name_provider(
            payload.name, payload.provider_type, exclude_id=server.id
        ):
            raise DuplicateServerError

        changes = {
            field: {"from": getattr(server, field), "to": value}
            for field, value in (
                ("name", payload.name),
                ("provider_type", payload.provider_type),
                ("host", payload.host),
                ("port", payload.port),
            )
            if getattr(server, field) != value
        }

        server.name = payload.name
        server.provider_type = payload.provider_type
        server.host = payload.host
        server.port = payload.port
        await self.session.flush()

        await self._audit(
            action="server.updated",
            actor=actor,
            server=server,
            details={"changes": changes},
        )
        await self._commit()
        # ``commit()`` expires ORM attributes; refresh so server-side values
        # (e.g. ``updated_at``) are loaded before the response is serialized.
        await self.session.refresh(server)
        logger.info("Admin %s updated server %s", actor.id, server.id)
        return server

    # ------------------------------------------------------------------
    # Delete
    # ------------------------------------------------------------------
    async def delete_server(self, *, server_id: uuid.UUID, actor: User) -> None:
        server = await self._get_or_404(server_id)

        refs = await self.servers.reference_counts(server.id)
        in_use = {key: count for key, count in refs.items() if count}
        if in_use:
            raise ResourceInUseError(
                "Server is referenced by existing instances or provisioning jobs",
                in_use_by=in_use,
            )

        snapshot = {
            "name": server.name,
            "provider_type": server.provider_type,
            "host": server.host,
            "port": server.port,
        }
        await self._audit(
            action="server.deleted", actor=actor, server=server, details=snapshot
        )
        await self.session.delete(server)
        await self._commit()
        logger.info("Admin %s deleted server %s", actor.id, server_id)

    # ------------------------------------------------------------------
    # Health
    # ------------------------------------------------------------------
    async def check_health(
        self, server_id: uuid.UUID
    ) -> tuple[Server, ProviderHealth]:
        server = await self._get_or_404(server_id)
        health = await check_server_health(
            provider_type=server.provider_type, host=server.host, port=server.port
        )
        return server, health
