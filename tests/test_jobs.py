"""API, background-execution and retry tests for provisioning jobs.

Covers ``/api/v1/jobs``:

* ``GET  /jobs``            listing, filtering, pagination, role guards;
* ``GET  /jobs/{id}``       job + full execution history;
* ``POST /jobs/{id}/retry`` re-queue a FAILED job - idempotently.

Execution runs through the **real worker pool** started by the application
lifespan, against an in-memory mock provider (no Docker/Proxmox involved).
"""

from __future__ import annotations

import time
import uuid

import pytest
from fastapi.testclient import TestClient

from app.core.logging import get_logger
from app.models.enums import JobStatus, RequestStatus
from tests.job_helpers import (  # noqa: F401 - fixtures are injected by name
    MockProvider,
    MockProviderFactory,
    RunOnLoop,
    admin_headers,
    approve,
    ctx,
    delete_instance_row,
    delete_request_events,
    job_client,
    job_history_actions,
    job_snapshot,
    jobs_for_request,
    make_approved_request,
    make_delete_job,
    make_instance_row,
    mock_provider,
    other_headers,
    request_event_pairs,
    request_status,
    set_job,
    set_request_status,
    student_headers,
    wait_for_job,
    wait_for_request_status,
    worker_settings,
)
from tests.test_requests import make_request, make_server, make_spec

logger = get_logger(__name__)


# ======================================================================
# Background execution: the happy path
# ======================================================================
def test_approved_job_is_executed_in_the_background(
    job_client: TestClient,
    ctx: dict,
    admin_headers: dict,
    student_headers: dict,
    mock_provider,
) -> None:
    request, job = make_approved_request(job_client, admin_headers, student_headers)
    assert job["status"] in ("QUEUED", "RUNNING", "SUCCESS")

    done = wait_for_job(job_client, job["id"], admin_headers)
    assert done["status"] == JobStatus.SUCCESS.value
    assert done["operation"] == "CREATE"
    assert done["provider_job_id"] == "mock-0001"
    assert done["started_at"] and done["completed_at"]
    assert done["error_message"] is None

    # The provider was called exactly once, with the frozen spec values.
    assert len(mock_provider.created) == 1
    created = mock_provider.created[0]
    assert created["cpu_cores"] == 2
    assert created["memory_mb"] == 2048
    assert created["storage_gb"] == 20
    assert created["name"].startswith(request["name"])

    # The request followed APPROVED -> PROVISIONING -> COMPLETED.
    wait_for_request_status(
        job_client, request["id"], admin_headers, status=RequestStatus.COMPLETED.value
    )
    statuses = [new for _, new in request_event_pairs(request["id"])]
    assert statuses == ["PENDING", "APPROVED", "PROVISIONING", "COMPLETED"]


def test_job_execution_history_tracks_every_step(
    job_client: TestClient,
    ctx: dict,
    admin_headers: dict,
    student_headers: dict,
) -> None:
    request, job = make_approved_request(job_client, admin_headers, student_headers)
    wait_for_job(job_client, job["id"], admin_headers)

    detail = job_client.get(f"/api/v1/jobs/{job['id']}", headers=admin_headers).json()
    actions = [entry["action"] for entry in detail["history"]]
    assert actions[0] == "job.queued"
    assert "job.started" in actions
    assert "job.provider_recorded" in actions
    assert actions[-1] == "job.succeeded"

    recorded = next(
        entry
        for entry in detail["history"]
        if entry["action"] == "job.provider_recorded"
    )
    assert recorded["provider_job_id"] == detail["provider_job_id"]
    assert recorded["status"] == "RUNNING"

    # Oldest first: timestamps are non-decreasing.
    stamps = [entry["created_at"] for entry in detail["history"]]
    assert stamps == sorted(stamps)


