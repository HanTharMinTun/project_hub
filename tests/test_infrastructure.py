"""Provider-client tests for the Docker Engine and Proxmox VE integrations.

The HTTP transport is mocked with ``httpx.MockTransport`` - no Docker daemon or
Proxmox host is contacted.  What is exercised is the real request/response
mapping and, crucially, the idempotency contract the background workers rely on:

* ``create_instance`` never creates a second resource with the same name;
* ``find_instance_by_name`` requires an exact name (Docker filters are
  substring matches);
* ``delete_instance`` treats "already gone" (404) as success;
* errors surface as :class:`InfrastructureError`, never as raw httpx errors.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from app.infrastructure.base import InfrastructureError
from app.infrastructure.docker_client import DockerProviderClient
from app.infrastructure.proxmox_client import ProxmoxProviderClient


def _bind(client: Any, handler, *, base: str | None = None) -> None:
    """Give a provider client a MockTransport-backed ``httpx.AsyncClient``."""
    if base is None:
        base = (
            client._base_url()
            if hasattr(client, "_base_url")
            else "https://10.0.0.2:8006/api2/json"
        )
    client._client = httpx.AsyncClient(
        base_url=base, transport=httpx.MockTransport(handler)
    )


# ======================================================================
# Docker
# ======================================================================
def _container(container_id: str, name: str, status: str = "running") -> dict:
    return {
        "Id": container_id,
        "Name": f"/{name}",
        "Config": {"Hostname": name},
        "State": {"Status": status, "Running": status == "running"},
        "NetworkSettings": {"Networks": {"bridge": {"IPAddress": "172.17.0.2"}}},
    }


@pytest.mark.asyncio
async def test_docker_create_is_idempotent_and_maps_fields() -> None:
    calls: list[tuple[str, str]] = []
    containers: dict[str, dict] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        path = request.url.path
        if path.endswith("/containers/json"):
            return httpx.Response(
                200,
                json=[
                    {"Id": cid, "Names": [f"/{c['Name'].lstrip('/')}"]}
                    for cid, c in containers.items()
                ],
            )
        if path.endswith("/containers/create"):
            body = json.loads(request.content)
            assert body["HostConfig"]["Memory"] == 2048 * 1024 * 1024
            assert body["HostConfig"]["NanoCpus"] == 2_000_000_000
            cid = "abcdef0123456789"
            containers[cid] = _container(
                cid, request.url.params["name"], status="created"
            )
            return httpx.Response(201, json={"Id": cid})
        if path.endswith("/start"):
            cid = path.split("/")[-2]
            containers[cid] = _container(cid, containers[cid]["Name"].lstrip("/"))
            return httpx.Response(204)
        if path.endswith("/images/create"):
            return httpx.Response(200, content=b'{"status":"downloaded"}')
        if path.endswith("/json"):
            cid = path.split("/")[-2]
            if cid not in containers:
                return httpx.Response(404, json={"message": "no such container"})
            return httpx.Response(200, json=containers[cid])
        return httpx.Response(404)

    client = DockerProviderClient("10.0.0.5", 2375)  # plain HTTP
    _bind(client, handler)

    first = await client.create_instance(
        name="thesis-abc12345", image="ubuntu:22.04",
        cpu_cores=2, memory_mb=2048, storage_gb=20,
    )
    assert first.provider_instance_id == "abcdef0123456789"
    assert first.status == "RUNNING"
    assert first.ip_address == "172.17.0.2"

    # A retried CREATE must adopt the container, not make a second one.
    second = await client.create_instance(
        name="thesis-abc12345", image="ubuntu:22.04",
        cpu_cores=2, memory_mb=2048, storage_gb=20,
    )
    assert second.provider_instance_id == first.provider_instance_id
    assert sum(1 for _m, p in calls if p.endswith("/containers/create")) == 1


@pytest.mark.asyncio
async def test_docker_find_requires_exact_name_and_delete_tolerates_404() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/containers/json"):
            # Docker's name filter is a *substring* match: "-suffix" must not win.
            return httpx.Response(
                200,
                json=[
                    {"Id": "other", "Names": ["/thesis-abc12345-suffix"]},
                    {"Id": "mine", "Names": ["/thesis-abc12345"]},
                ],
            )
        if request.url.path.endswith("/containers/mine/json"):
            return httpx.Response(200, json=_container("mine", "thesis-abc12345"))
        if request.method == "DELETE":
            return httpx.Response(404, json={"message": "No such container"})
        return httpx.Response(404)

    client = DockerProviderClient("10.0.0.5", 2375)
    _bind(client, handler)

    found = await client.find_instance_by_name("thesis-abc12345")
    assert found is not None and found.provider_instance_id == "mine"
    assert await client.find_instance_by_name("missing") is None
    await client.delete_instance("mine")  # 404 -> treated as success
    await client.aclose()


@pytest.mark.asyncio
async def test_docker_errors_become_infrastructure_errors() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"message": "daemon exploded"})

    client = DockerProviderClient("10.0.0.5", 2375)
    _bind(client, handler)
    with pytest.raises(InfrastructureError, match="daemon exploded"):
        await client.get_instance("whatever")
    assert await client.health_check() is False
    await client.aclose()



# ======================================================================
# Proxmox
# ======================================================================
@pytest.mark.asyncio
async def test_proxmox_create_waits_for_tasks_and_is_idempotent() -> None:
    state: dict[str, Any] = {"vms": [], "created": 0, "tasks": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/cluster/resources"):
            return httpx.Response(200, json={"data": state["vms"]})
        if path.endswith("/cluster/nextid"):
            return httpx.Response(200, json={"data": "101"})
        if request.method == "POST" and path.endswith("/nodes/pve/qemu"):
            state["created"] += 1
            state["vms"].append(
                {"vmid": 101, "name": "vm-abc", "node": "pve",
                 "status": "stopped", "type": "qemu"}
            )
            return httpx.Response(200, json={"data": "UPID:pve:task1"})
        if request.method == "POST" and path.endswith("/status/start"):
            state["vms"][0]["status"] = "running"
            return httpx.Response(200, json={"data": "UPID:pve:task2"})
        if "/tasks/" in path and path.endswith("/status"):
            state["tasks"] += 1
            return httpx.Response(
                200, json={"data": {"status": "stopped", "exitstatus": "OK"}}
            )
        if path.endswith("/status/current"):
            return httpx.Response(200, json={"data": {"status": "running"}})
        if path.endswith("/config"):
            return httpx.Response(200, json={"data": {"name": "vm-abc"}})
        return httpx.Response(404)

    client = ProxmoxProviderClient("10.0.0.9", 8006, node="pve")
    _bind(client, handler)

    created = await client.create_instance(
        name="vm-abc", image="", cpu_cores=4, memory_mb=8192, storage_gb=40
    )
    assert created.provider_instance_id == "101"
    assert created.status == "RUNNING"
    assert state["tasks"] >= 2  # clone task + start task were awaited

    again = await client.create_instance(
        name="vm-abc", image="", cpu_cores=4, memory_mb=8192, storage_gb=40
    )
    assert again.provider_instance_id == "101"
    assert state["created"] == 1  # idempotent: no second VM
    await client.aclose()



@pytest.mark.asyncio
async def test_proxmox_task_failure_raises() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/nodes/pve/qemu"):
            return httpx.Response(200, json={"data": "UPID:pve:task9"})
        if "/tasks/" in request.url.path:
            return httpx.Response(
                200, json={"data": {"status": "stopped", "exitstatus": "boom"}}
            )
        if request.url.path.endswith("/cluster/resources"):
            return httpx.Response(200, json={"data": []})
        return httpx.Response(200, json={"data": "101"})

    client = ProxmoxProviderClient("10.0.0.9", 8006, node="pve")
    _bind(client, handler)
    with pytest.raises(InfrastructureError, match="failed"):
        await client.create_instance(
            name="vm-x", image="", cpu_cores=1, memory_mb=1024, storage_gb=10
        )
    await client.aclose()


@pytest.mark.asyncio
async def test_proxmox_delete_is_idempotent() -> None:
    deleted: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/cluster/resources"):
            return httpx.Response(
                200,
                json={"data": [{"vmid": 101, "name": "vm-abc",
                                "node": "pve", "status": "running"}]},
            )
        if "/tasks/" in path:
            return httpx.Response(
                200, json={"data": {"status": "stopped", "exitstatus": "OK"}}
            )
        if request.method == "DELETE":
            deleted.append(path)
            return httpx.Response(200, json={"data": "UPID:pve:del"})
        return httpx.Response(200, json={"data": "UPID:pve:stop"})

    client = ProxmoxProviderClient("10.0.0.9", 8006, node="pve")
    _bind(client, handler)
    await client.delete_instance("101")
    assert deleted and deleted[0].endswith("/qemu/101")

    # Once the VM is gone (no cluster entry) deletion is a no-op success.
    _bind(client, lambda _r: httpx.Response(200, json={"data": []}))
    await client.delete_instance("101")
    await client.aclose()

    await client.aclose()
