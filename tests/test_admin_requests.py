"""Admin review API tests for the instance request workflow.

Covers ``/api/v1/admin/requests``:

* listing / filtering / pagination across every student;
* approval: status change **and** provisioning job in one transaction, with a
  frozen snapshot, an ``approve`` event and an audit entry;
* duplicate approval is refused (``409 duplicate_approval``);
* rejection requires a reason (``422``) and stores it on request + event;
* status-transition validation (``409 invalid_status_transition``);
* transaction atomicity - a failing approval leaves *nothing* behind;
* role guards (``403`` for students, ``401`` anonymous).
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.models import AuditLog, ProvisioningJob, RequestEvent, Server
from app.models.enums import JobOperation, JobStatus
from tests.request_helpers import (  # noqa: F401 - fixtures are injected by name
    admin_headers,
    ctx,
    db_run,
    other_headers,
    student_headers,
)
from tests.test_requests import make_request, make_server, make_spec


async def _count_jobs(session, request_id: str) -> int:
    return int(
        (
            await session.execute(
                select(func.count())
                .select_from(ProvisioningJob)
                .where(ProvisioningJob.request_id == uuid.UUID(request_id))
            )
        ).scalar_one()
    )



# ======================================================================
# LIST / GET
# ======================================================================
def test_admin_lists_every_students_requests(
    client: TestClient,
    ctx: dict,
    admin_headers: dict,
    student_headers: dict,
    other_headers: dict,
) -> None:
    spec = make_spec(client, admin_headers, uuid.uuid4().hex[:6])
    mine = make_request(client, student_headers, spec["id"])
    theirs = make_request(client, other_headers, spec["id"])

    r = client.get(
        "/api/v1/admin/requests", params={"limit": 100}, headers=admin_headers
    )
    assert r.status_code == 200, r.text
    ids = {item["id"] for item in r.json()["items"]}
    assert {mine["id"], theirs["id"]} <= ids


def test_admin_filters_by_student_status_and_spec(
    client: TestClient,
    ctx: dict,
    admin_headers: dict,
    student_headers: dict,
    other_headers: dict,
) -> None:
    spec = make_spec(client, admin_headers, uuid.uuid4().hex[:6])
    mine = make_request(client, student_headers, spec["id"])
    make_request(client, other_headers, spec["id"])

    by_student = client.get(
        "/api/v1/admin/requests",
        params={"user_id": str(ctx["student_id"]), "limit": 100},
        headers=admin_headers,
    ).json()["items"]
    assert {i["id"] for i in by_student} == {mine["id"]}

    by_status = client.get(
        "/api/v1/admin/requests",
        params={"status": "PENDING", "spec_id": spec["id"], "limit": 100},
        headers=admin_headers,
    )
    assert by_status.status_code == 200
    items = by_status.json()["items"]
    assert all(i["status"] == "PENDING" for i in items)
    assert all(i["spec_id"] == spec["id"] for i in items)


def test_admin_list_pagination_and_validation(
    client: TestClient, ctx: dict, admin_headers: dict, student_headers: dict
) -> None:
    spec = make_spec(client, admin_headers, uuid.uuid4().hex[:6])
    for _ in range(3):
        make_request(client, student_headers, spec["id"])

    page = client.get(
        "/api/v1/admin/requests",
        params={"page": 1, "limit": 2, "user_id": str(ctx["student_id"])},
        headers=admin_headers,
    ).json()
    assert page["pagination"]["total"] == 3
    assert page["pagination"]["pages"] == 2
    assert len(page["items"]) == 2

    for params in ({"limit": 0}, {"limit": 101}, {"page": 0}):
        r = client.get(
            "/api/v1/admin/requests", params=params, headers=admin_headers
        )
        assert r.status_code == 422, params


def test_admin_gets_any_request_and_history(
    client: TestClient,
    ctx: dict,
    admin_headers: dict,
    other_headers: dict,
) -> None:
    spec = make_spec(client, admin_headers, uuid.uuid4().hex[:6])
    theirs = make_request(client, other_headers, spec["id"])

    got = client.get(f"/api/v1/admin/requests/{theirs['id']}", headers=admin_headers)
    assert got.status_code == 200 and got.json()["id"] == theirs["id"]

    history = client.get(
        f"/api/v1/admin/requests/{theirs['id']}/history", headers=admin_headers
    )
    assert history.status_code == 200
    assert history.json()["items"][0]["new_status"] == "PENDING"

    missing = client.get(
        f"/api/v1/admin/requests/{uuid.uuid4()}", headers=admin_headers
    )
    assert missing.status_code == 404


# ======================================================================
# APPROVE
# ======================================================================
def test_approve_creates_job_event_and_snapshot(
    client: TestClient, ctx: dict, admin_headers: dict, student_headers: dict
) -> None:
    server = make_server(client, admin_headers)
    spec = make_spec(client, admin_headers, uuid.uuid4().hex[:6], cpu_cores=2)
    body = make_request(client, student_headers, spec["id"])

    r = client.post(
        f"/api/v1/admin/requests/{body['id']}/approve",
        json={"comment": "looks good"},
        headers=admin_headers,
    )
    assert r.status_code == 200, r.text
    approved = r.json()
    assert approved["status"] == "APPROVED"
    assert approved["reviewed_by"] == str(ctx["admin_id"])
    assert approved["reviewed_at"] is not None
    assert approved["rejection_reason"] is None
    assert approved["spec_snapshot"]["cpu_cores"] == 2

    async def _load(session):
        jobs = (
            await session.execute(
                select(ProvisioningJob).where(
                    ProvisioningJob.request_id == uuid.UUID(body["id"])
                )
            )
        ).scalars().all()
        events = (
            await session.execute(
                select(RequestEvent)
                .where(RequestEvent.request_id == uuid.UUID(body["id"]))
                .order_by(RequestEvent.created_at)
            )
        ).scalars().all()
        audits = (
            await session.execute(
                select(AuditLog.action).where(
                    AuditLog.entity_id == uuid.UUID(body["id"])
                )
            )
        ).scalars().all()
        return jobs, events, list(audits)

    jobs, events, audits = asyncio.run(db_run(_load))
    assert len(jobs) == 1
    job = jobs[0]
    assert job.operation == JobOperation.CREATE.value
    assert job.status == JobStatus.QUEUED.value
    assert str(job.server_id) == server["id"]
    assert job.started_at is None and job.completed_at is None

    assert [(e.old_status, e.new_status) for e in events] == [
        (None, "PENDING"),
        ("PENDING", "APPROVED"),
    ]
    assert events[-1].comment == "looks good"
    assert str(events[-1].actor_id) == str(ctx["admin_id"])
    assert "request.approved" in audits


def test_approve_without_body_auto_selects_server(
    client: TestClient, ctx: dict, admin_headers: dict, student_headers: dict
) -> None:
    make_server(client, admin_headers)
    spec = make_spec(client, admin_headers, uuid.uuid4().hex[:6])
    body = make_request(client, student_headers, spec["id"])

    r = client.post(
        f"/api/v1/admin/requests/{body['id']}/approve", headers=admin_headers
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "APPROVED"


def test_approve_prefers_online_server(
    client: TestClient, ctx: dict, admin_headers: dict, student_headers: dict
) -> None:
    make_server(client, admin_headers)  # OFFLINE by default
    online = make_server(client, admin_headers, host="10.10.10.77")
    spec = make_spec(client, admin_headers, uuid.uuid4().hex[:6])
    body = make_request(client, student_headers, spec["id"])

    # Mark the second server ONLINE directly in the database.
    async def _online(session) -> None:
        row = await session.get(Server, uuid.UUID(online["id"]))
        row.status = "ONLINE"
        await session.commit()

    asyncio.run(db_run(_online))

    r = client.post(
        f"/api/v1/admin/requests/{body['id']}/approve", headers=admin_headers
    )
    assert r.status_code == 200, r.text

    async def _job_server(session):
        return (
            await session.execute(
                select(ProvisioningJob.server_id).where(
                    ProvisioningJob.request_id == uuid.UUID(body["id"])
                )
            )
        ).scalar_one()

    assert str(asyncio.run(db_run(_job_server))) == online["id"]


def test_approve_with_pinned_server(
    client: TestClient, ctx: dict, admin_headers: dict, student_headers: dict
) -> None:
    make_server(client, admin_headers)  # decoy
    pinned = make_server(client, admin_headers, host="10.10.10.99")
    spec = make_spec(client, admin_headers, uuid.uuid4().hex[:6])
    body = make_request(client, student_headers, spec["id"])

    r = client.post(
        f"/api/v1/admin/requests/{body['id']}/approve",
        json={"server_id": pinned["id"]},
        headers=admin_headers,
    )
    assert r.status_code == 200, r.text

    async def _job_server(session):
        return (
            await session.execute(
                select(ProvisioningJob.server_id).where(
                    ProvisioningJob.request_id == uuid.UUID(body["id"])
                )
            )
        ).scalar_one()

    assert str(asyncio.run(db_run(_job_server))) == pinned["id"]


def test_approve_with_unknown_server_is_404(
    client: TestClient, ctx: dict, admin_headers: dict, student_headers: dict
) -> None:
    spec = make_spec(client, admin_headers, uuid.uuid4().hex[:6])
    body = make_request(client, student_headers, spec["id"])

    r = client.post(
        f"/api/v1/admin/requests/{body['id']}/approve",
        json={"server_id": str(uuid.uuid4())},
        headers=admin_headers,
    )
    assert r.status_code == 404, r.text
    assert r.json()["code"] == "server_not_found"

    current = client.get(
        f"/api/v1/admin/requests/{body['id']}", headers=admin_headers
    ).json()
    assert current["status"] == "PENDING"
    assert asyncio.run(db_run(lambda s: _count_jobs(s, body["id"]))) == 0
def test_cannot_approve_a_deactivated_spec(
    client: TestClient, ctx: dict, admin_headers: dict, student_headers: dict
) -> None:
    """A spec deactivated after submission blocks approval; nothing is written."""
    make_server(client, admin_headers)
    spec = make_spec(client, admin_headers, uuid.uuid4().hex[:6])
    body = make_request(client, student_headers, spec["id"])

    # ADMIN takes the specification off the catalogue while it awaits review.
    off = client.patch(
        f"/api/v1/specs/{spec['id']}/status",
        json={"is_active": False},
        headers=admin_headers,
    )
    assert off.status_code == 200, off.text

    r = client.post(
        f"/api/v1/admin/requests/{body['id']}/approve", headers=admin_headers
    )
    assert r.status_code == 409, r.text
    assert r.json()["code"] == "spec_inactive"

    # The rejected approval left the request untouched: no status change,
    # no reviewer, no provisioning job, no extra event.
    current = client.get(
        f"/api/v1/admin/requests/{body['id']}", headers=admin_headers
    ).json()
    assert current["status"] == "PENDING"
    assert current["reviewed_by"] is None
    assert asyncio.run(db_run(lambda s: _count_jobs(s, body["id"]))) == 0

    async def _events(session) -> int:
        return int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(RequestEvent)
                    .where(RequestEvent.request_id == uuid.UUID(body["id"]))
                )
            ).scalar_one()
        )

    assert asyncio.run(db_run(_events)) == 1  # only the submission event


def test_approval_rolls_back_when_job_creation_fails(
    client: TestClient,
    ctx: dict,
    admin_headers: dict,
    student_headers: dict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Atomicity (rule 7): a failure while writing the job undoes the status change."""
    from app.repositories.provisioning_job import ProvisioningJobRepository

    make_server(client, admin_headers)
    spec = make_spec(client, admin_headers, uuid.uuid4().hex[:6])
    body = make_request(client, student_headers, spec["id"])

    async def _boom(self, *args, **kwargs):
        raise RuntimeError("simulated provisioning queue outage")

    monkeypatch.setattr(ProvisioningJobRepository, "create_job", _boom)

    with pytest.raises(RuntimeError):
        client.post(
            f"/api/v1/admin/requests/{body['id']}/approve", headers=admin_headers
        )

    # Business rule 7: the status change was rolled back with the failed job.
    current = client.get(
        f"/api/v1/admin/requests/{body['id']}", headers=admin_headers
    ).json()
    assert current["status"] == "PENDING"
    assert current["reviewed_by"] is None
    assert asyncio.run(db_run(lambda s: _count_jobs(s, body["id"]))) == 0





