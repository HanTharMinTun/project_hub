"""Student API tests for the instance request workflow.

Covers ``POST/GET/GET{id}/GET{id}/history/PATCH{id}/cancel`` on
``/api/v1/requests`` and the student-side business rules:

* only **active** specifications can be requested;
* a student only ever sees their **own** requests (someone else's is ``404``);
* validation of the request body;
* the specification snapshot is frozen at submission;
* every status change writes exactly one ``request_events`` row;
* pagination / filtering / search;
* cancellable statuses and the ``409`` on illegal transitions.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.models import InstanceRequest, RequestEvent
from tests.request_helpers import (  # noqa: F401 - fixtures are injected by name
    ADMIN_PASSWORD,
    SERVER_PREFIX,
    SPEC_PREFIX,
    admin_headers,
    ctx,
    db_run,
    other_headers,
    student_headers,
)

PREFIX = "rqtest-req"


def make_spec(
    client: TestClient, admin_headers: dict, suffix: str, **overrides
) -> dict:
    """Create an instance specification as the ADMIN."""
    body = {
        "name": f"{SPEC_PREFIX}-{suffix}",
        "instance_type": "CONTAINER",
        "cpu_cores": 2,
        "memory_mb": 2048,
        "storage_gb": 20,
        "description": "workflow test spec",
        "is_active": True,
    }
    body.update(overrides)
    r = client.post("/api/v1/specs", json=body, headers=admin_headers)
    assert r.status_code == 201, r.text
    return r.json()


def make_request(
    client: TestClient,
    headers: dict,
    spec_id: str,
    *,
    name: str | None = None,
    purpose: str = "bachelor thesis workload",
) -> dict:
    r = client.post(
        "/api/v1/requests",
        json={
            "spec_id": spec_id,
            "name": name or f"{PREFIX}-{uuid.uuid4().hex[:8]}",
            "purpose": purpose,
        },
        headers=headers,
    )
    assert r.status_code == 201, r.text
    return r.json()


def make_server(client: TestClient, admin_headers: dict, **overrides) -> dict:
    """Register a provisioning server as the ADMIN (used by the approval flow)."""
    body = {
        "name": f"{SERVER_PREFIX}-{uuid.uuid4().hex[:8]}",
        "provider_type": "DOCKER",
        "host": "10.10.10.10",
        "port": 2376,
    }
    body.update(overrides)
    r = client.post("/api/v1/servers", json=body, headers=admin_headers)
    assert r.status_code == 201, r.text
    return r.json()


# ======================================================================
# CREATE
# ======================================================================
def test_student_creates_request(
    client: TestClient, ctx: dict, admin_headers: dict, student_headers: dict
) -> None:
    spec = make_spec(client, admin_headers, uuid.uuid4().hex[:6])
    body = make_request(client, student_headers, spec["id"])

    assert body["status"] == "PENDING"
    assert body["user_id"] == str(ctx["student_id"])
    assert body["spec_id"] == spec["id"]
    assert body["purpose"] == "bachelor thesis workload"
    assert body["reviewed_by"] is None
    assert body["reviewed_at"] is None
    assert body["rejection_reason"] is None
    assert set(body) >= {
        "id", "user_id", "spec_id", "name", "purpose", "status",
        "reviewed_by", "reviewed_at", "rejection_reason", "spec_snapshot",
        "created_at", "updated_at",
    }


def test_snapshot_preserves_specification_values(
    client: TestClient, ctx: dict, admin_headers: dict, student_headers: dict
) -> None:
    spec = make_spec(
        client, admin_headers, uuid.uuid4().hex[:6], cpu_cores=4, memory_mb=4096
    )
    body = make_request(client, student_headers, spec["id"])

    snapshot = body["spec_snapshot"]
    assert snapshot["spec_id"] == spec["id"]
    assert snapshot["name"] == spec["name"]
    assert snapshot["instance_type"] == "CONTAINER"
    assert snapshot["cpu_cores"] == 4
    assert snapshot["memory_mb"] == 4096
    assert snapshot["storage_gb"] == 20
    assert snapshot["captured_at"]

    # Editing the catalogue afterwards must not rewrite the snapshot.
    updated = client.put(
        f"/api/v1/specs/{spec['id']}",
        json={
            "name": spec["name"],
            "instance_type": "CONTAINER",
            "cpu_cores": 16,
            "memory_mb": 16384,
            "storage_gb": 100,
            "description": "changed",
            "is_active": True,
        },
        headers=admin_headers,
    )
    assert updated.status_code == 200, updated.text

    again = client.get(f"/api/v1/requests/{body['id']}", headers=student_headers)
    assert again.status_code == 200
    assert again.json()["spec_snapshot"]["cpu_cores"] == 4
    assert again.json()["spec_snapshot"]["memory_mb"] == 4096


def test_cannot_request_inactive_spec(
    client: TestClient, ctx: dict, admin_headers: dict, student_headers: dict
) -> None:
    draft = make_spec(client, admin_headers, uuid.uuid4().hex[:6], is_active=False)
    r = client.post(
        "/api/v1/requests",
        json={"spec_id": draft["id"], "name": f"{PREFIX}-draft"},
        headers=student_headers,
    )
    assert r.status_code == 409, r.text
    assert r.json()["code"] == "spec_inactive"


def test_unknown_spec_is_404(
    client: TestClient, ctx: dict, student_headers: dict
) -> None:
    r = client.post(
        "/api/v1/requests",
        json={"spec_id": str(uuid.uuid4()), "name": f"{PREFIX}-missing"},
        headers=student_headers,
    )
    assert r.status_code == 404
    assert r.json()["code"] == "spec_not_found"


def test_duplicate_active_name_rejected(
    client: TestClient, ctx: dict, admin_headers: dict, student_headers: dict
) -> None:
    spec = make_spec(client, admin_headers, uuid.uuid4().hex[:6])
    name = f"{PREFIX}-same"
    make_request(client, student_headers, spec["id"], name=name)

    dup = client.post(
        "/api/v1/requests",
        json={"spec_id": spec["id"], "name": name},
        headers=student_headers,
    )
    assert dup.status_code == 409, dup.text
    assert dup.json()["code"] == "duplicate_active_request"


def test_duplicate_name_allowed_after_cancel(
    client: TestClient, ctx: dict, admin_headers: dict, student_headers: dict
) -> None:
    spec = make_spec(client, admin_headers, uuid.uuid4().hex[:6])
    name = f"{PREFIX}-reuse"
    first = make_request(client, student_headers, spec["id"], name=name)
    cancel = client.patch(
        f"/api/v1/requests/{first['id']}/cancel", headers=student_headers
    )
    assert cancel.status_code == 200, cancel.text

    again = client.post(
        "/api/v1/requests",
        json={"spec_id": spec["id"], "name": name},
        headers=student_headers,
    )
    assert again.status_code == 201, again.text


def test_different_students_may_reuse_name(
    client: TestClient,
    ctx: dict,
    admin_headers: dict,
    student_headers: dict,
    other_headers: dict,
) -> None:
    spec = make_spec(client, admin_headers, uuid.uuid4().hex[:6])
    name = f"{PREFIX}-shared"
    make_request(client, student_headers, spec["id"], name=name)
    r = client.post(
        "/api/v1/requests",
        json={"spec_id": spec["id"], "name": name},
        headers=other_headers,
    )
    assert r.status_code == 201, r.text


@pytest.mark.parametrize(
    "payload",
    [
        {"name": "", "purpose": "x"},
        {"name": "   ", "purpose": "x"},
        {"name": "a" * 101, "purpose": "x"},
        {"name": "ok", "purpose": "x" * 2001},
        {"name": "ok", "spec_id": "not-a-uuid"},
    ],
)
def test_create_validation(
    client: TestClient, ctx: dict, admin_headers: dict, student_headers: dict, payload
) -> None:
    spec = make_spec(client, admin_headers, uuid.uuid4().hex[:6])
    body = {"spec_id": spec["id"], **payload}
    r = client.post("/api/v1/requests", json=body, headers=student_headers)
    assert r.status_code == 422, r.text


def test_status_cannot_be_set_by_client(
    client: TestClient, ctx: dict, admin_headers: dict, student_headers: dict
) -> None:
    spec = make_spec(client, admin_headers, uuid.uuid4().hex[:6])
    r = client.post(
        "/api/v1/requests",
        json={
            "spec_id": spec["id"],
            "name": f"{PREFIX}-sneaky",
            "status": "APPROVED",
            "user_id": str(uuid.uuid4()),
        },
        headers=student_headers,
    )
    assert r.status_code == 201, r.text
    assert r.json()["status"] == "PENDING"
    assert r.json()["user_id"] == str(ctx["student_id"])


# ======================================================================
# READ / ISOLATION
# ======================================================================
def test_student_sees_only_own_requests(
    client: TestClient,
    ctx: dict,
    admin_headers: dict,
    student_headers: dict,
    other_headers: dict,
) -> None:
    spec = make_spec(client, admin_headers, uuid.uuid4().hex[:6])
    mine = make_request(client, student_headers, spec["id"])
    theirs = make_request(client, other_headers, spec["id"])

    listing = client.get(
        "/api/v1/requests", params={"limit": 100}, headers=student_headers
    )
    assert listing.status_code == 200
    ids = {item["id"] for item in listing.json()["items"]}
    assert mine["id"] in ids
    assert theirs["id"] not in ids
    assert all(
        item["user_id"] == str(ctx["student_id"])
        for item in listing.json()["items"]
    )


def test_other_students_request_is_404(
    client: TestClient,
    ctx: dict,
    admin_headers: dict,
    student_headers: dict,
    other_headers: dict,
) -> None:
    spec = make_spec(client, admin_headers, uuid.uuid4().hex[:6])
    theirs = make_request(client, other_headers, spec["id"])

    r1 = client.get(f"/api/v1/requests/{theirs['id']}", headers=student_headers)
    r2 = client.get(
        f"/api/v1/requests/{theirs['id']}/history", headers=student_headers
    )
    r3 = client.patch(
        f"/api/v1/requests/{theirs['id']}/cancel", headers=student_headers
    )
    assert [r1.status_code, r2.status_code, r3.status_code] == [404, 404, 404]
    assert r1.json()["code"] == "request_not_found"


def test_get_request_and_missing_404(
    client: TestClient, ctx: dict, admin_headers: dict, student_headers: dict
) -> None:
    spec = make_spec(client, admin_headers, uuid.uuid4().hex[:6])
    body = make_request(client, student_headers, spec["id"])

    ok = client.get(f"/api/v1/requests/{body['id']}", headers=student_headers)
    assert ok.status_code == 200 and ok.json()["id"] == body["id"]

    missing = client.get(
        f"/api/v1/requests/{uuid.uuid4()}", headers=student_headers
    )
    assert missing.status_code == 404
    assert missing.json()["code"] == "request_not_found"


# ======================================================================
# HISTORY
# ======================================================================
def test_submission_writes_an_event(
    client: TestClient, ctx: dict, admin_headers: dict, student_headers: dict
) -> None:
    spec = make_spec(client, admin_headers, uuid.uuid4().hex[:6])
    body = make_request(client, student_headers, spec["id"])

    history = client.get(
        f"/api/v1/requests/{body['id']}/history", headers=student_headers
    )
    assert history.status_code == 200, history.text
    items = history.json()["items"]
    assert len(items) == 1
    assert items[0]["old_status"] is None
    assert items[0]["new_status"] == "PENDING"
    assert items[0]["actor_id"] == str(ctx["student_id"])
    assert history.json()["pagination"]["total"] == 1


def test_every_transition_appends_one_event(
    client: TestClient, ctx: dict, admin_headers: dict, student_headers: dict
) -> None:
    """PENDING -> CANCELLED owns exactly one extra event (rule 5)."""
    make_server(client, admin_headers)
    spec = make_spec(client, admin_headers, uuid.uuid4().hex[:6])
    body = make_request(client, student_headers, spec["id"])

    client.patch(
        f"/api/v1/requests/{body['id']}/cancel",
        json={"comment": "changed project topic"},
        headers=student_headers,
    )

    history = client.get(
        f"/api/v1/requests/{body['id']}/history", headers=student_headers
    ).json()
    statuses = [(i["old_status"], i["new_status"]) for i in history["items"]]
    assert statuses == [(None, "PENDING"), ("PENDING", "CANCELLED")]
    assert history["items"][-1]["comment"] == "changed project topic"


def test_history_source_of_truth_in_database(
    client: TestClient, ctx: dict, admin_headers: dict, student_headers: dict
) -> None:
    spec = make_spec(client, admin_headers, uuid.uuid4().hex[:6])
    body = make_request(client, student_headers, spec["id"])

    async def _count(session) -> int:
        rows = (
            await session.execute(
                select(RequestEvent).where(
                    RequestEvent.request_id == uuid.UUID(body["id"])
                )
            )
        ).scalars().all()
        return len(rows)

    assert asyncio.run(db_run(_count)) == 1


# ======================================================================
# CANCEL
# ======================================================================
def test_student_cancels_pending_request(
    client: TestClient, ctx: dict, admin_headers: dict, student_headers: dict
) -> None:
    spec = make_spec(client, admin_headers, uuid.uuid4().hex[:6])
    body = make_request(client, student_headers, spec["id"])

    r = client.patch(f"/api/v1/requests/{body['id']}/cancel", headers=student_headers)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "CANCELLED"

    # Cancel is a real transition, not an implicit no-op.
    again = client.patch(
        f"/api/v1/requests/{body['id']}/cancel", headers=student_headers
    )
    assert again.status_code == 409
    assert again.json()["code"] == "invalid_status_transition"
    assert again.json()["details"]["current_status"] == "CANCELLED"
    assert again.json()["details"]["allowed_transitions"] == []


def test_cannot_cancel_after_approval_started(
    client: TestClient, ctx: dict, admin_headers: dict, student_headers: dict
) -> None:
    make_server(client, admin_headers)
    spec = make_spec(client, admin_headers, uuid.uuid4().hex[:6])
    body = make_request(client, student_headers, spec["id"])

    approved = client.post(
        f"/api/v1/admin/requests/{body['id']}/approve", headers=admin_headers
    )
    assert approved.status_code == 200, approved.text

    # Move it further along the machine directly in the database (as the
    # provisioning worker of a later stage would) and verify cancel is refused.
    async def _advance(session) -> None:
        row = await session.get(InstanceRequest, uuid.UUID(body["id"]))
        row.status = "PROVISIONING"
        await session.commit()

    asyncio.run(db_run(_advance))
    r = client.patch(f"/api/v1/requests/{body['id']}/cancel", headers=student_headers)
    assert r.status_code == 409
    assert r.json()["code"] == "invalid_status_transition"


def test_cancel_missing_is_404(
    client: TestClient, ctx: dict, student_headers: dict
) -> None:
    r = client.patch(f"/api/v1/requests/{uuid.uuid4()}/cancel", headers=student_headers)
    assert r.status_code == 404


# ======================================================================
# LIST: PAGINATION / FILTER / SEARCH
# ======================================================================
def test_pagination_metadata(
    client: TestClient, ctx: dict, admin_headers: dict, student_headers: dict
) -> None:
    spec = make_spec(client, admin_headers, uuid.uuid4().hex[:6])
    for _ in range(3):
        make_request(client, student_headers, spec["id"])

    page1 = client.get(
        "/api/v1/requests", params={"page": 1, "limit": 2}, headers=student_headers
    ).json()
    assert page1["pagination"] == {
        "page": 1,
        "limit": 2,
        "total": 3,
        "pages": 2,
        "has_next": True,
        "has_previous": False,
    }
    assert len(page1["items"]) == 2

    page2 = client.get(
        "/api/v1/requests", params={"page": 2, "limit": 2}, headers=student_headers
    ).json()
    assert len(page2["items"]) == 1
    assert page2["pagination"]["has_next"] is False
    assert page2["pagination"]["has_previous"] is True
    # Newest first, no overlap between pages.
    assert not {i["id"] for i in page1["items"]} & {i["id"] for i in page2["items"]}


@pytest.mark.parametrize(
    "params",
    [{"limit": 0}, {"limit": 101}, {"page": 0}, {"status": "NOT_A_STATUS"}],
)
def test_list_query_validation(
    client: TestClient, ctx: dict, student_headers: dict, params: dict
) -> None:
    r = client.get("/api/v1/requests", params=params, headers=student_headers)
    assert r.status_code == 422, r.text


def test_list_filters_by_status_and_spec(
    client: TestClient, ctx: dict, admin_headers: dict, student_headers: dict
) -> None:
    spec_a = make_spec(client, admin_headers, uuid.uuid4().hex[:6])
    spec_b = make_spec(client, admin_headers, uuid.uuid4().hex[:6])
    cancelled = make_request(client, student_headers, spec_a["id"])
    client.patch(f"/api/v1/requests/{cancelled['id']}/cancel", headers=student_headers)
    pending = make_request(client, student_headers, spec_b["id"])

    only_pending = client.get(
        "/api/v1/requests", params={"status": "PENDING", "limit": 100},
        headers=student_headers,
    ).json()["items"]
    assert {i["id"] for i in only_pending} == {pending["id"]}

    only_a = client.get(
        "/api/v1/requests", params={"spec_id": spec_a["id"], "limit": 100},
        headers=student_headers,
    ).json()["items"]
    assert {i["id"] for i in only_a} == {cancelled["id"]}
    assert all(i["status"] == "CANCELLED" for i in only_a)


def test_list_search_matches_name_purpose_and_spec(
    client: TestClient, ctx: dict, admin_headers: dict, student_headers: dict
) -> None:
    tag = uuid.uuid4().hex[:8]
    spec = make_spec(client, admin_headers, f"{tag}-searchable")
    named = make_request(
        client, student_headers, spec["id"], name=f"{PREFIX}-{tag}-alpha"
    )
    purposed = make_request(
        client, student_headers, spec["id"], purpose=f"needs {tag} workload"
    )

    by_name = client.get(
        "/api/v1/requests", params={"search": f"{tag}-alpha"}, headers=student_headers
    ).json()["items"]
    assert [i["id"] for i in by_name] == [named["id"]]

    by_purpose = client.get(
        "/api/v1/requests",
        params={"search": f"needs {tag}"},
        headers=student_headers,
    ).json()["items"]
    assert purposed["id"] in {i["id"] for i in by_purpose}

    by_spec = client.get(
        "/api/v1/requests",
        params={"search": f"{SPEC_PREFIX}-{tag}"},
        headers=student_headers,
    ).json()["items"]
    assert {named["id"], purposed["id"]} <= {i["id"] for i in by_spec}


# ======================================================================
# PERMISSIONS
# ======================================================================
@pytest.mark.parametrize("method", ["post", "get", "get_one", "history", "cancel"])
def test_admin_forbidden_on_student_api(
    client: TestClient,
    ctx: dict,
    admin_headers: dict,
    student_headers: dict,
    method: str,
) -> None:
    """These routes are STUDENT-only - an ADMIN is refused with 403."""
    spec = make_spec(client, admin_headers, uuid.uuid4().hex[:6])
    existing = make_request(client, student_headers, spec["id"])

    if method == "post":
        r = client.post(
            "/api/v1/requests",
            json={"spec_id": spec["id"], "name": f"{PREFIX}-admin"},
            headers=admin_headers,
        )
    elif method == "get":
        r = client.get("/api/v1/requests", headers=admin_headers)
    elif method == "get_one":
        r = client.get(f"/api/v1/requests/{existing['id']}", headers=admin_headers)
    elif method == "history":
        r = client.get(
            f"/api/v1/requests/{existing['id']}/history", headers=admin_headers
        )
    else:
        r = client.patch(
            f"/api/v1/requests/{existing['id']}/cancel", headers=admin_headers
        )

    assert r.status_code == 403, r.text
    assert r.json()["code"] == "student_required"


def test_anonymous_is_401(client: TestClient) -> None:
    rid = uuid.uuid4()
    assert client.get("/api/v1/requests").status_code == 401
    assert client.get(f"/api/v1/requests/{rid}").status_code == 401
    assert client.get(f"/api/v1/requests/{rid}/history").status_code == 401
    assert client.patch(f"/api/v1/requests/{rid}/cancel").status_code == 401
    r = client.post("/api/v1/requests", json={"spec_id": str(rid), "name": "x"})
    assert r.status_code == 401