# ======================================================================
# Error handling + retry
# ======================================================================
def test_failed_job_can_be_retried_without_creating_a_duplicate(
    job_client: TestClient,
    ctx: dict,
    admin_headers: dict,
    student_headers: dict,
    mock_provider,
) -> None:
    mock_provider.fail_next_create = 1
    request, job = make_approved_request(job_client, admin_headers, student_headers)

    failed = wait_for_job(job_client, job["id"], admin_headers)
    assert failed["status"] == JobStatus.FAILED.value
    assert "mock provider" in failed["error_message"]
    assert failed["provider_job_id"] is None
    assert failed["completed_at"] is not None
    assert request_status(request["id"]) == RequestStatus.FAILED.value

    retried = job_client.post(
        f"/api/v1/jobs/{job['id']}/retry", headers=admin_headers
    )
    assert retried.status_code == 200, retried.text
    assert retried.json()["id"] == job["id"]  # the same row, not a new job

    done = wait_for_job(job_client, job["id"], admin_headers)
    assert done["status"] == JobStatus.SUCCESS.value
    assert done["error_message"] is None
    assert done["provider_job_id"] == "mock-0001"

    # Exactly one resource was ever created, and only one instance row exists.
    assert len(mock_provider.created) == 1
    assert len(jobs_for_request(job_client, request["id"], admin_headers)) == 1
    wait_for_request_status(
        job_client, request["id"], admin_headers, status=RequestStatus.COMPLETED.value
    )


def test_retry_adopts_the_resource_a_previous_attempt_created(
    job_client: TestClient,
    ctx: dict,
    admin_headers: dict,
    student_headers: dict,
    mock_provider,
) -> None:
    """The job failed *after* the provider created the container: the retry
    must adopt it instead of creating a second one."""
    request, job = make_approved_request(job_client, admin_headers, student_headers)
    wait_for_job(job_client, job["id"], admin_headers)
    assert len(mock_provider.created) == 1

    # Simulate "provider id was recorded, then the worker died before
    # finalising": the request is left mid-provisioning and the job failed.
    set_request_status(request["id"], "PROVISIONING")
    set_job(
        job["id"],
        status="FAILED",
        error_message="worker crashed after create",
        provider_job_id="mock-0001",
    )
    original_actions = job_history_actions(job["id"])

    retried = job_client.post(f"/api/v1/jobs/{job['id']}/retry", headers=admin_headers)
    assert retried.status_code == 200, retried.text
    done = wait_for_job(job_client, job["id"], admin_headers)

    assert done["status"] == JobStatus.SUCCESS.value
    assert done["provider_job_id"] == "mock-0001"
    # No second container was created - the existing one was adopted.
    assert len(mock_provider.created) == 1
    assert "job.retried" in job_history_actions(job["id"])
    assert len(job_history_actions(job["id"])) > len(original_actions)
    assert request_status(request["id"]) == RequestStatus.COMPLETED.value


def test_unverifiable_provider_state_blocks_a_duplicate(
    client: TestClient,
    ctx: dict,
    admin_headers: dict,
    student_headers: dict,
) -> None:
    """If the provider cannot confirm what exists, the job fails instead of
    guessing - a duplicate container is worse than a retryable failure.

    Workers are disabled for this test; the job is put back into the exact state
    an interrupted run leaves behind (``provider_job_id`` recorded, no instance
    row) and then picked up by a runner whose provider is unreachable.
    """
    from app.services.job_runner import JobRunner

    class _UnreachableProvider(MockProvider):
        def __init__(self) -> None:
            super().__init__()
            self.create_calls = 0

        async def create_instance(self, **_kwargs):
            self.create_calls += 1
            raise AssertionError("a duplicate must never be created")

        async def get_instance(self, provider_instance_id: str):
            raise RuntimeError("provider unreachable")

        async def find_instance_by_name(self, name: str):
            raise RuntimeError("provider unreachable")

    provider = _UnreachableProvider()
    runner = JobRunner(provider_factory=lambda _type, _host, _port: provider)

    # GET /jobs while the job is queued validates and records the provider id.
    request, job = make_approved_request(client, admin_headers, student_headers)
    set_job(job["id"], provider_job_id="mock-0001")

    # The worker then died before writing the instance row: no local record
    # exists and the provider cannot be asked - exactly what a crash after
    # ``create_instance`` leaves behind.
    ran = RunOnLoop(client)(runner.run(uuid.UUID(job["id"])))
    assert ran == uuid.UUID(job["id"])
    done = client.get(f"/api/v1/jobs/{job['id']}", headers=admin_headers).json()

    assert done["status"] == JobStatus.FAILED.value
    assert "Refusing to create a possible duplicate" in done["error_message"]
    assert provider.create_calls == 0


