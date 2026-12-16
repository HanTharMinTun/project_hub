"""Instance specification API tests.

Covers CRUD, positive-value validation, the STUDENT visibility rules and the
"cannot delete a referenced spec" rule (which is exercised with a real
``instance_requests`` row).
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
from app.models import (
    AuditLog,
    InstanceRequest,
    InstanceSpec,
    RefreshToken,
    User,
)

ADMIN_PASSWORD = "Adm1n-Passw0rd!"
STUDENT_PASSWORD = "Stud3nt-Pass1!"
SPEC_PREFIX = "spctest"


@pytest.fixture()
async def ctx() -> AsyncIterator[dict]:
    engine = build_engine(settings.database_url)
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    suffix = uuid.uuid4().hex[:6]

    async def purge(session) -> None:
        users = (
            await session.execute(
                select(User.id).where(User.username.like(r"spctest\_%", escape="\\"))
            )
        ).scalars().all()
        specs = (
            await session.execute(
                select(InstanceSpec.id).where(
                    InstanceSpec.name.like(f"{SPEC_PREFIX}-%")
                )
            )
        ).scalars().all()
        if specs:
            reqs = (
                await session.execute(
                    select(InstanceRequest.id).where(
                        InstanceRequest.spec_id.in_(specs)
                    )
                )
            ).scalars().all()
            if reqs:
                await session.execute(
                    delete(AuditLog).where(AuditLog.entity_id.in_(reqs))
                )
                await session.execute(
                    delete(InstanceRequest).where(InstanceRequest.id.in_(reqs))
                )
        if users:
            await session.execute(delete(AuditLog).where(AuditLog.actor_id.in_(users)))
            await session.execute(
                delete(RefreshToken).where(RefreshToken.user_id.in_(users))
            )
            await session.execute(delete(User).where(User.id.in_(users)))
        if specs:
            await session.execute(
                delete(AuditLog).where(AuditLog.entity_id.in_(specs))
            )
            await session.execute(
                delete(InstanceSpec).where(InstanceSpec.id.in_(specs))
            )
        await session.commit()

    async with factory() as session:
        await purge(session)

        admin = User(
            username="spctest_admin",
            email=f"spctest.admin.{suffix}@example.com",
            password_hash=hash_password(ADMIN_PASSWORD),
            full_name="Spc Test Admin",
            role="ADMIN",
            is_active=True,
        )
        student = User(
            username="spctest_student",
            email=f"spctest.student.{suffix}@example.com",
            password_hash=hash_password(STUDENT_PASSWORD),
            full_name="Spc Test Student",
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
            "student_id": student.id,
        }

    try:
        yield data
    finally:
        async with factory() as session:
            await purge(session)
        await engine.dispose()


def auth(client: TestClient, email: str, password: str) -> dict[str, str]:
    r = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


@pytest.fixture()
def admin_headers(client: TestClient, ctx: dict) -> dict[str, str]:
    return auth(client, ctx["admin_email"], ADMIN_PASSWORD)


@pytest.fixture()
def student_headers(client: TestClient, ctx: dict) -> dict[str, str]:
    return auth(client, ctx["student_email"], STUDENT_PASSWORD)


def spec(suffix: str, **overrides) -> dict:
    base = {
        "name": f"{SPEC_PREFIX}-{suffix}",
        "instance_type": "CONTAINER",
        "cpu_cores": 2,
        "memory_mb": 2048,
        "storage_gb": 20,
        "description": "test spec",
        "is_active": True,
    }
    base.update(overrides)
    return base


def create(client: TestClient, headers: dict, **overrides) -> dict:
    s = uuid.uuid4().hex[:8]
    r = client.post("/api/v1/specs", json=spec(s, **overrides), headers=headers)
    assert r.status_code == 201, r.text
    return r.json()


# ======================================================================
# CRUD
# ======================================================================
def test_admin_creates_spec(client: TestClient, ctx: dict, admin_headers: dict) -> None:
    body = create(client, admin_headers)
    assert body["instance_type"] == "CONTAINER"
    assert body["cpu_cores"] == 2
    assert body["is_active"] is True
    assert set(body) >= {
        "id", "name", "instance_type", "cpu_cores", "memory_mb",
        "storage_gb", "description", "is_active", "created_at", "updated_at",
    }


def test_create_vm_spec(client: TestClient, ctx: dict, admin_headers: dict) -> None:
    body = create(client, admin_headers, instance_type="VM")
    assert body["instance_type"] == "VM"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("cpu_cores", 0),
        ("cpu_cores", -1),
        ("memory_mb", 0),
        ("memory_mb", -512),
        ("storage_gb", 0),
        ("storage_gb", -10),
        ("instance_type", "LXC"),
        ("name", ""),
        ("cpu_cores", 10_000),   # above sane upper bound
    ],
)
def test_validation_rejects_bad_values(
    client: TestClient, ctx: dict, admin_headers: dict, field: str, value
) -> None:
    s = uuid.uuid4().hex[:8]
    r = client.post("/api/v1/specs", json=spec(s, **{field: value}), headers=admin_headers)
    assert r.status_code == 422, r.text


def test_duplicate_name_conflict(client: TestClient, ctx: dict, admin_headers: dict) -> None:
    body = create(client, admin_headers)
    r = client.post(
        "/api/v1/specs", json=spec("dup", name=body["name"]), headers=admin_headers
    )
    assert r.status_code == 409
    assert r.json()["code"] == "duplicate_spec_name"


def test_get_one_and_404(client: TestClient, ctx: dict, admin_headers: dict) -> None:
    body = create(client, admin_headers)
    assert client.get(f"/api/v1/specs/{body['id']}", headers=admin_headers).status_code == 200
    missing = client.get(f"/api/v1/specs/{uuid.uuid4()}", headers=admin_headers)
    assert missing.status_code == 404
    assert missing.json()["code"] == "spec_not_found"


def test_update_spec(client: TestClient, ctx: dict, admin_headers: dict) -> None:
    body = create(client, admin_headers)
    r = client.put(
        f"/api/v1/specs/{body['id']}",
        json=spec("upd", name=body["name"], cpu_cores=8, memory_mb=8192),
        headers=admin_headers,
    )
    assert r.status_code == 200, r.text
    assert r.json()["cpu_cores"] == 8
    assert r.json()["memory_mb"] == 8192


def test_update_to_duplicate_name_conflicts(
    client: TestClient, ctx: dict, admin_headers: dict
) -> None:
    first = create(client, admin_headers)
    second = create(client, admin_headers)
    r = client.put(
        f"/api/v1/specs/{second['id']}",
        json=spec("x", name=first["name"]),
        headers=admin_headers,
    )
    assert r.status_code == 409


def test_delete_spec(client: TestClient, ctx: dict, admin_headers: dict) -> None:
    body = create(client, admin_headers)
    assert client.delete(f"/api/v1/specs/{body['id']}", headers=admin_headers).status_code == 204
    assert client.get(f"/api/v1/specs/{body['id']}", headers=admin_headers).status_code == 404


# ======================================================================
# STATUS
# ======================================================================
def test_deactivate_and_reactivate(
    client: TestClient, ctx: dict, admin_headers: dict
) -> None:
    body = create(client, admin_headers)
    url = f"/api/v1/specs/{body['id']}/status"

    off = client.patch(url, json={"is_active": False}, headers=admin_headers)
    assert off.status_code == 200 and off.json()["is_active"] is False

    on = client.patch(url, json={"is_active": True}, headers=admin_headers)
    assert on.status_code == 200 and on.json()["is_active"] is True


def test_status_idempotent(client: TestClient, ctx: dict, admin_headers: dict) -> None:
    body = create(client, admin_headers)
    url = f"/api/v1/specs/{body['id']}/status"
    a = client.patch(url, json={"is_active": False}, headers=admin_headers)
    b = client.patch(url, json={"is_active": False}, headers=admin_headers)
    assert a.status_code == b.status_code == 200


def test_status_missing_404(client: TestClient, ctx: dict, admin_headers: dict) -> None:
    r = client.patch(
        f"/api/v1/specs/{uuid.uuid4()}/status",
        json={"is_active": False},
        headers=admin_headers,
    )
    assert r.status_code == 404


# ======================================================================
# STUDENT VISIBILITY
# ======================================================================
def test_student_sees_only_active_specs(
    client: TestClient, ctx: dict, admin_headers: dict, student_headers: dict
) -> None:
    active = create(client, admin_headers, is_active=True)
    inactive = create(client, admin_headers, is_active=False)

    ids = {
        item["id"]
        for item in client.get(
            "/api/v1/specs", params={"limit": 100}, headers=student_headers
        ).json()["items"]
    }
    assert active["id"] in ids
    assert inactive["id"] not in ids
    assert all(i for i in ids)  # sanity


def test_student_cannot_see_inactive_spec_by_id(
    client: TestClient, ctx: dict, admin_headers: dict, student_headers: dict
) -> None:
    inactive = create(client, admin_headers, is_active=False)
    r = client.get(f"/api/v1/specs/{inactive['id']}", headers=student_headers)
    assert r.status_code == 404, r.text


def test_student_can_see_active_spec_by_id(
    client: TestClient, ctx: dict, admin_headers: dict, student_headers: dict
) -> None:
    active = create(client, admin_headers, is_active=True)
    r = client.get(f"/api/v1/specs/{active['id']}", headers=student_headers)
    assert r.status_code == 200


def test_student_cannot_filter_by_is_active_to_bypass(
    client: TestClient, ctx: dict, admin_headers: dict, student_headers: dict
) -> None:
    """Passing is_active=false must not expose inactive specs to a student."""
    create(client, admin_headers, is_active=False)
    r = client.get(
        "/api/v1/specs", params={"is_active": "false", "limit": 100}, headers=student_headers
    )
    assert r.status_code == 200
    assert r.json()["items"] == []


def test_admin_sees_inactive_specs(
    client: TestClient, ctx: dict, admin_headers: dict
) -> None:
    inactive = create(client, admin_headers, is_active=False)
    r = client.get(f"/api/v1/specs/{inactive['id']}", headers=admin_headers)
    assert r.status_code == 200


# ======================================================================
# REFERENCED-DELETE PROTECTION
# ======================================================================
def test_cannot_delete_referenced_spec(
    client: TestClient, ctx: dict, admin_headers: dict
) -> None:
    body = create(client, admin_headers)

    # Insert a real instance_requests row pointing at the spec.
    import asyncio

    async def _link() -> None:
        engine = build_engine(settings.database_url)
        try:
            async with async_sessionmaker(bind=engine)() as session:
                session.add(
                    InstanceRequest(
                        user_id=ctx["student_id"],
                        spec_id=uuid.UUID(body["id"]),
                        name="spctest-request",
                        spec_snapshot={},
                    )
                )
                await session.commit()
        finally:
            await engine.dispose()

    asyncio.run(_link())

    r = client.delete(f"/api/v1/specs/{body['id']}", headers=admin_headers)
    assert r.status_code == 409, r.text
    assert r.json()["code"] == "resource_in_use"
    assert r.json()["details"]["in_use_by"]["instance_requests"] == 1

    # Deactivating is still allowed as the documented alternative.
    off = client.patch(
        f"/api/v1/specs/{body['id']}/status",
        json={"is_active": False},
        headers=admin_headers,
    )
    assert off.status_code == 200


# ======================================================================
# PERMISSIONS
# ======================================================================
@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
def test_student_forbidden_on_mutations(
    client: TestClient,
    ctx: dict,
    admin_headers: dict,
    student_headers: dict,
    method: str,
) -> None:
    existing = create(client, admin_headers)
    sid = existing["id"]

    if method == "post":
        r = client.post("/api/v1/specs", json=spec("n"), headers=student_headers)
    elif method == "put":
        r = client.put(f"/api/v1/specs/{sid}", json=spec("n"), headers=student_headers)
    elif method == "patch":
        r = client.patch(
            f"/api/v1/specs/{sid}/status", json={"is_active": False}, headers=student_headers
        )
    else:
        r = client.delete(f"/api/v1/specs/{sid}", headers=student_headers)

    assert r.status_code == 403, r.text
    assert r.json()["code"] == "admin_required"


def test_anonymous_cannot_read_or_write(client: TestClient) -> None:
    assert client.get("/api/v1/specs").status_code == 401
    assert client.post("/api/v1/specs", json=spec("n")).status_code == 401


# ======================================================================
# LIST / SEARCH / PAGINATION / AUDIT
# ======================================================================
def test_list_filters_and_pagination(
    client: TestClient, ctx: dict, admin_headers: dict
) -> None:
    create(client, admin_headers, instance_type="VM")
    body = client.get(
        "/api/v1/specs", params={"instance_type": "VM", "limit": 100}, headers=admin_headers
    )
    assert body.status_code == 200
    assert all(i["instance_type"] == "VM" for i in body.json()["items"])

    assert client.get("/api/v1/specs", params={"limit": 0}, headers=admin_headers).status_code == 422
    assert client.get("/api/v1/specs", params={"page": 0}, headers=admin_headers).status_code == 422


def test_search_by_name(client: TestClient, ctx: dict, admin_headers: dict) -> None:
    body = create(client, admin_headers)
    r = client.get(
        "/api/v1/specs", params={"search": body["name"]}, headers=admin_headers
    ).json()
    assert any(i["id"] == body["id"] for i in r["items"])


def test_mutations_write_audit_logs(
    client: TestClient, ctx: dict, admin_headers: dict
) -> None:
    import asyncio

    body = create(client, admin_headers)
    client.patch(
        f"/api/v1/specs/{body['id']}/status",
        json={"is_active": False},
        headers=admin_headers,
    )

    async def _actions() -> list[str]:
        engine = build_engine(settings.database_url)
        try:
            async with async_sessionmaker(bind=engine)() as session:
                rows = (
                    await session.execute(
                        select(AuditLog.action).where(
                            AuditLog.entity_id == uuid.UUID(body["id"])
                        )
                    )
                ).scalars().all()
                return list(rows)
        finally:
            await engine.dispose()

    actions = asyncio.run(_actions())
    assert "instance_spec.created" in actions
    assert "instance_spec.deactivated" in actions
