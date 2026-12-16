"""Authentication schemas: login, token pair, current user."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import EmailStr, Field

from app.schemas.base import ORMSchema, SchemaBase


class LoginRequest(SchemaBase):
    """Credentials submitted to ``POST /auth/login``.

    ``email`` is the account identifier (the ``users.email`` column is UNIQUE).
    """

    email: EmailStr = Field(description="Account email address.")
    password: str = Field(
        min_length=1,
        max_length=256,
        description="Plaintext password (never logged or stored).",
    )


class RefreshRequest(SchemaBase):
    """Body of ``POST /auth/refresh``."""

    refresh_token: str = Field(min_length=10, description="A valid refresh token.")


class LogoutRequest(SchemaBase):
    """Body of ``POST /auth/logout``."""

    refresh_token: str = Field(min_length=10, description="The refresh token to revoke.")


class TokenResponse(SchemaBase):
    """OAuth2-style token payload returned by login/refresh."""

    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int = Field(description="Access-token lifetime in seconds.")


class UserPublic(ORMSchema):
    """Safe representation of a user - **never** includes ``password_hash``."""

    id: uuid.UUID
    username: str
    email: str
    full_name: str
    role: str
    is_active: bool
    created_at: datetime


class MessageResponse(SchemaBase):
    """Simple acknowledgement body."""

    detail: str
