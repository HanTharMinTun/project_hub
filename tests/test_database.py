"""Database tests: connectivity, schema shape, queries and relationships.

These run against the real ``project_hub`` database.  Requirements are stated in
the stage brief: verify connectivity, verify all eight tables exist, and test
basic queries.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import inspect, select, text

from app.db.base import Base
from app.db.session import check_database_connection
from app.models import (
    AuditLog,
    Instance,
    InstanceRequest,
    InstanceSpec,
    ProvisioningJob,
    RequestEvent,
    Server,
    User,
)

EXPECTED_TABLES = {
    "users",
    "servers",
    "instance_specs",
    "instance_requests",
    "request_events",
    "provisioning_jobs",
    "instances",
    "audit_logs",
}


# ----------------------------------------------------------------------
# 1. Connectivity
# ----------------------------------------------------------------------
async def test_database_connectivity() -> None:
    """A ``SELECT 1`` round-trip must succeed."""
    assert await check_database_connection() is True


async def test_database_identity_is_project_hub(db_session) -> None:
    row = (
        await db_session.execute(
            text("SELECT current_database() AS db, current_user AS usr")
        )
    ).mappings().one()
    assert row["db"] == "project_hub"
    assert row["usr"] == "project_hub_user"


# ----------------------------------------------------------------------
# 2. All eight tables exist
# ----------------------------------------------------------------------
async def test_all_eight_tables_exist(db_session) -> None:
    from app.core.config import settings

    schema = settings.DB_SCHEMA or "public"
    rows = (
        await db_session.execute(
            text(
                "SELECT tablename FROM pg_tables "
                "WHERE schemaname = :schema AND tablename <> 'alembic_version'"
            ),
            {"schema": schema},
        )
    ).scalars().all()
    assert EXPECTED_TABLES <= set(rows)
    assert len(set(rows) & EXPECTED_TABLES) == 8


def test_orm_metadata_matches_eight_tables() -> None:
    """The eight original tables are mapped, plus only ``refresh_tokens``."""
    mapped = set(Base.metadata.tables)
    assert EXPECTED_TABLES <= mapped
    # Authentication added exactly one new table; no other drift is allowed.
    assert mapped - EXPECTED_TABLES == {"refresh_tokens"}


# ----------------------------------------------------------------------
# 3. Basic queries through the async session
# ----------------------------------------------------------------------
@pytest.mark.parametrize(
    "model",
    [
        User,
        Server,
        InstanceSpec,
        InstanceRequest,
        RequestEvent,
        ProvisioningJob,
        Instance,
        AuditLog,
    ],
)
async def test_simple_select_on_every_table(db_session, model) -> None:
    """``SELECT`` against each mapped table executes without errors."""
    result = await db_session.execute(select(model).limit(1))
    result.scalars().all()  # rows may be empty; the query must still work.


async def test_reflected_columns_match_models(db_session) -> None:
    """Spot-check column types/constraints the models must preserve."""

    def _inspect(sync_session) -> dict:
        bind = sync_session.get_bind()
        insp = inspect(bind)
        return {table: insp.get_columns(table) for table in EXPECTED_TABLES}

    columns = await db_session.run_sync(_inspect)

    users = {col["name"]: col for col in columns["users"]}
    assert users["id"]["nullable"] is False
    assert "gen_random_uuid()" in str(users["id"]["default"])
    assert users["role"]["nullable"] is False  # role has no server default

    instances = {col["name"]: col for col in columns["instances"]}
    assert instances["status"]["default"] is not None
    assert instances["request_id"]["nullable"] is False



# ----------------------------------------------------------------------
# 4. Relationships + constraints (write inside a rolled-back transaction)
# ----------------------------------------------------------------------
async def _seed(db_session) -> dict[str, object]:
    """Create a minimal connected graph, flushed but never committed."""
    suffix = uuid.uuid4().hex[:8]
    admin = User(
        username=f"admin_{suffix}",
        email=f"admin_{suffix}@uni.test",
        password_hash="x",
        full_name="Admin User",
        role="ADMIN",
    )
    spec = InstanceSpec(
        name=f"small-{suffix}",
        instance_type="CONTAINER",
        cpu_cores=1,
        memory_mb=512,
        storage_gb=5,
    )
    server = Server(
        name=f"docker-{suffix}",
        provider_type="DOCKER",
        host="127.0.0.1",
        port=2376,
        status="ONLINE",
    )
    db_session.add_all([admin, spec, server])
    await db_session.flush()

    request = InstanceRequest(
        user_id=admin.id,
        spec_id=spec.id,
        name=f"proj-{suffix}",
        spec_snapshot={"cpu_cores": 1},
    )
    db_session.add(request)
    await db_session.flush()

    event = RequestEvent(
        request_id=request.id, actor_id=admin.id, new_status="PENDING"
    )
    job = ProvisioningJob(
        request_id=request.id, server_id=server.id, operation="CREATE"
    )
    db_session.add_all([event, job])
    await db_session.flush()
    return {
        "admin": admin,
        "spec": spec,
        "server": server,
        "request": request,
        "event": event,
        "job": job,
    }


async def test_insert_and_select_round_trip(db_session) -> None:
    data = await _seed(db_session)
    request = data["request"]

    fetched = (
        await db_session.execute(
            select(InstanceRequest).where(InstanceRequest.id == request.id)
        )
    ).scalar_one()

    assert fetched.name == request.name
    # Server-side defaults were applied by PostgreSQL.
    assert fetched.status == "PENDING"
    assert fetched.spec_snapshot == {"cpu_cores": 1}
    assert fetched.created_at is not None and fetched.id is not None


async def test_relationships_traverse_foreign_keys(db_session) -> None:
    data = await _seed(db_session)
    request, admin, spec, server = (
        data["request"],
        data["admin"],
        data["spec"],
        data["server"],
    )

    # Child -> parent
    assert request.user.id == admin.id
    assert request.spec.id == spec.id
    assert data["event"].request.id == request.id
    assert data["job"].request.id == request.id
    assert data["job"].server.id == server.id

    # Parent -> children (explicit selects, equivalent to lazy relationship loads)
    parent_requests = (
        await db_session.execute(
            select(InstanceRequest.id).where(InstanceRequest.user_id == admin.id)
        )
    ).scalars().all()
    assert request.id in set(parent_requests)

    spec_requests = (
        await db_session.execute(
            select(InstanceRequest.id).where(InstanceRequest.spec_id == spec.id)
        )
    ).scalars().all()
    assert request.id in set(spec_requests)

    events = (
        await db_session.execute(
            select(RequestEvent).where(RequestEvent.request_id == request.id)
        )
    ).scalars().all()
    jobs = (
        await db_session.execute(
            select(ProvisioningJob).where(ProvisioningJob.request_id == request.id)
        )
    ).scalars().all()
    assert {e.id for e in events} == {data["event"].id}
    assert {j.id for j in jobs} == {data["job"].id}


async def test_check_constraints_are_enforced(db_session) -> None:
    """Invalid enum values must be rejected by the database CHECK constraint."""
    from sqlalchemy.exc import IntegrityError

    db_session.add(
        User(
            username=f"bad_{uuid.uuid4().hex[:6]}",
            email=f"bad_{uuid.uuid4().hex[:6]}@uni.test",
            password_hash="x",
            full_name="Bad Role",
            role="SUPERUSER",  # not in users_role_check
        )
    )
    with pytest.raises(IntegrityError):
        await db_session.flush()
    await db_session.rollback()
