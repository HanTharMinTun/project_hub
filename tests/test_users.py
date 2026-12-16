"""User-management API tests (admin-only endpoints).

Strategy: every test runs inside the isolated schema ``test_project_hub``
(created and dropped by ``tests/conftest.py``).  Each test creates its own
fixture users with ``@example.com`` addresses and deletes exactly those rows (and
their audit logs / refresh tokens) in teardown; production tables are never
touched.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests.testdb import build_engine
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.core.security import hash_password
from app.models import AuditLog, RefreshToken, User

ADMIN_PASSWORD = "Adm1n-Passw0rd!"
PREFIX = "umtest"


@pytest.fixture()
async def ctx() -> AsyncIterator[dict]:
    """Provision an ADMIN plus two pre-existing STUDENTs."""
    engine = build_engine(settings.database_url)
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    suffix = uuid.uuid4().hex[:6]

    async with factory() as session:
        # Clean leftovers from an interrupted run (isolated test schema only).
        stale = (
            select(User.id).where(User.username.like(f"{PREFIX}%"))
        ).scalar_subquery()
        await session.execute(delete(AuditLog).where(AuditLog.entity_id.in_(stale)))
        await session.execute(
            delete(RefreshToken).where(RefreshToken.user_id.in_(stale))
        )
        await session.execute(delete(User).where(User.username.like(f"{PREFIX}%")))
        await session.commit()

        admin = User(
            username=f"{PREFIX}_admin_{suffix}",
            email=f"{PREFIX}.admin.{suffix}@example.com",
            password_hash=hash_password(ADMIN_PASSWORD),
            full_name="Um Test Admin",
            role="ADMIN",
            is_active=True,
        )
        s1 = User(
            username=f"{PREFIX}_alice_{suffix}",
            email=f"{PREFIX}.alice.{suffix}@example.com",
            password_hash=hash_password("Alice-Pass1!"),
            full_name="Alice Anderson",
            role="STUDENT",
            is_active=True,
        )
        s2 = User(
            username=f"{PREFIX}_bob_{suffix}",
            email=f"{PREFIX}.bob.{suffix}@example.com",
            password_hash=hash_password("Bob-Pass123!"),
            full_name="Bob Brown",
            role="STUDENT",
            is_active=False,
        )
        session.add_all([admin, s1, s2])
        await session.commit()

        data = {
            "suffix": suffix,
            "admin": {"id": admin.id, "email": admin.email, "password": ADMIN_PASSWORD},
            "alice": {"id": s1.id, "email": s1.email, "username": s1.username},
            "bob": {"id": s2.id, "email": s2.email, "username": s2.username},
        }

    try:
        yield data
    finally:
        async with factory() as session:
            ids = (
                await session.execute(
                    select(User.id).where(User.username.like(f"{PREFIX}%"))
                )
            ).scalars().all()
            if ids:
                await session.execute(
                    delete(AuditLog).where(AuditLog.entity_id.in_(ids))
                )
                await session.execute(
                    delete(RefreshToken).where(RefreshToken.user_id.in_(ids))
                )
                await session.execute(delete(User).where(User.id.in_(ids)))
            await session.commit()
        await engine.dispose()


@pytest.fixture()
def admin_headers(client: TestClient, ctx: dict) -> dict[str, str]:
    response = client.post(
        "/api/v1/auth/login",
        json={"email": ctx["admin"]["email"], "password": ctx["admin"]["password"]},
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


def payload(suffix: str, **overrides) -> dict:
    base = {
        "username": f"{PREFIX}_new_{suffix}",
        "email": f"{PREFIX}.new.{suffix}@example.com",
        "password": "New-Student-1!",
        "full_name": "New Student",
    }
    base.update(overrides)
    return base


# ======================================================================
# CREATE
# ======================================================================
def test_admin_can_create_student(
    client: TestClient, ctx: dict, admin_headers: dict
) -> None:
    s = uuid.uuid4().hex[:6]
    response = client.post("/api/v1/users", json=payload(s), headers=admin_headers)
    assert response.status_code == 201, response.text

    body = response.json()
    assert body["role"] == "STUDENT"
    assert body["username"] == f"{PREFIX}_new_{s}"
    assert body["is_active"] is True
    assert "password_hash" not in body and "password" not in body


def test_created_student_can_log_in(
    client: TestClient, ctx: dict, admin_headers: dict
) -> None:
    s = uuid.uuid4().hex[:6]
    data = payload(s)
    assert (
        client.post("/api/v1/users", json=data, headers=admin_headers).status_code
        == 201
    )
    login = client.post(
        "/api/v1/auth/login",
        json={"email": data["email"], "password": data["password"]},
    )
    assert login.status_code == 200
    me = client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {login.json()['access_token']}"},
    )
    assert me.json()["role"] == "STUDENT"


def test_role_cannot_be_escalated_through_create_body(
    client: TestClient, ctx: dict, admin_headers: dict
) -> None:
    """``role`` is ignored: the account is always a STUDENT."""
    s = uuid.uuid4().hex[:6]
    data = payload(s)
    data["role"] = "ADMIN"
    response = client.post("/api/v1/users", json=data, headers=admin_headers)
    assert response.status_code == 201, response.text
    assert response.json()["role"] == "STUDENT"


def test_password_is_stored_hashed(
    client: TestClient, ctx: dict, admin_headers: dict
) -> None:
    import asyncio

    s = uuid.uuid4().hex[:6]
    data = payload(s)
    client.post("/api/v1/users", json=data, headers=admin_headers)

    async def _read() -> str:
        engine = build_engine(settings.database_url)
        try:
            async with async_sessionmaker(bind=engine)() as session:
                return (
                    await session.execute(
                        select(User.password_hash).where(User.email == data["email"])
                    )
                ).scalar_one()
        finally:
            await engine.dispose()

    stored = asyncio.run(_read())
    assert stored.startswith("$argon2id$")
    assert data["password"] not in stored


# ======================================================================
# DUPLICATES / VALIDATION
# ======================================================================
def test_duplicate_username_rejected(
    client: TestClient, ctx: dict, admin_headers: dict
) -> None:
    s = uuid.uuid4().hex[:6]
    data = payload(s, username=ctx["alice"]["username"])
    response = client.post("/api/v1/users", json=data, headers=admin_headers)
    assert response.status_code == 409
    assert response.json()["code"] == "duplicate_username"
    assert response.json()["details"]["field"] == "username"


def test_duplicate_email_rejected(client: TestClient, ctx: dict, admin_headers: dict) -> None:
    s = uuid.uuid4().hex[:6]
    data = payload(s, email=ctx["alice"]["email"])
    response = client.post("/api/v1/users", json=data, headers=admin_headers)
    assert response.status_code == 409
    assert response.json()["code"] == "duplicate_email"


def test_duplicate_check_is_case_insensitive(
    client: TestClient, ctx: dict, admin_headers: dict
) -> None:
    s = uuid.uuid4().hex[:6]
    data = payload(s, username=ctx["alice"]["username"].upper())
    response = client.post("/api/v1/users", json=data, headers=admin_headers)
    assert response.status_code == 409


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("email", "not-an-email"),
        ("password", "short"),
        ("username", "ab"),               # too short
        ("username", "bad name!"),        # invalid characters
        ("full_name", "   "),             # blank after strip
    ],
)
def test_invalid_payload_rejected(
    client: TestClient, ctx: dict, admin_headers: dict, field: str, value: str
) -> None:
    s = uuid.uuid4().hex[:6]
    response = client.post(
        "/api/v1/users", json=payload(s, **{field: value}), headers=admin_headers
    )
    assert response.status_code == 422


# ======================================================================
# LIST / SEARCH / PAGINATION
# ======================================================================
def test_list_returns_only_students(
    client: TestClient, ctx: dict, admin_headers: dict
) -> None:
    response = client.get("/api/v1/users", headers=admin_headers)
    assert response.status_code == 200, response.text

    body = response.json()
    assert {"items", "pagination"} <= body.keys()
    assert all(item["role"] == "STUDENT" for item in body["items"])
    assert body["pagination"]["total"] >= 2


def test_include_admins_flag(client: TestClient, ctx: dict, admin_headers: dict) -> None:
    response = client.get(
        "/api/v1/users", params={"include_admins": "true"}, headers=admin_headers
    )
    assert response.status_code == 200
    roles = {item["role"] for item in response.json()["items"]}
    assert "ADMIN" in roles


def test_search_by_username_email_and_name(
    client: TestClient, ctx: dict, admin_headers: dict
) -> None:
    by_name = client.get(
        "/api/v1/users", params={"search": "Alice Anders"}, headers=admin_headers
    ).json()
    assert any(i["id"] == str(ctx["alice"]["id"]) for i in by_name["items"])

    by_email = client.get(
        "/api/v1/users", params={"search": ctx["bob"]["email"]}, headers=admin_headers
    ).json()
    assert any(i["id"] == str(ctx["bob"]["id"]) for i in by_email["items"])

    by_username = client.get(
        "/api/v1/users",
        params={"search": ctx["alice"]["username"][-12:]},
        headers=admin_headers,
    ).json()
    assert any(i["id"] == str(ctx["alice"]["id"]) for i in by_username["items"])


def test_search_no_match_returns_empty(
    client: TestClient, ctx: dict, admin_headers: dict
) -> None:
    body = client.get(
        "/api/v1/users", params={"search": "zzz-no-such-user"}, headers=admin_headers
    ).json()
    assert body["items"] == []
    assert body["pagination"]["total"] == 0


def test_filter_by_status(client: TestClient, ctx: dict, admin_headers: dict) -> None:
    inactive = client.get(
        "/api/v1/users", params={"is_active": "false"}, headers=admin_headers
    ).json()
    assert all(item["is_active"] is False for item in inactive["items"])
    assert any(i["id"] == str(ctx["bob"]["id"]) for i in inactive["items"])


def test_pagination_metadata_and_slicing(
    client: TestClient, ctx: dict, admin_headers: dict
) -> None:
    page1 = client.get(
        "/api/v1/users", params={"page": 1, "limit": 1}, headers=admin_headers
    ).json()
    meta = page1["pagination"]

    assert len(page1["items"]) == 1
    assert meta["page"] == 1 and meta["limit"] == 1
    assert meta["total"] >= 2
    assert meta["pages"] == meta["total"]
    assert meta["has_next"] is True
    assert meta["has_previous"] is False

    page2 = client.get(
        "/api/v1/users", params={"page": 2, "limit": 1}, headers=admin_headers
    ).json()
    assert page2["pagination"]["has_previous"] is True
    assert page2["items"][0]["id"] != page1["items"][0]["id"]


def test_pagination_rejects_invalid_params(
    client: TestClient, ctx: dict, admin_headers: dict
) -> None:
    assert client.get(
        "/api/v1/users", params={"limit": 0}, headers=admin_headers
    ).status_code == 422
    assert client.get(
        "/api/v1/users", params={"limit": 101}, headers=admin_headers
    ).status_code == 422
    assert client.get(
        "/api/v1/users", params={"page": 0}, headers=admin_headers
    ).status_code == 422


# ======================================================================
# GET ONE
# ======================================================================
def test_get_single_profile(client: TestClient, ctx: dict, admin_headers: dict) -> None:
    response = client.get(
        f"/api/v1/users/{ctx['alice']['id']}", headers=admin_headers
    )
    assert response.status_code == 200
    body = response.json()
    assert body["id"] == str(ctx["alice"]["id"])
    assert body["email"] == ctx["alice"]["email"]
    assert "password_hash" not in body


def test_get_unknown_user_404(client: TestClient, ctx: dict, admin_headers: dict) -> None:
    response = client.get(f"/api/v1/users/{uuid.uuid4()}", headers=admin_headers)
    assert response.status_code == 404
    assert response.json()["code"] == "user_not_found"


def test_invalid_uuid_is_422(client: TestClient, ctx: dict, admin_headers: dict) -> None:
    assert client.get("/api/v1/users/not-a-uuid", headers=admin_headers).status_code == 422


# ======================================================================
# UPDATE (PUT)
# ======================================================================
def test_update_profile(client: TestClient, ctx: dict, admin_headers: dict) -> None:
    s = uuid.uuid4().hex[:6]
    response = client.put(
        f"/api/v1/users/{ctx['alice']['id']}",
        json={
            "username": f"{PREFIX}_alice_upd_{s}",
            "email": f"{PREFIX}.alice.upd.{s}@example.com",
            "full_name": "Alice Updated",
        },
        headers=admin_headers,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["full_name"] == "Alice Updated"
    assert body["email"] == f"{PREFIX}.alice.upd.{s}@example.com"
    assert body["role"] == "STUDENT"  # unchanged


def test_update_to_existing_email_conflicts(
    client: TestClient, ctx: dict, admin_headers: dict
) -> None:
    response = client.put(
        f"/api/v1/users/{ctx['alice']['id']}",
        json={
            "username": ctx["alice"]["username"],
            "email": ctx["bob"]["email"],
            "full_name": "Alice Anderson",
        },
        headers=admin_headers,
    )
    assert response.status_code == 409
    assert response.json()["code"] == "duplicate_email"


def test_update_keeping_own_email_is_allowed(
    client: TestClient, ctx: dict, admin_headers: dict
) -> None:
    response = client.put(
        f"/api/v1/users/{ctx['alice']['id']}",
        json={
            "username": ctx["alice"]["username"],
            "email": ctx["alice"]["email"],
            "full_name": "Alice Same Email",
        },
        headers=admin_headers,
    )
    assert response.status_code == 200, response.text


def test_update_unknown_user_404(
    client: TestClient, ctx: dict, admin_headers: dict
) -> None:
    response = client.put(
        f"/api/v1/users/{uuid.uuid4()}",
        json={"username": "ghost", "email": "ghost@example.com", "full_name": "G"},
        headers=admin_headers,
    )
    assert response.status_code == 404


def test_update_cannot_change_role_or_password(
    client: TestClient, ctx: dict, admin_headers: dict
) -> None:
    """Extra body fields are ignored - role/password are not editable here."""
    response = client.put(
        f"/api/v1/users/{ctx['alice']['id']}",
        json={
            "username": ctx["alice"]["username"],
            "email": ctx["alice"]["email"],
            "full_name": "Alice Anderson",
            "role": "ADMIN",
            "password": "hacked",
        },
        headers=admin_headers,
    )
    assert response.status_code == 200
    assert response.json()["role"] == "STUDENT"
    # The original password still works, so nothing was overwritten.
    login = client.post(
        "/api/v1/auth/login",
        json={"email": ctx["alice"]["email"], "password": "Alice-Pass1!"},
    )
    assert login.status_code == 200


# ======================================================================
# STATUS (PATCH)
# ======================================================================
def test_deactivate_and_reactivate(
    client: TestClient, ctx: dict, admin_headers: dict
) -> None:
    target = f"/api/v1/users/{ctx['alice']['id']}/status"

    off = client.patch(target, json={"is_active": False}, headers=admin_headers)
    assert off.status_code == 200
    assert off.json()["is_active"] is False

    # Deactivated accounts can no longer log in.
    blocked = client.post(
        "/api/v1/auth/login",
        json={"email": ctx["alice"]["email"], "password": "Alice-Pass1!"},
    )
    assert blocked.status_code == 401
    assert blocked.json()["code"] == "inactive_user"

    on = client.patch(target, json={"is_active": True}, headers=admin_headers)
    assert on.status_code == 200
    assert on.json()["is_active"] is True


def test_status_change_is_idempotent(
    client: TestClient, ctx: dict, admin_headers: dict
) -> None:
    target = f"/api/v1/users/{ctx['bob']['id']}/status"
    first = client.patch(target, json={"is_active": False}, headers=admin_headers)
    second = client.patch(target, json={"is_active": False}, headers=admin_headers)
    assert first.status_code == second.status_code == 200
    assert second.json()["is_active"] is False


def test_admin_cannot_deactivate_self(
    client: TestClient, ctx: dict, admin_headers: dict
) -> None:
    response = client.patch(
        f"/api/v1/users/{ctx['admin']['id']}/status",
        json={"is_active": False},
        headers=admin_headers,
    )
    assert response.status_code == 422
    assert response.json()["code"] == "self_deactivation_forbidden"


def test_status_unknown_user_404(
    client: TestClient, ctx: dict, admin_headers: dict
) -> None:
    response = client.patch(
        f"/api/v1/users/{uuid.uuid4()}/status",
        json={"is_active": False},
        headers=admin_headers,
    )
    assert response.status_code == 404


def test_status_requires_boolean(
    client: TestClient, ctx: dict, admin_headers: dict
) -> None:
    response = client.patch(
        f"/api/v1/users/{ctx['alice']['id']}/status",
        json={"is_active": "maybe"},
        headers=admin_headers,
    )
    assert response.status_code == 422


# ======================================================================
# AUTHORIZATION - students must not reach admin user management
# ======================================================================
@pytest.fixture()
def student_headers(client: TestClient, ctx: dict) -> dict[str, str]:
    response = client.post(
        "/api/v1/auth/login",
        json={"email": ctx["alice"]["email"], "password": "Alice-Pass1!"},
    )
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


@pytest.mark.parametrize(
    ("method", "path_template"),
    [
        ("post", "/api/v1/users"),
        ("get", "/api/v1/users"),
        ("get", "/api/v1/users/{id}"),
        ("put", "/api/v1/users/{id}"),
        ("patch", "/api/v1/users/{id}/status"),
    ],
)
def test_student_forbidden_on_every_endpoint(
    client: TestClient,
    ctx: dict,
    student_headers: dict,
    method: str,
    path_template: str,
) -> None:
    path = path_template.format(id=ctx["bob"]["id"])
    kwargs: dict = {"headers": student_headers}
    if method in {"post", "put"}:
        kwargs["json"] = {
            "username": "sneaky",
            "email": "sneaky@example.com",
            "password": "Sneaky-Pass1!",
            "full_name": "Sneaky",
        }
    elif method == "patch":
        kwargs["json"] = {"is_active": False}

    response = getattr(client, method)(path, **kwargs)
    assert response.status_code == 403, response.text
    assert response.json()["code"] == "admin_required"


@pytest.mark.parametrize("method", ["post", "get", "put", "patch"])
def test_anonymous_rejected(client: TestClient, method: str) -> None:
    path = "/api/v1/users"
    kwargs: dict = {}
    if method in {"put", "patch"}:
        path = f"/api/v1/users/{uuid.uuid4()}"
        kwargs["json"] = {"is_active": False}
        if method == "patch":
            path += "/status"
    response = getattr(client, method)(path, **kwargs)
    assert response.status_code == 401


# ======================================================================
# AUDIT LOGGING
# ======================================================================
def read_audit(entity_id: uuid.UUID) -> list[dict]:
    """Return audit rows for an entity, newest first."""
    import asyncio

    from sqlalchemy import desc

    async def _read() -> list[dict]:
        engine = build_engine(settings.database_url)
        try:
            async with async_sessionmaker(bind=engine)() as session:
                rows = (
                    await session.execute(
                        select(AuditLog)
                        .where(AuditLog.entity_id == entity_id)
                        .order_by(desc(AuditLog.created_at))
                    )
                ).scalars().all()
                return [
                    {
                        "action": r.action,
                        "entity_type": r.entity_type,
                        "actor_id": r.actor_id,
                        "details": r.details,
                    }
                    for r in rows
                ]
        finally:
            await engine.dispose()

    return asyncio.run(_read())


def test_create_writes_audit_log(
    client: TestClient, ctx: dict, admin_headers: dict
) -> None:
    s = uuid.uuid4().hex[:6]
    created = client.post(
        "/api/v1/users", json=payload(s), headers=admin_headers
    ).json()

    rows = read_audit(uuid.UUID(created["id"]))
    assert rows and rows[0]["action"] == "user.created"
    assert rows[0]["entity_type"] == "user"
    assert rows[0]["actor_id"] == ctx["admin"]["id"]
    assert rows[0]["details"]["email"] == created["email"]
    # The audit trail must never contain secrets.
    assert "password" not in str(rows[0]["details"]).lower()


def test_update_writes_audit_log_with_changes(
    client: TestClient, ctx: dict, admin_headers: dict
) -> None:
    client.put(
        f"/api/v1/users/{ctx['alice']['id']}",
        json={
            "username": ctx["alice"]["username"],
            "email": ctx["alice"]["email"],
            "full_name": "Alice Audited",
        },
        headers=admin_headers,
    )
    rows = read_audit(ctx["alice"]["id"])
    assert rows and rows[0]["action"] == "user.updated"
    assert rows[0]["details"]["changes"]["full_name"]["to"] == "Alice Audited"


def test_status_changes_write_audit_logs(
    client: TestClient, ctx: dict, admin_headers: dict
) -> None:
    target = f"/api/v1/users/{ctx['bob']['id']}/status"
    client.patch(target, json={"is_active": True}, headers=admin_headers)
    client.patch(target, json={"is_active": False}, headers=admin_headers)

    actions = [row["action"] for row in read_audit(ctx["bob"]["id"])]
    assert "user.activated" in actions
    assert "user.deactivated" in actions