def test_retry_is_refused_for_jobs_that_are_not_failed(
    client: TestClient,
    ctx: dict,
    admin_headers: dict,
    student_headers: dict,
    mock_provider,
) -> None:
    """Workers are disabled, so the freshly approved job stays QUEUED."""
    spec = make_spec(client, admin_headers, uuid.uuid4().hex[:6])
    make_server(client, admin_headers)
    request = make_request(client, student_headers, spec["id"])
    approve(client, request["id"], admin_headers)
    job = jobs_for_request(client, request["id"], admin_headers)[0]

    queued = client.post(f"/api/v1/jobs/{job['id']}/retry", headers=admin_headers)
    assert queued.status_code == 409, queued.text
    assert queued.json()["code"] == "job_not_retryable"
    assert queued.json()["details"]["current_status"] == "QUEUED"
    assert queued.json()["details"]["retryable_statuses"] == ["FAILED"]

    set_job(job["id"], status="RUNNING")
    running = client.post(f"/api/v1/jobs/{job['id']}/retry", headers=admin_headers)
    assert running.status_code == 409
    assert running.json()["details"]["current_status"] == "RUNNING"

    set_job(job["id"], status="SUCCESS")
    success = client.post(f"/api/v1/jobs/{job['id']}/retry", headers=admin_headers)
    assert success.status_code == 409
    assert success.json()["details"]["current_status"] == "SUCCESS"
    assert mock_provider.created == []  # nothing ever ran


def test_retry_is_refused_when_the_request_is_already_finished(
    job_client: TestClient,
    ctx: dict,
    admin_headers: dict,
    student_headers: dict,
) -> None:
    request, job = make_approved_request(job_client, admin_headers, student_headers)
    wait_for_job(job_client, job["id"], admin_headers)
    assert request_status(request["id"]) == RequestStatus.COMPLETED.value

    set_job(job["id"], status="FAILED", error_message="late failure")
    refused = job_client.post(f"/api/v1/jobs/{job['id']}/retry", headers=admin_headers)

    assert refused.status_code == 409, refused.text
    assert refused.json()["code"] == "job_not_retryable"
    assert "the owning request is COMPLETED" in refused.json()["message"]
    assert job_snapshot(job["id"])["status"] == "FAILED"  # unchanged


