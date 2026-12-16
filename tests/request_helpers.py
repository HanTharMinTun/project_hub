"""Shared fixtures for the instance request / approval workflow tests.

Every test runs inside the isolated schema ``test_project_hub`` (created and
dropped by ``tests/conftest.py``), so production tables are never touched.  Each
fixture owns every row it creates (``rqtest_*`` users, ``rqtest-spec*`` specs,
``rqtest-server*`` servers and the requests those users own) and purges it in
teardown.
"""

from __future__ import annotations

import os
import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, or_, select
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.testdb import build_engine
from sqlalchemy.pool import NullPool

from app.core.config import settings
from app.core.security import hash_password
from app.models import (
    AuditLog,
    Instance,
    InstanceRequest,
    InstanceSpec,
    ProvisioningJob,
    RefreshToken,
    RequestEvent,
    Server,
    User,
)

ADMIN_PASSWORD = "Adm1n-Passw0rd!"
STUDENT_PASSWORD = "Stud3nt-Pass1!"
OTHER_PASSWORD = "0ther-Passw0rd!"
USER_PREFIX = "rqtest_"
SPEC_PREFIX = "rqtest-spec"
SERVER_PREFIX = "rqtest-server"

_FIXTURE_USER = r"rqtest\_%"


async def db_run(action: Callable[[AsyncSession], Awaitable[Any]]) -> Any:
    """Run ``action`` in a short-lived session on a private engine."""
    engine = build_engine(settings.database_url)
    try:
        async with async_sessionmaker(bind=engine, expire_on_commit=False)() as session:
            return await action(session)
    finally:
        await engine.dispose()


async def purge(session: AsyncSession) -> None:
    """Delete every fixture-owned row, children before parents (FKs RESTRICT)."""
    try:
        await _purge_once(session)
    except (IntegrityError, DBAPIError):
        # Another session inserted fixture rows while this one was sweeping
        # (e.g. two pytest processes sharing the database).  Retry from scratch
        # so the sweep is self-healing instead of surfacing a unique violation.
        await session.rollback()
        await _purge_once(session)


async def _purge_once(session: AsyncSession) -> None:
    users = (
        await session.execute(select(User.id).where(User.username.like(_FIXTURE_USER, escape="\\")))
    ).scalars().all()
    specs = (
        await session.execute(
            select(InstanceSpec.id).where(InstanceSpec.name.like(f"{SPEC_PREFIX}%"))
        )
    ).scalars().all()
    servers = (
        await session.execute(
            select(Server.id).where(Server.name.like(f"{SERVER_PREFIX}%"))
        )
    ).scalars().all()

    conditions = []
    if users:
        conditions.append(InstanceRequest.user_id.in_(users))
    if specs:
        conditions.append(InstanceRequest.spec_id.in_(specs))
    request_ids: list = []
    if conditions:
        request_ids = list(
            (
                await session.execute(
                    select(InstanceRequest.id).where(or_(*conditions))
                )
            ).scalars().all()
        )

    if request_ids:
        job_ids = list(
            (
                await session.execute(
                    select(ProvisioningJob.id).where(
                        ProvisioningJob.request_id.in_(request_ids)
                    )
                )
            ).scalars().all()
        )
        await session.execute(
            delete(Instance).where(Instance.request_id.in_(request_ids))
        )
        await session.execute(
            delete(ProvisioningJob).where(ProvisioningJob.request_id.in_(request_ids))
        )
        await session.execute(
            delete(RequestEvent).where(RequestEvent.request_id.in_(request_ids))
        )
        await session.execute(delete(AuditLog).where(AuditLog.entity_id.in_(request_ids)))
        if job_ids:
            # Job execution history lives in ``audit_logs`` keyed by job id.
            await session.execute(
                delete(AuditLog).where(AuditLog.entity_id.in_(job_ids))
            )
        await session.execute(
            delete(InstanceRequest).where(InstanceRequest.id.in_(request_ids))
        )
    if users:
        await session.execute(delete(AuditLog).where(AuditLog.actor_id.in_(users)))
        await session.execute(delete(RefreshToken).where(RefreshToken.user_id.in_(users)))
        await session.execute(delete(User).where(User.id.in_(users)))
    if servers:
        await session.execute(
            delete(ProvisioningJob).where(ProvisioningJob.server_id.in_(servers))
        )
        await session.execute(delete(Server).where(Server.id.in_(servers)))
    if specs:
        await session.execute(delete(AuditLog).where(AuditLog.entity_id.in_(specs)))
        await session.execute(delete(InstanceSpec).where(InstanceSpec.id.in_(specs)))
    await session.commit()


@pytest.fixture()
async def ctx() -> AsyncIterator[dict]:
    """ADMIN, STUDENT and a second STUDENT (to prove isolation)."""
    # NullPool: connections are opened on (and closed after) the loop that uses
    # them, so the fixture works on both the pytest-asyncio loop and the
    # application's own loop (see ``tests/job_helpers.py``).
    engine = build_engine(settings.database_url)
    factory = async_sessionmaker(bind=engine, expire_on_commit=False)
    suffix = uuid.uuid4().hex[:6]

    async with factory() as session:
        await purge(session)

        admin = User(
            username=f"{USER_PREFIX}admin",
            email=f"rqtest.admin.{suffix}@example.com",
            password_hash=hash_password(ADMIN_PASSWORD),
            full_name="Rq Test Admin",
            role="ADMIN",
            is_active=True,
        )
        student = User(
            username=f"{USER_PREFIX}student",
            email=f"rqtest.student.{suffix}@example.com",
            password_hash=hash_password(STUDENT_PASSWORD),
            full_name="Rq Test Student",
            role="STUDENT",
            is_active=True,
        )
        other = User(
            username=f"{USER_PREFIX}other",
            email=f"rqtest.other.{suffix}@example.com",
            password_hash=hash_password(OTHER_PASSWORD),
            full_name="Rq Test Other Student",
            role="STUDENT",
            is_active=True,
        )
        session.add_all([admin, student, other])
        await session.commit()
        data = {
            "suffix": suffix,
            "admin_id": admin.id,
            "student_id": student.id,
            "other_id": other.id,
            "admin_email": admin.email,
            "student_email": student.email,
            "other_email": other.email,
        }

    try:
        yield data
    finally:
        async with factory() as session:
            await purge(session)
        await engine.dispose()


def login(client: TestClient, email: str, password: str) -> dict[str, str]:
    r = client.post("/api/v1/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


@pytest.fixture()
def admin_headers(client: TestClient, ctx: dict) -> dict[str, str]:
    return login(client, ctx["admin_email"], ADMIN_PASSWORD)


@pytest.fixture()
def student_headers(client: TestClient, ctx: dict) -> dict[str, str]:
    return login(client, ctx["student_email"], STUDENT_PASSWORD)


@pytest.fixture()
def other_headers(client: TestClient, ctx: dict) -> dict[str, str]:
    return login(client, ctx["other_email"], OTHER_PASSWORD)
