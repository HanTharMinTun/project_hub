"""Shared fixtures and helpers for the provisioning job tests.

The job stage is tested end-to-end through the real application: the HTTP API
enqueues/retries jobs, and the **real background worker pool** (started by the
lifespan, see ``app.services.job_queue``) executes them.

Infrastructure is mocked: :class:`MockProvider` is an in-memory stand-in for the
Docker/Proxmox clients (no network, no credentials).  It remembers what it
created, so tests can prove that a retry never creates a second container.

Fixture data is the same ``rqtest_*`` world used by the request suites and is
purged on teardown by ``tests.request_helpers.purge``.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from app.infrastructure.base import (
    InfrastructureError,
    ProviderClient,
    ProviderInstance,
)
from app.models import Instance, ProvisioningJob, RequestEvent
from app.models.audit_log import AuditLog
from tests.request_helpers import (  # noqa: F401 - fixtures are injected by name
    ADMIN_PASSWORD,
    SERVER_PREFIX,
    SPEC_PREFIX,
    STUDENT_PASSWORD,
    admin_headers,
    ctx,
    db_run,
    login,
    other_headers,
    student_headers,
)
from tests.test_requests import make_request, make_server, make_spec  # noqa: F401

TERMINAL_STATUSES = ("SUCCESS", "FAILED", "CANCELLED")


class MockProvider(ProviderClient):
    """In-memory Docker/Proxmox stand-in used by the job tests."""

    def __init__(self) -> None:
        self.instances: dict[str, ProviderInstance] = {}
        self.created: list[dict[str, Any]] = []
        self.deleted: list[str] = []
        #: How many upcoming ``create_instance`` calls should fail.
        self.fail_next_create = 0
        #: When true every ``create_instance`` call fails.
        self.fail_create_always = False
        #: Simulated provider latency (seconds) - proves the API does not wait.
        self.create_delay = 0.0
        #: When set, ``get_instance`` raises (provider cannot be asked).
        self.get_instance_error: Exception | None = None
        #: When set, ``find_instance_by_name`` raises (provider cannot list).
        self.find_by_name_error: Exception | None = None
        self._sequence = 0

    async def create_instance(
        self,
        *,
        name: str,
        image: str,
        cpu_cores: int,
        memory_mb: int,
        storage_gb: int,
    ) -> ProviderInstance:
        if self.create_delay:
            await asyncio.sleep(self.create_delay)
        if self.fail_create_always or self.fail_next_create > 0:
            if self.fail_next_create > 0:
                self.fail_next_create -= 1
            raise InfrastructureError("mock provider: container creation failed")

        existing = self._by_name(name)
        if existing is not None:  # idempotent like a real container name
            return existing

        self._sequence += 1
        instance = ProviderInstance(
            provider_instance_id=f"mock-{self._sequence:04d}",
            name=name,
            ip_address=f"10.99.0.{self._sequence}",
            status="RUNNING",
        )
        self.instances[instance.provider_instance_id] = instance
        self.created.append(
            {
                "name": name,
                "image": image,
                "cpu_cores": cpu_cores,
                "memory_mb": memory_mb,
                "storage_gb": storage_gb,
                "provider_instance_id": instance.provider_instance_id,
            }
        )
        return instance

    async def delete_instance(self, provider_instance_id: str) -> None:
        if self.instances.pop(provider_instance_id, None) is None:
            raise InfrastructureError(
                f"mock provider: no such resource {provider_instance_id}"
            )
        self.deleted.append(provider_instance_id)

    async def get_instance(self, provider_instance_id: str) -> ProviderInstance | None:
        if self.get_instance_error is not None:
            raise self.get_instance_error
        return self.instances.get(provider_instance_id)

    async def find_instance_by_name(self, name: str) -> ProviderInstance | None:
        if self.find_by_name_error is not None:
            raise self.find_by_name_error
        return self._by_name(name)

    async def health_check(self) -> bool:
        return True

    # ------------------------------------------------------------------
    def _by_name(self, name: str) -> ProviderInstance | None:
        for instance in self.instances.values():
            if instance.name == name:
                return instance
        return None


class MockProviderFactory:
    """Callable matching ``build_provider_client(provider_type, host, port)``."""

    def __init__(self, provider: ProviderClient) -> None:
        self.provider = provider
        self.calls: list[tuple[str, str, int]] = []

    def __call__(self, provider_type: str, host: str, port: int) -> ProviderClient:
        self.calls.append((provider_type, host, port))
        return self.provider


# ----------------------------------------------------------------------
# Fixtures
# ----------------------------------------------------------------------
@pytest.fixture()
def mock_provider() -> MockProvider:
    """Fresh in-memory infrastructure provider for one test."""
    return MockProvider()


class RunOnLoop:
    """Run a coroutine on the loop a ``TestClient`` serves the app on.

    ``TestClient`` runs the application (and with it the worker pool) on a loop
    inside a background thread.  Engine connections created there belong to that
    loop, so test code that wants to drive a ``JobRunner`` synchronously has to
    submit the coroutine to the *same* loop instead of calling ``asyncio.run``
    (which would create a new loop and trip asyncpg's "Future attached to a
    different loop" guard).
    """

    def __init__(self, client: TestClient) -> None:
        portal = getattr(client, "portal", None)
        if portal is None:
            # ``TestClient`` only creates the portal inside its context manager;
            # the fixture yields while it is open, so this is a programming error.
            raise RuntimeError("TestClient.portal is unavailable")
        self._loop = portal.call(asyncio.get_running_loop)

    def __call__(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result(30)


@pytest.fixture()
def worker_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Enable the background worker pool for this test only."""
    from app.core.config import settings

    monkeypatch.setattr(settings, "JOB_WORKERS_ENABLED", True)
    monkeypatch.setattr(settings, "JOB_WORKER_COUNT", 2)
    monkeypatch.setattr(settings, "JOB_POLL_INTERVAL_SECONDS", 0.05)


@pytest.fixture()
def job_client(
    ctx: dict,
    worker_settings: None,
    mock_provider: MockProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[TestClient]:
    """``TestClient`` whose lifespan runs the workers against the mock provider."""
    monkeypatch.setattr(
        "app.services.job_runner.build_provider_client",
        MockProviderFactory(mock_provider),
    )
    from app.main import app

    with TestClient(app) as test_client:
        yield test_client


# ----------------------------------------------------------------------
# Database helpers (assertions run in their own short-lived session)
# ----------------------------------------------------------------------
def job_snapshot(job_id: str) -> dict[str, Any] | None:
    """Read one job row as plain values."""

    async def _load(session: Any) -> dict[str, Any] | None:
        job = await session.get(ProvisioningJob, uuid.UUID(job_id))
        if job is None:
            return None
        return {
            "id": str(job.id),
            "request_id": str(job.request_id) if job.request_id else None,
            "server_id": str(job.server_id),
            "operation": job.operation,
            "status": job.status,
            "provider_job_id": job.provider_job_id,
            "error_message": job.error_message,
            "started_at": job.started_at,
            "completed_at": job.completed_at,
        }

    return asyncio.run(db_run(_load))


def set_job(job_id: str, **values: Any) -> None:
    """Force a job into a state the test needs (e.g. a past failure).

    Uses a direct ``UPDATE`` so it can never produce a row that violates the
    table's CHECK constraints (e.g. a NULL ``started_at`` on a RUNNING job).
    """
    from sqlalchemy import update

    async def _update(session: Any) -> None:
        result = await session.execute(
            update(ProvisioningJob)
            .where(ProvisioningJob.id == uuid.UUID(job_id))
            .values(**values)
        )
        assert result.rowcount == 1, f"job {job_id} does not exist"
        await session.commit()

    asyncio.run(db_run(_update))


def instances_for(request_id: str) -> list[dict[str, Any]]:
    """Every ``instances`` row of a request (there must never be more than one)."""

    async def _load(session: Any) -> list[dict[str, Any]]:
        rows = (
            await session.execute(
                Instance.__table__.select().where(
                    Instance.request_id == uuid.UUID(request_id)
                )
            )
        ).mappings().all()
        return [
            {
                "provider_instance_id": row["provider_instance_id"],
                "status": row["status"],
                "name": row["name"],
                "instance_type": row["instance_type"],
                "ip_address": row["ip_address"],
                "deleted_at": row["deleted_at"],
            }
            for row in rows
        ]

    return asyncio.run(db_run(_load))


def request_status(request_id: str) -> str | None:
    """Current status of a request."""

    async def _load(session: Any) -> str | None:
        from app.models import InstanceRequest

        row = await session.get(InstanceRequest, uuid.UUID(request_id))
        return None if row is None else row.status

    return asyncio.run(db_run(_load))


def set_request_status(request_id: str, status: str) -> None:
    """Force a request status (used to recreate an interrupted run)."""

    async def _update(session: Any) -> None:
        from app.models import InstanceRequest

        row = await session.get(InstanceRequest, uuid.UUID(request_id))
        assert row is not None, f"request {request_id} does not exist"
        row.status = status
        await session.commit()

    asyncio.run(db_run(_update))


def request_event_pairs(request_id: str) -> list[tuple[str | None, str]]:
    """``(old_status, new_status)`` of every request event, oldest first."""

    async def _load(session: Any) -> list[tuple[str | None, str]]:
        rows = (
            await session.execute(
                RequestEvent.__table__.select()
                .where(RequestEvent.request_id == uuid.UUID(request_id))
                .order_by(RequestEvent.created_at.asc(), RequestEvent.id.asc())
            )
        ).mappings().all()
        return [(row["old_status"], row["new_status"]) for row in rows]

    return asyncio.run(db_run(_load))


def job_history_actions(job_id: str) -> list[str]:
    """Audit actions of a job, oldest first (= its execution history)."""

    async def _load(session: Any) -> list[str]:
        rows = (
            await session.execute(
                AuditLog.__table__.select()
                .where(
                    AuditLog.entity_type == "provisioning_job",
                    AuditLog.entity_id == uuid.UUID(job_id),
                )
                .order_by(AuditLog.created_at.asc(), AuditLog.id.asc())
            )
        ).mappings().all()
        return [row["action"] for row in rows]

    return asyncio.run(db_run(_load))


# ----------------------------------------------------------------------
# Row factories used by the tests that need a pre-existing state
# ----------------------------------------------------------------------
async def _first_job(session: Any, request_id: uuid.UUID) -> ProvisioningJob:
    rows = (
        await session.execute(
            select(ProvisioningJob)
            .where(ProvisioningJob.request_id == request_id)
            .order_by(ProvisioningJob.created_at.asc(), ProvisioningJob.id.asc())
        )
    ).scalars().all()
    assert rows, f"request {request_id} has no provisioning job"
    return rows[0]


def make_instance_row(
    request_id: str,
    *,
    provider_instance_id: str = "mock-existing",
    status: str = "RUNNING",
) -> None:
    """Insert an ``instances`` row directly (a resource recorded by an earlier run)."""
    from sqlalchemy import select

    async def _insert(session: Any) -> None:
        from app.models import InstanceRequest

        request = await session.get(InstanceRequest, uuid.UUID(request_id))
        assert request is not None, f"request {request_id} does not exist"
        job = await _first_job(session, request.id)
        session.add(
            Instance(
                request_id=request.id,
                user_id=request.user_id,
                server_id=job.server_id,
                spec_id=request.spec_id,
                name=request.name[:100],
                instance_type="CONTAINER",
                provider_instance_id=provider_instance_id,
                status=status,
            )
        )
        await session.commit()

    asyncio.run(db_run(_insert))


def delete_request_events(request_id: str) -> None:
    """Delete a request's history rows (simulates a damaged history row)."""

    async def _delete(session: Any) -> None:
        await session.execute(
            delete(RequestEvent).where(RequestEvent.request_id == uuid.UUID(request_id))
        )
        await session.commit()

    asyncio.run(db_run(_delete))


def delete_instance_row(request_id: str) -> None:
    """Delete the ``instances`` row of a request (simulates bookkeeping loss)."""

    async def _delete(session: Any) -> None:
        await session.execute(
            delete(Instance).where(Instance.request_id == uuid.UUID(request_id))
        )
        await session.commit()

    asyncio.run(db_run(_delete))


def make_delete_job(request_id: str, *, status: str = "QUEUED") -> str:
    """Enqueue a ``DELETE`` job for an existing instance (no API producer yet)."""

    async def _insert(session: Any) -> str:
        from app.models import InstanceRequest

        request = await session.get(InstanceRequest, uuid.UUID(request_id))
        assert request is not None, f"request {request_id} does not exist"
        template = await _first_job(session, request.id)
        job = ProvisioningJob(
            request_id=request.id,
            server_id=template.server_id,
            operation="DELETE",
            status=status,
        )
        session.add(job)
        await session.commit()
        return str(job.id)

    return asyncio.run(db_run(_insert))


# ----------------------------------------------------------------------
# Waiting helpers (the workers run asynchronously by design)
# ----------------------------------------------------------------------
def wait_for_job(
    client: TestClient,
    job_id: str,
    headers: dict[str, str],
    *,
    statuses: tuple[str, ...] = TERMINAL_STATUSES,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """Poll ``GET /api/v1/jobs/{id}`` until the job reaches one of ``statuses``."""
    deadline = time.monotonic() + timeout
    last: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        response = client.get(f"/api/v1/jobs/{job_id}", headers=headers)
        assert response.status_code == 200, response.text
        last = response.json()
        if last["status"] in statuses:
            return last
        time.sleep(0.02)
    raise AssertionError(
        f"job {job_id} did not reach {statuses} within {timeout}s (last: {last})"
    )


def wait_for_request_status(
    client: TestClient,
    request_id: str,
    headers: dict[str, str],
    *,
    status: str,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """Poll ``GET /api/v1/admin/requests/{id}`` until it reaches ``status``."""
    deadline = time.monotonic() + timeout
    last: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        response = client.get(f"/api/v1/admin/requests/{request_id}", headers=headers)
        assert response.status_code == 200, response.text
        last = response.json()
        if last["status"] == status:
            return last
        time.sleep(0.02)
    raise AssertionError(
        f"request {request_id} did not reach {status} within {timeout}s (last: {last})"
    )


# ----------------------------------------------------------------------
# Scenario builder
# ----------------------------------------------------------------------
def jobs_for_request(
    client: TestClient, request_id: str, headers: dict[str, str]
) -> list[dict[str, Any]]:
    response = client.get(
        "/api/v1/jobs", params={"request_id": request_id}, headers=headers
    )
    assert response.status_code == 200, response.text
    return response.json()["items"]


def approve(client: TestClient, request_id: str, headers: dict[str, str]) -> dict[str, Any]:
    response = client.post(
        f"/api/v1/admin/requests/{request_id}/approve", headers=headers
    )
    assert response.status_code == 200, response.text
    return response.json()


def make_approved_request(
    client: TestClient, admin: dict[str, str], student: dict[str, str]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Server + spec + request + approval; returns ``(request, job)``."""
    make_server(client, admin)
    spec = make_spec(client, admin, uuid.uuid4().hex[:6])
    request = make_request(client, student, spec["id"])
    approve(client, request["id"], admin)
    jobs = jobs_for_request(client, request["id"], admin)
    assert len(jobs) == 1, jobs
    return request, jobs[0]

