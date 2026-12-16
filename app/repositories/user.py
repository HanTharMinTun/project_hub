"""Repository for the ``users`` table.

All SQL lives here; the service layer only expresses intent (create, search,
update status, ...) and enforces business rules.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from sqlalchemy import func, or_, select

from app.models.enums import UserRole
from app.models.user import User
from app.repositories.base import BaseRepository


class UserRepository(BaseRepository[User]):
    model = User

    # ------------------------------------------------------------------
    # Lookups
    # ------------------------------------------------------------------
    async def get_by_username(self, username: str) -> User | None:
        result = await self.session.execute(
            select(User).where(func.lower(User.username) == username.lower())
        )
        return result.scalar_one_or_none()

    async def get_by_email(self, email: str) -> User | None:
        result = await self.session.execute(
            select(User).where(func.lower(User.email) == email.lower())
        )
        return result.scalar_one_or_none()

    async def get_by_login(self, login: str) -> User | None:
        """Look a user up by **email** (used as the login identifier)."""
        return await self.get_by_email(login.lower())

    async def list_by_role(self, role: str) -> list[User]:
        result = await self.session.execute(
            select(User).where(User.role == role).order_by(User.created_at.desc())
        )
        return list(result.scalars().all())

    # ------------------------------------------------------------------
    # Duplicate detection
    # ------------------------------------------------------------------
    async def username_exists(
        self, username: str, *, exclude_id: uuid.UUID | None = None
    ) -> bool:
        stmt = select(User.id).where(func.lower(User.username) == username.lower())
        if exclude_id is not None:
            stmt = stmt.where(User.id != exclude_id)
        return (await self.session.execute(stmt.limit(1))).first() is not None

    async def email_exists(
        self, email: str, *, exclude_id: uuid.UUID | None = None
    ) -> bool:
        stmt = select(User.id).where(func.lower(User.email) == email.lower())
        if exclude_id is not None:
            stmt = stmt.where(User.id != exclude_id)
        return (await self.session.execute(stmt.limit(1))).first() is not None

    # ------------------------------------------------------------------
    # Search + pagination
    # ------------------------------------------------------------------
    def _build_filters(
        self,
        *,
        role: str | None,
        search: str | None,
        is_active: bool | None,
    ) -> list:
        clauses = []
        if role is not None:
            clauses.append(User.role == role)
        if is_active is not None:
            clauses.append(User.is_active.is_(is_active))
        if search:
            pattern = f"%{search.strip().lower()}%"
            clauses.append(
                or_(
                    func.lower(User.username).like(pattern),
                    func.lower(User.email).like(pattern),
                    func.lower(User.full_name).like(pattern),
                )
            )
        return clauses

    async def search(
        self,
        *,
        role: str | None = None,
        search: str | None = None,
        is_active: bool | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> Sequence[User]:
        """Filtered, ordered and paginated listing (newest first)."""
        stmt = select(User)
        for clause in self._build_filters(
            role=role, search=search, is_active=is_active
        ):
            stmt = stmt.where(clause)
        stmt = (
            stmt.order_by(User.created_at.desc(), User.id).limit(limit).offset(offset)
        )
        result = await self.session.execute(stmt)
        return result.scalars().all()

    async def count(
        self,
        *,
        role: str | None = None,
        search: str | None = None,
        is_active: bool | None = None,
    ) -> int:
        """Total rows matching the same filters (used for pagination)."""
        stmt = select(func.count()).select_from(User)
        for clause in self._build_filters(
            role=role, search=search, is_active=is_active
        ):
            stmt = stmt.where(clause)
        return int((await self.session.execute(stmt)).scalar_one())

    # ------------------------------------------------------------------
    # Writes
    # ------------------------------------------------------------------
    async def set_password_hash(self, user: User, password_hash: str) -> User:
        """Replace the stored Argon2id hash (never settable by the student)."""
        user.password_hash = password_hash
        await self.session.flush()
        return user

    async def update_profile(
        self,
        user: User,
        *,
        username: str,
        email: str,
        full_name: str,
    ) -> User:
        """Update admin-editable profile fields (never ``role``/``password``)."""
        user.username = username
        user.email = email.lower()
        user.full_name = full_name
        await self.session.flush()
        return user

    async def set_active(self, user: User, is_active: bool) -> User:
        """Activate or deactivate an account."""
        user.is_active = is_active
        await self.session.flush()
        return user

    async def create(
        self,
        *,
        username: str,
        email: str,
        password_hash: str,
        full_name: str,
        role: str = UserRole.STUDENT.value,
        is_active: bool = True,
    ) -> User:
        """Create a user.  Only reached through the admin-only service."""
        user = User(
            username=username,
            email=email.lower(),
            password_hash=password_hash,
            full_name=full_name,
            role=role,
            is_active=is_active,
        )
        return await self.add(user)