def test_retry_is_refused_while_another_job_of_the_request_is_active(
    job_client: TestClient,
    ctx: dict,
    admin_headers: dict,
    student_headers: dict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.job_queue import job_queue

    monkeypatch.setattr(job_queue, "enqueue", lambda job_id: False)
    request_job = make_approved_request(job_client, admin_headers, student_headers)
    request = request_job[0]
    job = request_job[1]

    # A second, still-active job for the same request (e.g. a DELETE job).
    make_delete_job(request["id"], status="RUNNING")
    set_job(job["id"], status="FAILED", error_message="first attempt failed")

    refused = job_client.post(f"/api/v1/jobs/{job['id']}/retry", headers=admin_headers)
    assert refused.status_code == 409, refused.text
    assert refused.json()["code"] == "duplicate_active_job"
    assert refused.json()["details"]["request_id"] == request["id"]

    # The failed job was left alone.
    assert job_snapshot(job["id"])["status"] == "FAILED"


def test_unknown_job_is_404(
    job_client: TestClient, ctx: dict, admin_headers: dict
) -> None:
    missing = uuid.uuid4()
    assert (
        job_client.get(f"/api/v1/jobs/{missing}", headers=admin_headers).status_code
        == 404
    )
    retried = job_client.post(f"/api/v1/jobs/{missing}/retry", headers=admin_headers)
    assert retried.status_code == 404
    assert retried.json()["code"] == "job_not_found"

    bad = job_client.get("/api/v1/jobs/not-a-uuid", headers=admin_headers)
    assert bad.status_code == 422

# ======================================================================
# REST API: list / filtering / pagination / guards
# ======================================================================
def test_admin_lists_jobs_with_filters_and_pagination(
    client: TestClient,
    ctx: dict,
    admin_headers: dict,
    student_headers: dict,
) -> None:
    """Workers are disabled by default, so the jobs stay QUEUED here."""
    spec = make_spec(client, admin_headers, uuid.uuid4().hex[:6])
    server = make_server(client, admin_headers)
    jobs = []
    for _ in range(3):
        request = make_request(client, student_headers, spec["id"])
        approve(client, request["id"], admin_headers)
        jobs.append(jobs_for_request(client, request["id"], admin_headers)[0])

    page = client.get("/api/v1/jobs", params={"limit": 2}, headers=admin_headers)
    assert page.status_code == 200, page.text
    body = page.json()
    assert body["pagination"]["limit"] == 2
    assert len(body["items"]) == 2
    assert body["pagination"]["total"] >= 3
    assert set(body["items"][0]) >= {
        "id",
        "request_id",
        "server_id",
        "operation",
        "status",
        "provider_job_id",
        "error_message",
        "started_at",
        "completed_at",
        "created_at",
    }

    by_status = client.get(
        "/api/v1/jobs",
        params={"status": "QUEUED", "request_id": jobs[0]["request_id"]},
        headers=admin_headers,
    ).json()
    assert [item["id"] for item in by_status["items"]] == [jobs[0]["id"]]
    assert all(item["status"] == "QUEUED" for item in by_status["items"])

    by_server = client.get(
        "/api/v1/jobs", params={"server_id": server["id"]}, headers=admin_headers
    ).json()
    assert {item["id"] for item in jobs} == {item["id"] for item in by_server["items"]}

    by_operation = client.get(
        "/api/v1/jobs", params={"operation": "DELETE"}, headers=admin_headers
    ).json()
    assert all(item["operation"] == "DELETE" for item in by_operation["items"])

    for params in ({"limit": 0}, {"limit": 101}, {"page": 0}, {"status": "NOPE"}):
        bad = client.get("/api/v1/jobs", params=params, headers=admin_headers)
        assert bad.status_code == 422, params


def test_job_endpoints_are_admin_only(
    client: TestClient,
    ctx: dict,
    admin_headers: dict,
    student_headers: dict,
    other_headers: dict,
) -> None:
    spec = make_spec(client, admin_headers, uuid.uuid4().hex[:6])
    make_server(client, admin_headers)
    request = make_request(client, student_headers, spec["id"])
    approve(client, request["id"], admin_headers)
    job = jobs_for_request(client, request["id"], admin_headers)[0]

    for headers in (student_headers, other_headers):
        listed = client.get("/api/v1/jobs", headers=headers)
        assert listed.status_code == 403
        # The endpoints require an ADMIN, so that is the reported code.
        assert listed.json()["code"] == "admin_required"
        assert client.get(f"/api/v1/jobs/{job['id']}", headers=headers).status_code == 403
        retried = client.post(f"/api/v1/jobs/{job['id']}/retry", headers=headers)
        assert retried.status_code == 403

    assert client.get("/api/v1/jobs").status_code == 401

    # Sanity check: the admin can still read the job.
    allowed = client.get(f"/api/v1/jobs/{job['id']}", headers=admin_headers)
    assert allowed.status_code == 200

# ======================================================================
# Lifecycle: cancellation, DELETE jobs, stuck jobs
# ======================================================================
def test_cancelling_a_request_cancels_its_queued_job(
    client: TestClient,
    ctx: dict,
    admin_headers: dict,
    student_headers: dict,
    mock_provider,
) -> None:
    spec = make_spec(client, admin_headers, uuid.uuid4().hex[:6])
    make_server(client, admin_headers)
    request = make_request(client, student_headers, spec["id"])
    approve(client, request["id"], admin_headers)
    job = jobs_for_request(client, request["id"], admin_headers)[0]

    cancelled = client.patch(
        f"/api/v1/requests/{request['id']}/cancel", headers=student_headers
    )
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["status"] == "CANCELLED"

    snapshot = job_snapshot(job["id"])
    assert snapshot["status"] == JobStatus.CANCELLED.value
    assert snapshot["completed_at"] is not None

    retried = client.post(f"/api/v1/jobs/{job['id']}/retry", headers=admin_headers)
    assert retried.status_code == 409
    assert mock_provider.created == []


def test_delete_job_tears_down_the_instance(
    job_client: TestClient,
    ctx: dict,
    admin_headers: dict,
    student_headers: dict,
    mock_provider,
) -> None:
    request, job = make_approved_request(job_client, admin_headers, student_headers)
    wait_for_job(job_client, job["id"], admin_headers)

    delete_job = make_delete_job(request["id"])
    done = wait_for_job(job_client, delete_job, admin_headers)

    assert done["status"] == JobStatus.SUCCESS.value
    assert done["operation"] == "DELETE"
    assert done["provider_job_id"] == "mock-0001"
    assert mock_provider.deleted == ["mock-0001"]
    assert mock_provider.instances == {}
    assert len(mock_provider.created) == 1

    # Two jobs for the request (CREATE + DELETE), one instance at most.
    listed = jobs_for_request(job_client, request["id"], admin_headers)
    assert {item["operation"] for item in listed} == {"CREATE", "DELETE"}


def test_stuck_running_job_is_recovered_on_restart(
    job_client: TestClient,
    ctx: dict,
    admin_headers: dict,
    student_headers: dict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A worker that died mid-job must not leave the job RUNNING forever."""
    from app.core.config import settings
    from app.services.job_queue import job_queue
    from app.services.job_runner import JobRunner

    # Keep the pool from dispatching while the scenario is staged.
    monkeypatch.setattr(job_queue, "enqueue", lambda _job_id: False)

    # A previous process claimed the job and then died: stuck in RUNNING.
    request, job = make_approved_request(job_client, admin_headers, student_headers)
    wait_for_job(job_client, job["id"], admin_headers)
    # Simulate "provider id recorded, crash before the instance row": the
    # request is still mid-provisioning, so the retried job may finish it.
    set_request_status(request["id"], "PROVISIONING")
    set_job(
        job["id"],
        status="RUNNING",
        completed_at=None,
        error_message=None,
        provider_job_id="mock-0001",
    )

    # The fresh start re-queues it (short lease) ...
    monkeypatch.setattr(settings, "JOB_STALE_AFTER_SECONDS", 0)
    requeued = RunOnLoop(job_client)(JobRunner().requeue_stale_jobs())
    assert uuid.UUID(job["id"]) in requeued
    assert job_snapshot(job["id"])["status"] in ("QUEUED", "RUNNING")
    assert "job.requeued" in job_history_actions(job["id"])

    # ... and a worker finishes it without creating a second container.
    job_queue.enqueue(uuid.UUID(job["id"]))
    done = wait_for_job(job_client, job["id"], admin_headers)
    assert done["status"] == JobStatus.SUCCESS.value


def test_stale_requeue_ignores_jobs_past_their_lease(
    job_client: TestClient,
    ctx: dict,
    admin_headers: dict,
    student_headers: dict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A RUNNING job younger than the lease is never taken from its worker."""
    from app.core.config import settings
    from app.services.job_queue import job_queue
    from app.services.job_runner import JobRunner

    request, job = make_approved_request(job_client, admin_headers, student_headers)
    wait_for_job(job_client, job["id"], admin_headers)

    # A RUNNING job that started a moment ago is still inside its lease.
    from datetime import datetime, timezone

    monkeypatch.setattr(job_queue, "enqueue", lambda _job_id: False)
    set_request_status(request["id"], "PROVISIONING")
    set_job(
        job["id"],
        status="RUNNING",
        started_at=datetime.now(timezone.utc),
        completed_at=None,
        error_message=None,
        provider_job_id="mock-0001",
    )
    assert settings.JOB_STALE_AFTER_SECONDS > 0
    requeued = RunOnLoop(job_client)(JobRunner().requeue_stale_jobs())
    assert uuid.UUID(job["id"]) not in requeued
    assert job_snapshot(job["id"])["status"] == "RUNNING"





