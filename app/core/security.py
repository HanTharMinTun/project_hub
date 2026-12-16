"""Password hashing (Argon2id) and JWT primitives.

Design decisions
----------------
* **Argon2id** is the only hashing algorithm used for new passwords.
* Hashes created by the earlier bcrypt implementation are still accepted
  (``ALLOW_LEGACY_BCRYPT``) and are transparently upgraded to Argon2id on the
  next successful login - see ``password_needs_rehash``.
* Every JWT carries ``sub``, ``type``, ``iat``, ``nbf``, ``exp``, ``jti``,
  ``iss`` and ``aud``.  Decoding verifies signature, algorithm, audience and
  issuer, and PyJWT enforces the ``exp`` claim.

This module holds **primitives only**; authentication orchestration lives in
:mod:`app.services.auth` and FastAPI dependencies in :mod:`app.api.deps`.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

import bcrypt
import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from app.core.config import settings

TokenType = Literal["access", "refresh"]


class TokenError(Exception):
    """Base class for JWT validation failures."""


class TokenExpiredError(TokenError):
    """The token's ``exp`` claim is in the past."""


class InvalidTokenError(TokenError):
    """Signature, audience, issuer, algorithm or claim set is invalid."""


# ----------------------------------------------------------------------
# Password hashing - Argon2id
# ----------------------------------------------------------------------
_ph = PasswordHasher(
    time_cost=settings.ARGON2_TIME_COST,
    memory_cost=settings.ARGON2_MEMORY_COST,
    parallelism=settings.ARGON2_PARALLELISM,
    hash_len=settings.ARGON2_HASH_LEN,
    salt_len=settings.ARGON2_SALT_LEN,
)

# bcrypt considers only the first 72 bytes.
_BCRYPT_MAX_BYTES = 72


def _bcrypt_bytes(password: str) -> bytes:
    raw = password.encode("utf-8")
    if len(raw) > _BCRYPT_MAX_BYTES:
        raw = raw[:_BCRYPT_MAX_BYTES].decode("utf-8", errors="ignore").encode("utf-8")
    return raw


def hash_password(plain_password: str) -> str:
    """Hash a plaintext password with Argon2id."""
    return _ph.hash(plain_password)


def _verify_legacy_bcrypt(plain_password: str, password_hash: str) -> bool:
    try:
        return bcrypt.checkpw(_bcrypt_bytes(plain_password), password_hash.encode())
    except (ValueError, TypeError):
        return False


def verify_password(plain_password: str, password_hash: str) -> bool:
    """Verify a password against an Argon2id (or legacy bcrypt) hash.

    Returns ``False`` for any malformed hash instead of raising, so callers can
    treat "invalid credentials" uniformly.
    """
    if password_hash.startswith("$argon2"):
        try:
            return _ph.verify(password_hash, plain_password)
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            return False

    if settings.ALLOW_LEGACY_BCRYPT and password_hash.startswith(
        ("$2a$", "$2b$", "$2y$")
    ):
        return _verify_legacy_bcrypt(plain_password, password_hash)

    return False


def password_needs_rehash(password_hash: str) -> bool:
    """``True`` when the stored hash should be upgraded to current Argon2 params."""
    if not password_hash.startswith("$argon2"):
        return settings.ALLOW_LEGACY_BCRYPT  # upgrade bcrypt -> argon2id
    try:
        return _ph.check_needs_rehash(password_hash)
    except InvalidHashError:
        return True


def verify_dummy_password(plain_password: str) -> None:
    """Burn comparable CPU time when the account does not exist.

    Prevents user enumeration through response timing.
    """
    try:
        _ph.verify(settings.AUTH_DUMMY_HASH, plain_password)
    except Exception:  # noqa: BLE001 - result is intentionally discarded
        pass


# ----------------------------------------------------------------------
# JWT
# ----------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class TokenPair:
    """A freshly issued access/refresh pair."""

    access_token: str
    refresh_token: str
    access_expires_at: datetime
    refresh_expires_at: datetime
    refresh_jti: str

    @property
    def expires_in(self) -> int:
        """Access-token lifetime in seconds (OAuth2 convention)."""
        remaining = self.access_expires_at - datetime.now(timezone.utc)
        return max(int(remaining.total_seconds()), 0)


def _encode(
    subject: str,
    token_type: TokenType,
    expires_delta: timedelta,
    jti: str,
    extra_claims: dict[str, Any] | None,
) -> tuple[str, datetime]:
    now = datetime.now(timezone.utc)
    expires_at = now + expires_delta
    payload: dict[str, Any] = {
        "sub": subject,
        "type": token_type,
        "iat": now,
        "nbf": now,
        "exp": expires_at,
        "jti": jti,
        "iss": settings.JWT_ISSUER,
        "aud": settings.JWT_AUDIENCE,
    }
    if extra_claims:
        payload.update(extra_claims)
    token = jwt.encode(
        payload, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM
    )
    return token, expires_at


def create_access_token(
    subject: str,
    extra_claims: dict[str, Any] | None = None,
    *,
    jti: str | None = None,
) -> str:
    """Create a signed access token."""
    token, _ = _encode(
        subject,
        "access",
        timedelta(minutes=settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES),
        jti or str(uuid.uuid4()),
        extra_claims,
    )
    return token


def create_token_pair(
    subject: str,
    extra_claims: dict[str, Any] | None = None,
) -> TokenPair:
    """Issue an access token together with a refresh token (own ``jti`` each)."""
    access_token, access_exp = _encode(
        subject,
        "access",
        timedelta(minutes=settings.JWT_ACCESS_TOKEN_EXPIRE_MINUTES),
        str(uuid.uuid4()),
        extra_claims,
    )
    refresh_jti = str(uuid.uuid4())
    refresh_token, refresh_exp = _encode(
        subject,
        "refresh",
        timedelta(days=settings.JWT_REFRESH_TOKEN_EXPIRE_DAYS),
        refresh_jti,
        extra_claims,
    )
    return TokenPair(
        access_token=access_token,
        refresh_token=refresh_token,
        access_expires_at=access_exp,
        refresh_expires_at=refresh_exp,
        refresh_jti=refresh_jti,
    )


def decode_token(token: str, *, expected_type: TokenType) -> dict[str, Any]:
    """Decode and fully validate a JWT.

    Raises :class:`TokenExpiredError` for an expired token and
    :class:`InvalidTokenError` for anything else (bad signature, wrong
    audience/issuer, wrong ``type``, missing claims).
    """
    try:
        payload = jwt.decode(
            token,
            settings.JWT_SECRET_KEY,
            algorithms=[settings.JWT_ALGORITHM],  # pinned: rejects "none"/other algs
            audience=settings.JWT_AUDIENCE,
            issuer=settings.JWT_ISSUER,
            options={"require": ["exp", "iat", "sub", "jti", "type"]},
        )
    except jwt.ExpiredSignatureError as exc:
        raise TokenExpiredError("Token has expired") from exc
    except jwt.PyJWTError as exc:
        raise InvalidTokenError("Invalid token") from exc

    if payload.get("type") != expected_type:
        raise InvalidTokenError(f"Expected a {expected_type} token")

    try:
        uuid.UUID(str(payload["sub"]))
    except (KeyError, ValueError) as exc:
        raise InvalidTokenError("Invalid token subject") from exc

    return payload
