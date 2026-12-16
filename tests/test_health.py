"""Tests for the health endpoints and root route."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.core.config import settings
from app.main import app


def test_root(client: TestClient) -> None:
    response = client.get("/")
    assert response.status_code == 200
    body = response.json()
    assert body["name"]
    assert body["health"] == "/api/v1/health"


def test_health_liveness_only(client: TestClient) -> None:
    """Pure liveness probe must not touch the database."""
    response = client.get("/api/v1/health", params={"include_dependencies": "false"})
    assert response.status_code == 200

    body = response.json()
    assert body["status"] == "ok"
    assert body["environment"] == "test"
    assert body["dependencies"] == {}
    assert {"app_name", "version", "environment", "status"} <= body.keys()


def test_health_response_schema(client: TestClient) -> None:
    response = client.get("/api/v1/health", params={"include_dependencies": "false"})
    body = response.json()
    assert isinstance(body["app_name"], str)
    assert isinstance(body["version"], str)


def test_health_with_database_dependency(client: TestClient) -> None:
    """Readiness probe reports the database dependency status.

    Returns ``ok`` when credentials are valid, ``degraded`` otherwise - both
    are valid HTTP 200 responses; we assert the shape only.
    """
    response = client.get("/api/v1/health")
    assert response.status_code == 200

    body = response.json()
    assert body["status"] in {"ok", "degraded"}
    assert "database" in body["dependencies"]
    assert body["dependencies"]["database"]["status"] in {"ok", "unavailable"}


def test_openapi_available() -> None:
    """Both health routes are documented in the OpenAPI schema."""
    with TestClient(app) as test_client:
        schema = test_client.get("/openapi.json").json()
    assert "/api/v1/health" in schema["paths"]
    assert "/api/v1/health/database" in schema["paths"]


def test_database_health_endpoint(client: TestClient) -> None:
    """``GET /api/v1/health/database`` performs a real round-trip."""
    response = client.get("/api/v1/health/database")
    assert response.status_code == 200

    body = response.json()
    assert body["status"] == "ok"
    assert body["database"] == settings.POSTGRES_DB
    assert body["user"] == settings.POSTGRES_USER
    assert body["expected_tables"] == 8
    assert body["missing_tables"] == []
    assert set(body["existing_tables"]) >= {
        "users",
        "servers",
        "instance_specs",
        "instance_requests",
        "request_events",
        "provisioning_jobs",
        "instances",
        "audit_logs",
    }
    assert body["latency_ms"] >= 0

