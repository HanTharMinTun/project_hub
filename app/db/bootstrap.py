"""Bootstrap helpers for the first administrator.

There is **no public registration**, so a fresh deployment needs a way to create
the initial ADMIN.  ``create_first_admin`` is idempotent and driven entirely by
``FIRST_ADMIN_EMAIL`` / ``FIRST_ADMIN_PASSWORD`` from the environment: if either
is blank it does nothing.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import get_logger
from app.core.security import hash_password
from app.repositories.user import UserRepository

logger = get_logger(__name__)


async def create_first_admin(session: AsyncSession) -> None:
    """Create the initial ADMIN account if configured and not already present."""
    email = (settings.FIRST_ADMIN_EMAIL or "").strip().lower()
    password = settings.FIRST_ADMIN_PASSWORD or ""
    if not email or not password:
        return

    users = UserRepository(session)
    if await users.get_by_email(email) is not None:
        logger.info("First admin already exists (%s)", email)
        return

    username = email.split("@")[0][:50] or "admin"
    await users.create(
        username=username,
        email=email,
        password_hash=hash_password(password),
        full_name="Initial Administrator",
        role="ADMIN",
        is_active=True,
    )
    await session.commit()
    logger.warning("Created initial ADMIN account (%s) - change its password!", email)