def test_approve_without_available_server_rolls_back(
    client: TestClient, ctx: dict, admin_headers: dict, student_headers: dict
) -> None:
    """Approval is atomic: no server -> no status change, no event, no job."""
    # The isolated test schema starts without servers, so auto-selection fails.
    spec = make_spec(client, admin_headers, uuid.uuid4().hex[:6])
    body = make_request(client, student_headers, spec["id"])

    r = client.post(
        f"/api/v1/admin/requests/{body['id']}/approve", headers=admin_headers
    )
    assert r.status_code == 409, r.text
    assert r.json()["code"] == "provisioning_unavailable"

    current = client.get(
        f"/api/v1/admin/requests/{body['id']}", headers=admin_headers
    ).json()
    assert current["status"] == "PENDING"
    assert current["reviewed_by"] is None

    async def _event_count(session) -> int:
        return int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(RequestEvent)
                    .where(RequestEvent.request_id == uuid.UUID(body["id"]))
                )
            ).scalar_one()
        )

    assert asyncio.run(db_run(_event_count)) == 1  # only the submission event
    assert asyncio.run(db_run(lambda s: _count_jobs(s, body["id"]))) == 0


def test_duplicate_approval_is_refused(
    client: TestClient, ctx: dict, admin_headers: dict, student_headers: dict
) -> None:
    make_server(client, admin_headers)
    spec = make_spec(client, admin_headers, uuid.uuid4().hex[:6])
    body = make_request(client, student_headers, spec["id"])
    url = f"/api/v1/admin/requests/{body['id']}/approve"

    first = client.post(url, headers=admin_headers)
    assert first.status_code == 200, first.text

    second = client.post(url, headers=admin_headers)
    assert second.status_code == 409, second.text
    assert second.json()["code"] == "duplicate_approval"
    assert second.json()["details"]["current_status"] == "APPROVED"

    # Exactly one job, exactly one approve event.
    assert asyncio.run(db_run(lambda s: _count_jobs(s, body["id"]))) == 1

    async def _approve_events(session) -> int:
        return int(
            (
                await session.execute(
                    select(func.count())
                    .select_from(RequestEvent)
                    .where(
                        RequestEvent.request_id == uuid.UUID(body["id"]),
                        RequestEvent.new_status == "APPROVED",
                    )
                )
            ).scalar_one()
        )

    assert asyncio.run(db_run(_approve_events)) == 1


