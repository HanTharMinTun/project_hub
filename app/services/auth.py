"""Authentication service: login, refresh rotation, logout.

Flow
----
``login``    validate credentials -> issue token pair -> persist refresh ``jti``
``refresh``  validate refresh JWT -> check DB record -> **rotate** (revoke old,
             issue new in the same ``family_id``)
``logout``   revoke the presented refresh token

Reuse detection: presenting a refresh token that was already rotated/revoked
indicates theft, so the entire rotation family is revoked.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import (
    InactiveUserError,
    InvalidCredentialsError,
    InvalidTokenError,
    TokenRevokedError,
)
from app.core.logging import get_logger
from app.core.security import (
    InvalidTokenError as InvalidJWTError,
    TokenExpiredError,
    TokenPair,
    create_token_pair,
    decode_token,
    hash_password,
    password_needs_rehash,
    verify_dummy_password,
    verify_password,
)
from app.models.user import User
from app.repositories.refresh_token import RefreshTokenRepository
from app.repositories.user import UserRepository

logger = get_logger(__name__)


class AuthService:
    """Stateless service; all state lives in the database."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.users = UserRepository(session)
        self.refresh_tokens = RefreshTokenRepository(session)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _claims(user: User) -> dict[str, str]:
        """Non-sensitive claims embedded in the tokens."""
        return {"role": user.role, "email": user.email}

    async def _issue(
        self,
        user: User,
        *,
        family_id: uuid.UUID | None = None,
        user_agent: str | None = None,
        ip_address: str | None = None,
    ) -> tuple[TokenPair, uuid.UUID]:
        pair = create_token_pair(str(user.id), self._claims(user))
        record = await self.refresh_tokens.create(
            user_id=user.id,
            jti=pair.refresh_jti,
            expires_at=pair.refresh_expires_at,
            family_id=family_id,
            user_agent=user_agent,
            ip_address=ip_address,
        )
        return pair, record.family_id

    # ------------------------------------------------------------------
    # Login
    # ------------------------------------------------------------------
    async def authenticate(self, email: str, password: str) -> User:
        """Return the user for valid credentials or raise.

        Errors are deliberately uniform (``InvalidCredentialsError``) for both
        unknown email and wrong password, and the unknown-email path performs a
        dummy Argon2 verification to avoid timing-based user enumeration.
        """
        user = await self.users.get_by_login(email)

        if user is None:
            verify_dummy_password(password)
            logger.info("Login failed: unknown email")
            raise InvalidCredentialsError

        if not verify_password(password, user.password_hash):
            logger.info("Login failed: bad password for user_id=%s", user.id)
            raise InvalidCredentialsError

        # Correct password: upgrade a legacy bcrypt hash to Argon2id.
        if password_needs_rehash(user.password_hash):
            await self.users.set_password_hash(user, hash_password(password))
            logger.info("Password hash upgraded to Argon2id for user_id=%s", user.id)

        # Credential check passed; a disabled account still cannot sign in.
        if not user.is_active:
            logger.warning("Login refused for inactive user_id=%s", user.id)
            raise InactiveUserError

        return user

    async def login(
        self,
        email: str,
        password: str,
        *,
        user_agent: str | None = None,
        ip_address: str | None = None,
    ) -> tuple[TokenPair, User]:
        user = await self.authenticate(email, password)
        pair, _ = await self._issue(
            user, user_agent=user_agent, ip_address=ip_address
        )
        await self.session.commit()
        logger.info("User logged in: user_id=%s", user.id)
        return pair, user

    # ------------------------------------------------------------------
    # Refresh (with rotation + reuse detection)
    # ------------------------------------------------------------------
    async def refresh(
        self,
        refresh_token: str,
        *,
        user_agent: str | None = None,
        ip_address: str | None = None,
    ) -> tuple[TokenPair, User]:
        try:
            payload = decode_token(refresh_token, expected_type="refresh")
        except TokenExpiredError as exc:
            logger.info("Refresh rejected: expired token")
            raise InvalidTokenError("Refresh token has expired") from exc
        except InvalidJWTError as exc:
            logger.warning("Refresh rejected: invalid token")
            raise InvalidTokenError from exc

        jti = str(payload["jti"])
        record = await self.refresh_tokens.get_by_jti(jti)

        # Unknown jti (never issued or pruned) -> reject.
        if record is None:
            logger.warning("Refresh rejected: unknown jti")
            raise InvalidTokenError

        # Already rotated or revoked -> probable reuse: kill the whole family.
        if record.revoked_at is not None:
            revoked = await self.refresh_tokens.revoke_family(
                record.family_id, reason="reuse_detected"
            )
            await self.session.commit()
            logger.error(
                "Refresh token reuse detected for user_id=%s; revoked %s token(s)",
                record.user_id,
                revoked,
            )
            raise TokenRevokedError

        if record.expires_at <= datetime.now(timezone.utc):
            await self.refresh_tokens.revoke(record, reason="expired")
            await self.session.commit()
            raise InvalidTokenError("Refresh token has expired")

        user = await self.users.get(record.user_id)
        if user is None:
            await self.refresh_tokens.revoke(record, reason="user_missing")
            await self.session.commit()
            raise InvalidTokenError

        if not user.is_active:
            await self.refresh_tokens.revoke_all_for_user(
                user.id, reason="inactive_user"
            )
            await self.session.commit()
            raise InactiveUserError

        # --- Rotation -------------------------------------------------
        pair, _ = await self._issue(
            user,
            family_id=record.family_id,
            user_agent=user_agent,
            ip_address=ip_address,
        )
        await self.refresh_tokens.revoke(
            record, reason="rotated", replaced_by_jti=pair.refresh_jti
        )
        await self.session.commit()
        logger.info("Refresh token rotated for user_id=%s", user.id)
        return pair, user

    # ------------------------------------------------------------------
    # Logout (revocation)
    # ------------------------------------------------------------------
    async def logout(self, refresh_token: str) -> None:
        """Revoke the presented refresh token.

        Idempotent: an already-invalid token still results in success so the
        endpoint never leaks whether a token existed.
        """
        try:
            payload = decode_token(refresh_token, expected_type="refresh")
        except (TokenExpiredError, InvalidJWTError):
            logger.info("Logout: ignored invalid/expired refresh token")
            return

        record = await self.refresh_tokens.get_by_jti(str(payload["jti"]))
        if record is not None and record.revoked_at is None:
            await self.refresh_tokens.revoke(record, reason="logout")
            await self.session.commit()
            logger.info("Refresh token revoked (logout) for user_id=%s", record.user_id)

    # ------------------------------------------------------------------
    # Lookups used by dependencies
    # ------------------------------------------------------------------
    async def get_active_user(self, user_id: uuid.UUID) -> User:
        """Load a user for an authenticated request.

        Access tokens are checked against live account state on every request,
        so deactivation takes effect immediately (not only at token expiry).
        """
        user = await self.users.get(user_id)
        if user is None:
            raise InvalidTokenError("User no longer exists")
        if not user.is_active:
            raise InactiveUserError
        return user
