"""User-management service (admin-only operations).

Business rules enforced here, not in the routes:

* every account created through this service is a **STUDENT**;
* passwords are hashed with Argon2id before they touch the database;
* usernames and emails are unique (case-insensitive), checked before writing so
  the caller gets a clean 409 instead of a database error;
* an administrator cannot deactivate their own account (lock-out protection);
* every mutation writes an ``audit_logs`` row in the same transaction.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    DuplicateEmailError,
    DuplicateUsernameError,
    SelfDeactivationError,
    UserNotFoundError,
)
from app.core.logging import get_logger
from app.core.security import hash_password
from app.models.enums import UserRole
from app.models.user import User
from app.repositories.audit_log import AuditLogRepository
from app.repositories.user import UserRepository
from app.schemas.user import (
    PaginationMeta,
    StudentCreate,
    StudentUpdate,
    UserListQuery,
)

logger = get_logger(__name__)

ENTITY = "user"


class UserService:
    """Admin-facing user management."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.users = UserRepository(session)
        self.audit = AuditLogRepository(session)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------
    async def _get_or_404(self, user_id: uuid.UUID) -> User:
        user = await self.users.get(user_id)
        if user is None:
            raise UserNotFoundError(user_id)
        return user

    async def _ensure_unique(
        self,
        *,
        username: str,
        email: str,
        exclude_id: uuid.UUID | None = None,
    ) -> None:
        if await self.users.username_exists(username, exclude_id=exclude_id):
            raise DuplicateUsernameError
        if await self.users.email_exists(email, exclude_id=exclude_id):
            raise DuplicateEmailError

    async def _audit(
        self,
        *,
        action: str,
        actor: User,
        target: User,
        details: dict[str, Any] | None = None,
    ) -> None:
        await self.audit.record(
            action=action,
            actor_id=actor.id,
            entity_type=ENTITY,
            entity_id=target.id,
            details=details or {},
        )

    async def _commit(self, *, conflict_on: str | None = None) -> None:
        """Commit, translating a race-condition unique violation into a 409."""
        try:
            await self.session.commit()
        except IntegrityError as exc:  # concurrent insert between check & write
            await self.session.rollback()
            logger.warning("Integrity error on user write: %s", exc.orig)
            if conflict_on == "username":
                raise DuplicateUsernameError from exc
            if conflict_on == "email":
                raise DuplicateEmailError from exc
            raise

    # ------------------------------------------------------------------
    # Create
    # ------------------------------------------------------------------
    async def create_student(self, *, payload: StudentCreate, actor: User) -> User:
        """Create a STUDENT account (role is never taken from the request)."""
        await self._ensure_unique(username=payload.username, email=str(payload.email))

        student = await self.users.create(
            username=payload.username,
            email=str(payload.email),
            password_hash=hash_password(payload.password),
            full_name=payload.full_name,
            role=UserRole.STUDENT.value,  # fixed server-side
            is_active=payload.is_active,
        )
        await self._audit(
            action="user.created",
            actor=actor,
            target=student,
            details={
                "username": student.username,
                "email": student.email,
                "role": student.role,
                "is_active": student.is_active,
            },
        )
        await self._commit(conflict_on="email")
        logger.info(
            "Admin %s created student %s (%s)", actor.id, student.id, student.email
        )
        return student

    # ------------------------------------------------------------------
    # Read
    # ------------------------------------------------------------------
    async def get_user(self, user_id: uuid.UUID) -> User:
        return await self._get_or_404(user_id)

    async def list_students(
        self, query: UserListQuery, *, include_admins: bool = False
    ) -> tuple[list[User], PaginationMeta]:
        """Paginated, searchable listing.

        By default only STUDENT accounts are returned; pass
        ``include_admins=True`` to list every user.
        """
        filters = {
            "role": None if include_admins else UserRole.STUDENT.value,
            "search": query.search,
            "is_active": query.is_active,
        }
        total = await self.users.count(**filters)
        items = await self.users.search(
            **filters, limit=query.limit, offset=query.offset
        )
        pages = (total + query.limit - 1) // query.limit if total else 0
        meta = PaginationMeta(
            page=query.page,
            limit=query.limit,
            total=total,
            pages=pages,
            has_next=query.page < pages,
            has_previous=query.page > 1,
        )
        return list(items), meta

    # ------------------------------------------------------------------
    # Update (PUT - full replacement of editable fields)
    # ------------------------------------------------------------------
    async def update_student(
        self, *, user_id: uuid.UUID, payload: StudentUpdate, actor: User
    ) -> User:
        student = await self._get_or_404(user_id)

        await self._ensure_unique(
            username=payload.username,
            email=str(payload.email),
            exclude_id=student.id,
        )

        changes = {
            field: {"from": getattr(student, field), "to": value}
            for field, value in (
                ("username", payload.username),
                ("email", str(payload.email)),
                ("full_name", payload.full_name),
            )
            if getattr(student, field) != value
        }

        await self.users.update_profile(
            student,
            username=payload.username,
            email=str(payload.email),
            full_name=payload.full_name,
        )
        await self._audit(
            action="user.updated",
            actor=actor,
            target=student,
            details={"changes": changes},
        )
        await self._commit(conflict_on="username")
        logger.info("Admin %s updated user %s", actor.id, student.id)
        return student

    # ------------------------------------------------------------------
    # Activate / deactivate
    # ------------------------------------------------------------------
    async def set_status(
        self, *, user_id: uuid.UUID, is_active: bool, actor: User
    ) -> User:
        student = await self._get_or_404(user_id)

        if not is_active and student.id == actor.id:
            raise SelfDeactivationError

        if student.is_active == is_active:
            # Idempotent: no write, no audit noise.
            return student

        await self.users.set_active(student, is_active)
        await self._audit(
            action="user.activated" if is_active else "user.deactivated",
            actor=actor,
            target=student,
            details={"is_active": is_active, "previous": not is_active},
        )
        await self._commit()
        logger.info(
            "Admin %s %s user %s",
            actor.id,
            "activated" if is_active else "deactivated",
            student.id,
        )
        return student
