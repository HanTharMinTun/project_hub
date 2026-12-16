"""Instance specification service.

Visibility rules
----------------
* **ADMIN** may create/update/deactivate/delete and sees every spec, active or
  not.
* **STUDENT** may only *read*, and only **active** specs - enforced in every
  student-facing query (list, get) rather than in the route, so no code path can
  accidentally leak a draft spec.

Deletion is refused while any ``instance_requests`` or ``instances`` row
references the spec (all FKs are ``ON DELETE RESTRICT``).
"""

from __future__ import annotations

import uuid

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    DuplicateSpecNameError,
    ResourceInUseError,
    SpecNotFoundError,
)
from app.core.logging import get_logger
from app.models.instance_spec import InstanceSpec
from app.models.user import User
from app.repositories.audit_log import AuditLogRepository
from app.repositories.instance_spec import InstanceSpecRepository
from app.schemas.instance_spec import (
    PaginatedSpecs,
    SpecCreate,
    SpecListQuery,
    SpecRead,
    SpecUpdate,
)
from app.schemas.user import PaginationMeta

logger = get_logger(__name__)

ENTITY = "instance_spec"


class InstanceSpecService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.specs = InstanceSpecRepository(session)
        self.audit = AuditLogRepository(session)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    async def _get_or_404(
        self, spec_id: uuid.UUID, *, active_only: bool = False
    ) -> InstanceSpec:
        spec = await self.specs.get(spec_id)
        # Hiding inactive specs from students: return 404 (not 403) so the
        # existence of draft specs is not disclosed.
        if spec is None or (active_only and not spec.is_active):
            raise SpecNotFoundError(spec_id)
        return spec

    async def _audit(
        self, *, action: str, actor: User, spec: InstanceSpec, details: dict
    ) -> None:
        await self.audit.record(
            action=action,
            actor_id=actor.id,
            entity_type=ENTITY,
            entity_id=spec.id,
            details=details,
        )

    async def _commit(self) -> None:
        try:
            await self.session.commit()
        except IntegrityError as exc:
            await self.session.rollback()
            logger.warning("Integrity error on spec write: %s", exc.orig)
            raise DuplicateSpecNameError from exc

    @staticmethod
    def _snapshot(spec: InstanceSpec) -> dict:
        return {
            "name": spec.name,
            "instance_type": spec.instance_type,
            "cpu_cores": spec.cpu_cores,
            "memory_mb": spec.memory_mb,
            "storage_gb": spec.storage_gb,
            "is_active": spec.is_active,
        }

    # ------------------------------------------------------------------
    # Create
    # ------------------------------------------------------------------
    async def create_spec(self, *, payload: SpecCreate, actor: User) -> InstanceSpec:
        if await self.specs.exists_name(payload.name):
            raise DuplicateSpecNameError

        spec = InstanceSpec(
            name=payload.name,
            instance_type=payload.instance_type,
            cpu_cores=payload.cpu_cores,
            memory_mb=payload.memory_mb,
            storage_gb=payload.storage_gb,
            description=payload.description,
            is_active=payload.is_active,
        )
        self.session.add(spec)
        await self.session.flush()
        await self.session.refresh(spec)

        await self._audit(
            action="instance_spec.created",
            actor=actor,
            spec=spec,
            details=self._snapshot(spec),
        )
        await self._commit()
        await self.session.refresh(spec)  # reload server-side values (updated_at)
        logger.info("Admin %s created spec %s (%s)", actor.id, spec.id, spec.name)
        return spec

    # ------------------------------------------------------------------
    # Read
    # ------------------------------------------------------------------
    async def get_spec(
        self, spec_id: uuid.UUID, *, active_only: bool = False
    ) -> InstanceSpec:
        return await self._get_or_404(spec_id, active_only=active_only)

    async def list_specs(
        self,
        query: SpecListQuery,
        *,
        active_only: bool = False,
    ) -> PaginatedSpecs:
        """Paginated listing.  ``active_only`` is set for STUDENT callers."""
        is_active = True if active_only else query.is_active
        filters = {
            "instance_type": query.instance_type,
            "is_active": is_active,
            "search": query.search,
        }
        total = await self.specs.count(**filters)
        items = await self.specs.search(
            **filters, limit=query.limit, offset=query.offset
        )
        pages = (total + query.limit - 1) // query.limit if total else 0
        return PaginatedSpecs(
            items=[SpecRead.model_validate(s) for s in items],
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
    async def update_spec(
        self, *, spec_id: uuid.UUID, payload: SpecUpdate, actor: User
    ) -> InstanceSpec:
        spec = await self._get_or_404(spec_id)

        if await self.specs.exists_name(payload.name, exclude_id=spec.id):
            raise DuplicateSpecNameError

        changes = {
            field: {"from": getattr(spec, field), "to": value}
            for field, value in (
                ("name", payload.name),
                ("instance_type", payload.instance_type),
                ("cpu_cores", payload.cpu_cores),
                ("memory_mb", payload.memory_mb),
                ("storage_gb", payload.storage_gb),
                ("description", payload.description),
                ("is_active", payload.is_active),
            )
            if getattr(spec, field) != value
        }

        spec.name = payload.name
        spec.instance_type = payload.instance_type
        spec.cpu_cores = payload.cpu_cores
        spec.memory_mb = payload.memory_mb
        spec.storage_gb = payload.storage_gb
        spec.description = payload.description
        spec.is_active = payload.is_active
        await self.session.flush()

        await self._audit(
            action="instance_spec.updated",
            actor=actor,
            spec=spec,
            details={"changes": changes},
        )
        await self._commit()
        await self.session.refresh(spec)  # reload server-side values (updated_at)
        logger.info("Admin %s updated spec %s", actor.id, spec.id)
        return spec

    # ------------------------------------------------------------------
    # Activate / deactivate
    # ------------------------------------------------------------------
    async def set_status(
        self, *, spec_id: uuid.UUID, is_active: bool, actor: User
    ) -> InstanceSpec:
        spec = await self._get_or_404(spec_id)

        if spec.is_active == is_active:
            return spec  # idempotent: no write, no audit noise

        await self.specs.set_active(spec, is_active)
        await self._audit(
            action=(
                "instance_spec.activated" if is_active
                else "instance_spec.deactivated"
            ),
            actor=actor,
            spec=spec,
            details={"is_active": is_active, "previous": not is_active},
        )
        await self._commit()
        await self.session.refresh(spec)  # reload server-side values (updated_at)
        logger.info(
            "Admin %s %s spec %s",
            actor.id,
            "activated" if is_active else "deactivated",
            spec.id,
        )
        return spec

    # ------------------------------------------------------------------
    # Delete
    # ------------------------------------------------------------------
    async def delete_spec(self, *, spec_id: uuid.UUID, actor: User) -> None:
        spec = await self._get_or_404(spec_id)

        refs = await self.specs.reference_counts(spec.id)
        in_use = {key: count for key, count in refs.items() if count}
        if in_use:
            raise ResourceInUseError(
                "Specification is referenced by existing requests or instances "
                "and cannot be deleted (deactivate it instead)",
                in_use_by=in_use,
            )

        snapshot = self._snapshot(spec)
        await self._audit(
            action="instance_spec.deleted", actor=actor, spec=spec, details=snapshot
        )
        await self.session.delete(spec)
        await self._commit()
        logger.info("Admin %s deleted spec %s", actor.id, spec_id)
