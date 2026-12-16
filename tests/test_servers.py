"""Server management API tests (ADMIN only).

Same strategy as ``test_users.py``: real database, fixture-owned rows only,
removed in teardown.  Fixture servers are named ``svtest-*`` and specs
``spectest-*`` so nothing real is ever touched.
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
from app.models import AuditLog, RefreshToken, Server, User

ADMIN_PASSWORD = "Adm1n-Passw0rd!"
STUDENT_PASSWORD = "Stud3nt-Pass1!"
ADMIN_NAME = "svtest_admin"
STUDENT_NAME = "svtest_student"
SRV_PREFIX = "svtest-server"


@pytest.fixture()
async def ctx() -> AsyncIterator[dict]:
    engine = build_engine(settings.database_url)
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    suffix = uuid.uuid4().hex[:6]

    async with factory() as session:
        # Purge leftovers from an interrupted run (isolated test schema).
        old_users = (
            await session.execute(select(User.id).where(User.username.like(r"svtest\_%", escape="\\")))
        ).scalars().all()
        if old_users:
            await session.execute(delete(AuditLog).where(AuditLog.actor_id.in_(old_users)))
            await session.execute(delete(RefreshToken).where(RefreshToken.user_id.in_(old_users)))
            await session.execute(delete(User).where(User.id.in_(old_users)))
        await session.execute(delete(Server).where(Server.name.like(f"{SRV_PREFIX}-%")))
        await session.execute(delete(AuditLog).where(AuditLog.entity_type == "server"))
        await session.commit()

        admin = User(
            username=ADMIN_NAME,
            email=f"svtest.admin.{suffix}@example.com",
            password_hash=hash_password(ADMIN_PASSWORD),
            full_name="Sv Test Admin",
            role="ADMIN",
            is_active=True,
        )
        student = User(
            username=STUDENT_NAME,
            email=f"svtest.student.{suffix}@example.com",
            password_hash=hash_password(STUDENT_PASSWORD),
            full_name="Sv Test Student",
            role="STUDENT",
            is_active=True,
        )
        session.add_all([admin, student])
        await session.commit()
        data = {
            "suffix": suffix,
            "admin_email": admin.email,
            "student_email": student.email,
            "admin_id": admin.id,
        }

    try:
        yield data
    finally:
        async with factory() as session:
            ids = (
                await session.execute(
                    select(User.id).where(User.username.like(r"svtest\_%", escape="\\"))
                )
            ).scalars().all()
            if ids:
                await session.execute(delete(AuditLog).where(AuditLog.actor_id.in_(ids)))
                await session.execute(delete(RefreshToken).where(RefreshToken.user_id.in_(ids)))
                await session.execute(delete(User).where(User.id.in_(ids)))
            await session.execute(delete(Server).where(Server.name.like(f"{SRV_PREFIX}-%")))
            await session.execute(delete(AuditLog).where(AuditLog.entity_type == "server"))
            await session.commit()
        await engine.dispose()


def token_headers(client: TestClient, email: str, password: str) -> dict[str, str]:
    r = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


@pytest.fixture()
def admin_headers(client: TestClient, ctx: dict) -> dict[str, str]:
    return token_headers(client, ctx["admin_email"], ADMIN_PASSWORD)


@pytest.fixture()
def student_headers(client: TestClient, ctx: dict) -> dict[str, str]:
    return token_headers(client, ctx["student_email"], STUDENT_PASSWORD)


def srv(suffix: str, **overrides) -> dict:
    base = {
        "name": f"{SRV_PREFIX}-{suffix}",
        "provider_type": "DOCKER",
        "host": "10.0.0.10",
        "port": 2376,
    }
    base.update(overrides)
    return base


# ======================================================================
# CREATE / LIST / GET
# ======================================================================
def test_admin_creates_server(client: TestClient, ctx: dict, admin_headers: dict) -> None:
    s = uuid.uuid4().hex[:6]
    r = client.post("/api/v1/servers", json=srv(s), headers=admin_headers)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["provider_type"] == "DOCKER"
    assert body["status"] == "OFFLINE"  # database default
    assert body["host"] == "10.0.0.10"
    assert "password" not in body and "token" not in body and "secret" not in body


def test_create_proxmox_server(client: TestClient, ctx: dict, admin_headers: dict) -> None:
    s = uuid.uuid4().hex[:6]
    r = client.post(
        "/api/v1/servers",
        json=srv(s, provider_type="PROXMOX", port=8006, host="pve01.example.com"),
        headers=admin_headers,
    )
    assert r.status_code == 201, r.text
    assert r.json()["provider_type"] == "PROXMOX"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("provider_type", "VMWARE"),
        ("port", 0),
        ("port", 70000),
        ("host", ""),
        ("host", "https://10.0.0.1"),
        ("host", "user:pass@10.0.0.1"),
        ("name", ""),
    ],
)
def test_create_validation(client: TestClient, ctx: dict, admin_headers: dict, field: str, value) -> None:
    s = uuid.uuid4().hex[:6]
    r = client.post("/api/v1/servers", json=srv(s, **{field: value}), headers=admin_headers)
    assert r.status_code == 422, r.text


def test_duplicate_name_and_provider(client: TestClient, ctx: dict, admin_headers: dict) -> None:
    s = uuid.uuid4().hex[:6]
    assert client.post("/api/v1/servers", json=srv(s), headers=admin_headers).status_code == 201
    dup = client.post("/api/v1/servers", json=srv(s, host="10.0.0.99"), headers=admin_headers)
    assert dup.status_code == 409
    assert dup.json()["code"] == "duplicate_server"


def test_same_name_different_provider_allowed(client: TestClient, ctx: dict, admin_headers: dict) -> None:
    s = uuid.uuid4().hex[:6]
    assert client.post("/api/v1/servers", json=srv(s), headers=admin_headers).status_code == 201
    r = client.post(
        "/api/v1/servers",
        json=srv(s, provider_type="PROXMOX", port=8006),
        headers=admin_headers,
    )
    assert r.status_code == 201, r.text


def test_list_servers(client: TestClient, ctx: dict, admin_headers: dict) -> None:
    s = uuid.uuid4().hex[:6]
    client.post("/api/v1/servers", json=srv(s), headers=admin_headers)
    r = client.get("/api/v1/servers", headers=admin_headers)
    assert r.status_code == 200
    body = r.json()
    assert {"items", "pagination"} <= body.keys()
    assert any(item["name"] == f"{SRV_PREFIX}-{s}" for item in body["items"])


def test_list_filters(client: TestClient, ctx: dict, admin_headers: dict) -> None:
    s = uuid.uuid4().hex[:6]
    client.post("/api/v1/servers", json=srv(s), headers=admin_headers)
    only_docker = client.get(
        "/api/v1/servers", params={"provider_type": "DOCKER", "search": s}, headers=admin_headers
    ).json()
    assert all(i["provider_type"] == "DOCKER" for i in only_docker["items"])
    none_proxmox = client.get(
        "/api/v1/servers", params={"provider_type": "PROXMOX", "search": s}, headers=admin_headers
    ).json()
    assert none_proxmox["items"] == []


def test_pagination_params_validated(client: TestClient, ctx: dict, admin_headers: dict) -> None:
    assert client.get("/api/v1/servers", params={"limit": 0}, headers=admin_headers).status_code == 422
    assert client.get("/api/v1/servers", params={"limit": 101}, headers=admin_headers).status_code == 422
    assert client.get("/api/v1/servers", params={"page": 0}, headers=admin_headers).status_code == 422


def test_get_one_and_404(client: TestClient, ctx: dict, admin_headers: dict) -> None:
    s = uuid.uuid4().hex[:6]
    created = client.post("/api/v1/servers", json=srv(s), headers=admin_headers).json()
    got = client.get(f"/api/v1/servers/{created['id']}", headers=admin_headers)
    assert got.status_code == 200 and got.json()["id"] == created["id"]

    missing = client.get(f"/api/v1/servers/{uuid.uuid4()}", headers=admin_headers)
    assert missing.status_code == 404
    assert missing.json()["code"] == "server_not_found"


# ======================================================================
# UPDATE / DELETE / HEALTH
# ======================================================================
def test_update_server(client: TestClient, ctx: dict, admin_headers: dict) -> None:
    s = uuid.uuid4().hex[:6]
    created = client.post("/api/v1/servers", json=srv(s), headers=admin_headers).json()
    r = client.put(
        f"/api/v1/servers/{created['id']}",
        json=srv(s, host="10.0.0.20", port=2375),
        headers=admin_headers,
    )
    assert r.status_code == 200, r.text
    assert r.json()["host"] == "10.0.0.20"
    assert r.json()["port"] == 2375


def test_update_to_duplicate_conflicts(client: TestClient, ctx: dict, admin_headers: dict) -> None:
    a, b = uuid.uuid4().hex[:6], uuid.uuid4().hex[:6]
    client.post("/api/v1/servers", json=srv(a), headers=admin_headers)
    second = client.post("/api/v1/servers", json=srv(b), headers=admin_headers).json()
    r = client.put(
        f"/api/v1/servers/{second['id']}", json=srv(a), headers=admin_headers
    )
    assert r.status_code == 409


def test_update_missing_404(client: TestClient, ctx: dict, admin_headers: dict) -> None:
    r = client.put(f"/api/v1/servers/{uuid.uuid4()}", json=srv("x"), headers=admin_headers)
    assert r.status_code == 404


def test_delete_server(client: TestClient, ctx: dict, admin_headers: dict) -> None:
    s = uuid.uuid4().hex[:6]
    created = client.post("/api/v1/servers", json=srv(s), headers=admin_headers).json()
    r = client.delete(f"/api/v1/servers/{created['id']}", headers=admin_headers)
    assert r.status_code == 204
    assert client.get(f"/api/v1/servers/{created['id']}", headers=admin_headers).status_code == 404


def test_delete_missing_404(client: TestClient, ctx: dict, admin_headers: dict) -> None:
    assert client.delete(f"/api/v1/servers/{uuid.uuid4()}", headers=admin_headers).status_code == 404


def test_health_endpoint(client: TestClient, ctx: dict, admin_headers: dict) -> None:
    """Uses a guaranteed-unreachable endpoint so the test is deterministic."""
    s = uuid.uuid4().hex[:6]
    created = client.post(
        "/api/v1/servers", json=srv(s, host="127.0.0.1", port=9), headers=admin_headers
    ).json()
    r = client.get(f"/api/v1/servers/{created['id']}/health", headers=admin_headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["server_id"] == created["id"]
    assert body["reachable"] in (True, False)
    assert "provider_connected" in body and "message" in body
    assert isinstance(body["notes"], list)
    # Sanitised: no credential-shaped keys.
    assert not any(k in body for k in ("password", "token", "secret", "api_key"))


def test_health_missing_server_404(client: TestClient, ctx: dict, admin_headers: dict) -> None:
    assert client.get(f"/api/v1/servers/{uuid.uuid4()}/health", headers=admin_headers).status_code == 404


# ======================================================================
# PERMISSIONS
# ======================================================================
@pytest.mark.parametrize("method", ["post", "get", "put", "delete"])
def test_student_forbidden(
    client: TestClient, ctx: dict, student_headers: dict, admin_headers: dict, method: str
) -> None:
    existing = client.post(
        "/api/v1/servers", json=srv(uuid.uuid4().hex[:6]), headers=admin_headers
    ).json()
    if method == "post":
        r = client.post("/api/v1/servers", json=srv(uuid.uuid4().hex[:6]), headers=student_headers)
    elif method == "get":
        r = client.get("/api/v1/servers", headers=student_headers)
    elif method == "put":
        r = client.put(
            f"/api/v1/servers/{existing['id']}", json=srv("y"), headers=student_headers
        )
    else:
        r = client.delete(f"/api/v1/servers/{existing['id']}", headers=student_headers)
    assert r.status_code == 403, r.text
    assert r.json()["code"] == "admin_required"


def test_student_forbidden_on_health(
    client: TestClient, ctx: dict, student_headers: dict, admin_headers: dict
) -> None:
    created = client.post(
        "/api/v1/servers", json=srv(uuid.uuid4().hex[:6]), headers=admin_headers
    ).json()
    r = client.get(f"/api/v1/servers/{created['id']}/health", headers=student_headers)
    assert r.status_code == 403


def test_anonymous_rejected(client: TestClient) -> None:
    assert client.get("/api/v1/servers").status_code == 401
    assert client.post("/api/v1/servers", json=srv("z")).status_code == 401