def test_cannot_approve_rejected_or_cancelled_request(
    client: TestClient, ctx: dict, admin_headers: dict, student_headers: dict
) -> None:
    make_server(client, admin_headers)
    spec = make_spec(client, admin_headers, uuid.uuid4().hex[:6])

    rejected = make_request(client, student_headers, spec["id"])
    client.post(
        f"/api/v1/admin/requests/{rejected['id']}/reject",
        json={"reason": "not eligible"},
        headers=admin_headers,
    )

    cancelled = make_request(client, student_headers, spec["id"])
    client.patch(
        f"/api/v1/requests/{cancelled['id']}/cancel", headers=student_headers
    )

    for request_id in (rejected["id"], cancelled["id"]):
        r = client.post(
            f"/api/v1/admin/requests/{request_id}/approve", headers=admin_headers
        )
        assert r.status_code == 409, r.text
        assert r.json()["code"] == "invalid_status_transition"


# ======================================================================
# REJECT
# ======================================================================
def test_reject_stores_reason_on_request_and_event(
    client: TestClient, ctx: dict, admin_headers: dict, student_headers: dict
) -> None:
    spec = make_spec(client, admin_headers, uuid.uuid4().hex[:6])
    body = make_request(client, student_headers, spec["id"])
    reason = "  Quota for this semester is exhausted.  "

    r = client.post(
        f"/api/v1/admin/requests/{body['id']}/reject",
        json={"reason": reason},
        headers=admin_headers,
    )
    assert r.status_code == 200, r.text
    rejected = r.json()
    assert rejected["status"] == "REJECTED"
    assert rejected["rejection_reason"] == reason.strip()
    assert rejected["reviewed_by"] == str(ctx["admin_id"])
    assert rejected["reviewed_at"] is not None
    # The snapshot survives a rejection untouched.
    assert rejected["spec_snapshot"]["spec_id"] == spec["id"]

    history = client.get(
        f"/api/v1/admin/requests/{body['id']}/history", headers=admin_headers
    ).json()["items"]
    assert [(e["old_status"], e["new_status"]) for e in history] == [
        (None, "PENDING"),
        ("PENDING", "REJECTED"),
    ]
    assert history[-1]["comment"] == reason.strip()

    # A rejection never enqueues provisioning work.
    assert asyncio.run(db_run(lambda s: _count_jobs(s, body["id"]))) == 0


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"reason": ""},
        {"reason": "   "},
        {"reason": "x" * 2001},
    ],
)
def test_reject_requires_a_reason(
    client: TestClient, ctx: dict, admin_headers: dict, student_headers: dict, payload
) -> None:
    spec = make_spec(client, admin_headers, uuid.uuid4().hex[:6])
    body = make_request(client, student_headers, spec["id"])

    r = client.post(
        f"/api/v1/admin/requests/{body['id']}/reject",
        json=payload,
        headers=admin_headers,
    )
    assert r.status_code == 422, r.text

    current = client.get(
        f"/api/v1/admin/requests/{body['id']}", headers=admin_headers
    ).json()
    assert current["status"] == "PENDING"
    assert current["rejection_reason"] is None


