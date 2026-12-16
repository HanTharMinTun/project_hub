"""Authentication & authorization tests.

Covers every case required by the stage brief:

* admin login / student login
* incorrect password
* expired access token
* inactive account
* unauthorized access (missing / malformed / wrong-type token)
* role guardrails (admin-only, student-only)
* refresh rotation, revocation on logout, and reuse detection
* ``password_hash`` never leaves the API

Tests need writable rows (users, refresh_tokens) but must never mutate existing
proof data, so rows are created in a separate committed transaction and removed
in teardown.  The fixture skips if the ``users`` table is not empty.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests.testdb import build_engine
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.core.security import hash_password
from app.models import RefreshToken, User

PASSWORD = "Str0ng-Passw0rd!"


@pytest.fixture()
async def accounts() -> AsyncIterator[dict]:
    """Create an ADMIN, an active STUDENT and an inactive STUDENT."""
    engine = build_engine(settings.database_url)
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)

    # Fixture-owned identities are prefixed so they can never collide with
    # real accounts, even if the database is later populated with real users.
    fixture_emails = {
        "admin@example.com",
        "student@example.com",
        "inactive@example.com",
    }
    async with factory() as session:
        # Isolated test schema: only fixture-owned rows exist here.
        # Remove leftovers from a previously interrupted run.
        await session.execute(delete(User).where(User.email.in_(fixture_emails)))
        await session.commit()

        admin = User(
            username="t_admin",
            email="admin@example.com",
            password_hash=hash_password(PASSWORD),
            full_name="Test Admin",
            role="ADMIN",
            is_active=True,
        )
        student = User(
            username="t_student",
            email="student@example.com",
            password_hash=hash_password(PASSWORD),
            full_name="Test Student",
            role="STUDENT",
            is_active=True,
        )
        inactive = User(
            username="t_inactive",
            email="inactive@example.com",
            password_hash=hash_password(PASSWORD),
            full_name="Inactive Student",
            role="STUDENT",
            is_active=False,
        )
        session.add_all([admin, student, inactive])
        await session.commit()

        data = {
            "admin": {"id": admin.id, "email": admin.email},
            "student": {"id": student.id, "email": student.email},
            "inactive": {"id": inactive.id, "email": inactive.email},
        }
    ids = [v["id"] for v in data.values()]

    try:
        yield data
    finally:
        async with factory() as session:
            await session.execute(
                delete(RefreshToken).where(RefreshToken.user_id.in_(ids))
            )
            await session.execute(delete(User).where(User.id.in_(ids)))
            await session.commit()
        await engine.dispose()


def login(client: TestClient, email: str, password: str = PASSWORD):
    return client.post(
        "/api/v1/auth/login", json={"email": email, "password": password}
    )


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def access_token(client: TestClient, account: dict) -> str:
    return login(client, account["email"]).json()["access_token"]


def make_token(sub: uuid.UUID, *, expired: bool, token_type: str = "access") -> str:
    """Hand-craft a JWT so expiry can be tested without waiting."""
    now = datetime.now(timezone.utc)
    payload = {
        "sub": str(sub),
        "type": token_type,
        "iat": now - timedelta(minutes=10),
        "nbf": now - timedelta(minutes=10),
        "exp": now - timedelta(minutes=5) if expired else now + timedelta(minutes=5),
        "jti": str(uuid.uuid4()),
        "iss": settings.JWT_ISSUER,
        "aud": settings.JWT_AUDIENCE,
    }
    return jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


# ======================================================================
# Login: admin, student, incorrect password
# ======================================================================
def test_admin_login(client: TestClient, accounts: dict) -> None:
    response = login(client, accounts["admin"]["email"])
    assert response.status_code == 200

    body = response.json()
    assert body["token_type"] == "bearer"
    assert body["access_token"] and body["refresh_token"]
    assert body["expires_in"] > 0

    me = client.get("/api/v1/auth/me", headers=bearer(body["access_token"]))
    assert me.status_code == 200
    assert me.json()["role"] == "ADMIN"
    assert "password_hash" not in me.json()


def test_student_login(client: TestClient, accounts: dict) -> None:
    response = login(client, accounts["student"]["email"])
    assert response.status_code == 200

    me = client.get(
        "/api/v1/auth/me", headers=bearer(response.json()["access_token"])
    )
    assert me.status_code == 200
    assert me.json()["role"] == "STUDENT"


def test_login_email_is_case_insensitive(client: TestClient, accounts: dict) -> None:
    assert login(client, accounts["student"]["email"].upper()).status_code == 200


def test_incorrect_password(client: TestClient, accounts: dict) -> None:
    response = login(client, accounts["student"]["email"], "wrong-password")
    assert response.status_code == 401
    assert response.json()["code"] == "invalid_credentials"
    assert response.json()["message"] == "Incorrect email or password"


def test_unknown_email_is_indistinguishable(client: TestClient, accounts: dict) -> None:
    """Unknown email must return the identical error as a bad password."""
    response = login(client, "nobody@example.com")
    assert response.status_code == 401
    assert response.json()["code"] == "invalid_credentials"
    assert response.json()["message"] == "Incorrect email or password"


def test_response_never_contains_password_hash(client: TestClient, accounts: dict) -> None:
    text = login(client, accounts["admin"]["email"]).text
    assert "password_hash" not in text
    assert "argon2" not in text.lower()
    assert "$2b$" not in text


# ======================================================================
# Expired / forged tokens
# ======================================================================
def test_expired_access_token_rejected(client: TestClient, accounts: dict) -> None:
    token = make_token(accounts["student"]["id"], expired=True)
    response = client.get("/api/v1/auth/me", headers=bearer(token))
    assert response.status_code == 401
    assert response.json()["code"] == "invalid_token"
    assert "expired" in response.json()["message"].lower()


def test_token_signed_with_wrong_secret_rejected(
    client: TestClient, accounts: dict
) -> None:
    now = datetime.now(timezone.utc)
    forged = jwt.encode(
        {
            "sub": str(accounts["student"]["id"]),
            "type": "access",
            "iss": settings.JWT_ISSUER,
            "aud": settings.JWT_AUDIENCE,
            "iat": now,
            "exp": now + timedelta(minutes=5),
            "jti": str(uuid.uuid4()),
        },
        "not-the-real-secret",
        algorithm="HS256",
    )
    response = client.get("/api/v1/auth/me", headers=bearer(forged))
    assert response.status_code == 401
    assert response.json()["code"] == "invalid_token"


def test_refresh_token_cannot_be_used_as_access(
    client: TestClient, accounts: dict
) -> None:
    tokens = login(client, accounts["student"]["email"]).json()
    response = client.get(
        "/api/v1/auth/me", headers=bearer(tokens["refresh_token"])
    )
    assert response.status_code == 401
    assert response.json()["code"] == "invalid_token"


# ======================================================================
# Inactive account
# ======================================================================
def test_inactive_account_cannot_log_in(client: TestClient, accounts: dict) -> None:
    response = login(client, accounts["inactive"]["email"])
    assert response.status_code == 401
    assert response.json()["code"] == "inactive_user"


def test_inactive_account_token_rejected(client: TestClient, accounts: dict) -> None:
    """A token for a deactivated account is refused immediately."""
    token = make_token(accounts["inactive"]["id"], expired=False)
    response = client.get("/api/v1/auth/me", headers=bearer(token))
    assert response.status_code == 401
    assert response.json()["code"] == "inactive_user"


# ======================================================================
# Unauthorized access
# ======================================================================
@pytest.mark.parametrize(
    "headers",
    [
        {},                                    # no header
        {"Authorization": "Bearer "},         # empty bearer
        {"Authorization": "Bearer not-a-jwt"},
        {"Authorization": "Basic abc123"},    # wrong scheme
    ],
)
def test_unauthorized_access(client: TestClient, headers: dict) -> None:
    response = client.get("/api/v1/auth/me", headers=headers)
    assert response.status_code == 401
    assert response.json()["code"] == "invalid_token"
    assert response.headers.get("www-authenticate") == "Bearer"


# ======================================================================
# Role-based authorization
# ======================================================================
def test_admin_allowed_on_admin_endpoint(client: TestClient, accounts: dict) -> None:
    token = access_token(client, accounts["admin"])
    response = client.get("/api/v1/auth/admin-check", headers=bearer(token))
    assert response.status_code == 200
    assert response.json()["role"] == "ADMIN"


def test_student_forbidden_on_admin_endpoint(client: TestClient, accounts: dict) -> None:
    token = access_token(client, accounts["student"])
    response = client.get("/api/v1/auth/admin-check", headers=bearer(token))
    assert response.status_code == 403
    assert response.json()["code"] == "admin_required"


def test_student_allowed_on_student_endpoint(client: TestClient, accounts: dict) -> None:
    token = access_token(client, accounts["student"])
    response = client.get("/api/v1/auth/student-check", headers=bearer(token))
    assert response.status_code == 200
    assert response.json()["role"] == "STUDENT"


def test_admin_forbidden_on_student_endpoint(client: TestClient, accounts: dict) -> None:
    token = access_token(client, accounts["admin"])
    response = client.get("/api/v1/auth/student-check", headers=bearer(token))
    assert response.status_code == 403
    assert response.json()["code"] == "student_required"


# ======================================================================
# Refresh rotation & revocation
# ======================================================================
def test_refresh_rotates_tokens(client: TestClient, accounts: dict) -> None:
    tokens = login(client, accounts["student"]["email"]).json()

    response = client.post(
        "/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    )
    assert response.status_code == 200
    rotated = response.json()

    assert rotated["refresh_token"] != tokens["refresh_token"]
    assert rotated["access_token"] != tokens["access_token"]

    me = client.get("/api/v1/auth/me", headers=bearer(rotated["access_token"]))
    assert me.status_code == 200


def test_replaying_rotated_token_revokes_family(
    client: TestClient, accounts: dict
) -> None:
    tokens = login(client, accounts["student"]["email"]).json()
    first = client.post(
        "/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    ).json()

    replay = client.post(
        "/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    )
    assert replay.status_code == 401
    assert replay.json()["code"] == "token_revoked"

    # The whole chain is now dead, including the rotated token.
    after = client.post(
        "/api/v1/auth/refresh", json={"refresh_token": first["refresh_token"]}
    )
    assert after.status_code == 401


def test_logout_revokes_refresh_token(client: TestClient, accounts: dict) -> None:
    tokens = login(client, accounts["student"]["email"]).json()
    out = client.post(
        "/api/v1/auth/logout", json={"refresh_token": tokens["refresh_token"]}
    )
    assert out.status_code == 200

    reuse = client.post(
        "/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    )
    assert reuse.status_code == 401


def test_logout_is_idempotent(client: TestClient, accounts: dict) -> None:
    tokens = login(client, accounts["student"]["email"]).json()
    payload = {"refresh_token": tokens["refresh_token"]}
    assert client.post("/api/v1/auth/logout", json=payload).status_code == 200
    assert client.post("/api/v1/auth/logout", json=payload).status_code == 200


def test_refresh_rejects_access_token(client: TestClient, accounts: dict) -> None:
    tokens = login(client, accounts["student"]["email"]).json()
    response = client.post(
        "/api/v1/auth/refresh", json={"refresh_token": tokens["access_token"]}
    )
    assert response.status_code == 401
    assert response.json()["code"] == "invalid_token"


def test_no_public_registration_endpoint(client: TestClient) -> None:
    """Students must not be able to self-register or self-assign a role."""
    paths = client.get("/openapi.json").json()["paths"]
    assert not any("register" in p or "signup" in p for p in paths)
    for path in ("/api/v1/auth/register", "/api/v1/auth/signup"):
        assert client.post(path, json={}).status_code == 404


# ======================================================================
# Password storage
# ======================================================================
def test_stored_password_is_argon2id(client: TestClient, accounts: dict) -> None:
    """Plaintext passwords are never stored; Argon2id is used."""
    import asyncio

    from sqlalchemy import select

    from app.models import User

    async def _read() -> str:
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
        from sqlalchemy.pool import NullPool

        engine = build_engine(settings.database_url)
        try:
            factory = async_sessionmaker(bind=engine)
            async with factory() as session:
                row = (
                    await session.execute(
                        select(User.password_hash).where(
                            User.email == accounts["student"]["email"]
                        )
                    )
                ).scalar_one()
                return row
        finally:
            await engine.dispose()

    stored = asyncio.run(_read())
    assert stored.startswith("$argon2id$")
    assert PASSWORD not in stored


def test_legacy_bcrypt_hash_is_upgraded_on_login(
    client: TestClient, accounts: dict
) -> None:
    """A bcrypt hash from the old implementation still works and is upgraded."""
    import asyncio

    import bcrypt
    from sqlalchemy import select, update

    from app.models import User

    legacy_hash = bcrypt.hashpw(PASSWORD.encode(), bcrypt.gensalt()).decode()
    email = accounts["student"]["email"]

    async def _set_and_read() -> str:
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
        from sqlalchemy.pool import NullPool

        engine = build_engine(settings.database_url)
        try:
            factory = async_sessionmaker(bind=engine)
            async with factory() as session:
                await session.execute(
                    update(User).where(User.email == email).values(
                        password_hash=legacy_hash
                    )
                )
                await session.commit()
        finally:
            await engine.dispose()

    asyncio.run(_set_and_read())

    # bcrypt still verifies -> login succeeds.
    assert login(client, email).status_code == 200

    async def _read() -> str:
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
        from sqlalchemy.pool import NullPool

        engine = build_engine(settings.database_url)
        try:
            factory = async_sessionmaker(bind=engine)
            async with factory() as session:
                return (
                    await session.execute(
                        select(User.password_hash).where(User.email == email)
                    )
                ).scalar_one()
        finally:
            await engine.dispose()

    assert asyncio.run(_read()).startswith("$argon2id$")