def test_cannot_reject_an_approved_request(
    client: TestClient, ctx: dict, admin_headers: dict, student_headers: dict
) -> None:
    make_server(client, admin_headers)
    spec = make_spec(client, admin_headers, uuid.uuid4().hex[:6])
    body = make_request(client, student_headers, spec["id"])
    client.post(f"/api/v1/admin/requests/{body['id']}/approve", headers=admin_headers)

    r = client.post(
        f"/api/v1/admin/requests/{body['id']}/reject",
        json={"reason": "changed my mind"},
        headers=admin_headers,
    )
    assert r.status_code == 409, r.text
    assert r.json()["code"] == "duplicate_approval"

    # The approval is untouched.
    current = client.get(
        f"/api/v1/admin/requests/{body['id']}", headers=admin_headers
    ).json()
    assert current["status"] == "APPROVED"
    assert current["rejection_reason"] is None


def test_reject_missing_request_is_404(
    client: TestClient, ctx: dict, admin_headers: dict
) -> None:
    r = client.post(
        f"/api/v1/admin/requests/{uuid.uuid4()}/reject",
        json={"reason": "nope"},
        headers=admin_headers,
    )
    assert r.status_code == 404


# ======================================================================
# PERMISSIONS
# ======================================================================
@pytest.mark.parametrize(
    "method", ["list", "get", "history", "approve", "reject"]
)
def test_student_forbidden_on_admin_api(
    client: TestClient,
    ctx: dict,
    admin_headers: dict,
    student_headers: dict,
    method: str,
) -> None:
    make_server(client, admin_headers)
    spec = make_spec(client, admin_headers, uuid.uuid4().hex[:6])
    body = make_request(client, student_headers, spec["id"])
    base = f"/api/v1/admin/requests/{body['id']}"

    if method == "list":
        r = client.get("/api/v1/admin/requests", headers=student_headers)
    elif method == "get":
        r = client.get(base, headers=student_headers)
    elif method == "history":
        r = client.get(f"{base}/history", headers=student_headers)
    elif method == "approve":
        r = client.post(f"{base}/approve", headers=student_headers)
    else:
        r = client.post(
            f"{base}/reject", json={"reason": "x"}, headers=student_headers
        )

    assert r.status_code == 403, r.text
    assert r.json()["code"] == "admin_required"

    # The student could not approve their own request either.
    current = client.get(f"/api/v1/requests/{body['id']}", headers=student_headers)
    assert current.json()["status"] == "PENDING"


def test_anonymous_forbidden_on_admin_api(client: TestClient) -> None:
    rid = uuid.uuid4()
    assert client.get("/api/v1/admin/requests").status_code == 401
    assert client.get(f"/api/v1/admin/requests/{rid}").status_code == 401
    assert client.post(f"/api/v1/admin/requests/{rid}/approve").status_code == 401
    r = client.post(f"/api/v1/admin/requests/{rid}/reject", json={"reason": "x"})
    assert r.status_code == 401
