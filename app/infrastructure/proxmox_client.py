"""Proxmox VE provider client.

Speaks the Proxmox VE HTTP API (``/api2/json``) with **API-token**
authentication (``Authorization: PVEAPIToken=<user@realm!tokenid>=<secret>``).
Credentials come from the environment (:mod:`app.core.config`) and are never
stored in the database or returned by the API.

Implemented calls (the ones the provisioning jobs need):

* ``create_instance``        - clone/create a VM then start it (waits for tasks)
* ``delete_instance``        - stop, then delete the VM (waits for tasks)
* ``get_instance``           - ``GET /nodes/{node}/qemu/{vmid}/status/current``
* ``find_instance_by_name``  - ``GET /cluster/resources?type=vm``
* ``health_check``           - ``GET /version``

VM names follow the same deterministic scheme as Docker
(``<request-name>-<request-id-prefix>``), so a retried ``CREATE`` adopts the VM a
previous attempt already created instead of cloning a second one.
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx

from app.core.config import settings
from app.core.logging import get_logger
from app.infrastructure.base import (
    InfrastructureError,
    ProviderClient,
    ProviderInstance,
)

logger = get_logger(__name__)

#: Proxmox status strings -> the vocabulary the platform uses.
_STATUS_MAP = {
    "running": "RUNNING",
    "stopped": "STOPPED",
    "paused": "STOPPED",
    "suspended": "STOPPED",
}

#: VMID range Proxmox recommends for user VMs.
_MIN_VMID = 100
_MAX_VMID = 999_999_999


class ProxmoxProviderClient(ProviderClient):
    """Talks to a Proxmox VE cluster (VMs back the heavier projects)."""

    def __init__(
        self, host: str, port: int = 8006, *, node: str | None = None
    ) -> None:
        self.host = host
        self.port = port
        self.node = node or settings.PROXMOX_DEFAULT_NODE
        self._client: httpx.AsyncClient | None = None

    # ------------------------------------------------------------------
    # Transport
    # ------------------------------------------------------------------
    def _build_client(self) -> httpx.AsyncClient:
        token = ""
        if settings.PROXMOX_USER and settings.PROXMOX_TOKEN_NAME:
            token = (
                f"PVEAPIToken={settings.PROXMOX_USER}!"
                f"{settings.PROXMOX_TOKEN_NAME}={settings.PROXMOX_TOKEN_VALUE}"
            )
        headers = {"Authorization": token} if token else {}
        return httpx.AsyncClient(
            base_url=f"https://{self.host}:{self.port}/api2/json",
            headers=headers,
            verify=settings.PROXMOX_VERIFY_TLS,
            timeout=settings.PROXMOX_API_TIMEOUT_SECONDS,
        )

    async def _http(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = self._build_client()
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    async def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        """Perform a request and unwrap Proxmox's ``{"data": ...}`` envelope."""
        try:
            client = await self._http()
            response = await client.request(method, path, **kwargs)
        except (httpx.HTTPError, OSError) as exc:
            raise InfrastructureError(
                f"Proxmox API {method} {path} failed: {type(exc).__name__}: {exc}"
            ) from exc
        if response.status_code == 404:
            return None
        if response.status_code >= 400:
            detail = response.text.strip().replace("\n", " ")[:300]
            raise InfrastructureError(
                f"Proxmox API returned {response.status_code}: {detail or response.reason_phrase}"
            )
        if not response.content:
            return None
        try:
            payload = response.json()
        except ValueError as exc:  # pragma: no cover - malformed body
            raise InfrastructureError("Proxmox API returned invalid JSON") from exc
        return payload.get("data") if isinstance(payload, dict) else payload

    async def _wait_task(self, node: str, upid: str) -> None:
        """Poll ``/nodes/{node}/tasks/{upid}/status`` until the task ends."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + settings.PROXMOX_TASK_TIMEOUT_SECONDS
        while loop.time() < deadline:
            status = await self._request(
                "GET", f"/nodes/{node}/tasks/{upid}/status"
            )
            if isinstance(status, dict) and status.get("status") == "stopped":
                if status.get("exitstatus") == "OK":
                    return
                raise InfrastructureError(
                    f"Proxmox task {upid} failed: {status.get('exitstatus')}"
                )
            await asyncio.sleep(settings.PROXMOX_TASK_POLL_SECONDS)
        raise InfrastructureError(
            f"Proxmox task {upid} did not finish within "
            f"{settings.PROXMOX_TASK_TIMEOUT_SECONDS:g}s"
        )

    async def _run_task(self, node: str, method: str, path: str, **kwargs: Any) -> None:
        upid = await self._request(method, path, **kwargs)
        if isinstance(upid, str) and upid.startswith("UPID:"):
            await self._wait_task(node, upid)

    def _resolve_node(self) -> str:
        if not self.node:
            raise InfrastructureError(
                "No Proxmox node configured: set PROXMOX_DEFAULT_NODE or register "
                "the server with a node name"
            )
        return self.node

    async def _next_vmid(self) -> int:
        candidate = await self._request("GET", "/cluster/nextid")
        try:
            vmid = int(str(candidate))
        except (TypeError, ValueError) as exc:
            raise InfrastructureError(
                f"Proxmox did not return a usable next VMID: {candidate!r}"
            ) from exc
        if not _MIN_VMID <= vmid <= _MAX_VMID:  # pragma: no cover - defensive
            raise InfrastructureError(f"Proxmox returned an out-of-range VMID {vmid}")
        return vmid

    @staticmethod
    def _to_instance(item: dict[str, Any]) -> ProviderInstance:
        vmid = item.get("vmid")
        name = str(item.get("name") or item.get("id") or vmid)
        status = str(item.get("status") or "stopped").lower()
        return ProviderInstance(
            provider_instance_id=str(vmid),
            name=name,
            ip_address=None,  # guest-agent / cloud-init reports the IP later
            status=_STATUS_MAP.get(status, "CREATING"),
        )

    # ------------------------------------------------------------------
    # ProviderClient API
    # ------------------------------------------------------------------
    async def create_instance(
        self,
        *,
        name: str,
        image: str,
        cpu_cores: int,
        memory_mb: int,
        storage_gb: int,
    ) -> ProviderInstance:
        existing = await self.find_instance_by_name(name)
        if existing is not None:  # idempotent: never create a duplicate VM
            return existing

        node = self._resolve_node()
        vmid = await self._next_vmid()
        params: dict[str, Any] = {
            "vmid": vmid,
            "name": name,
            "cores": int(cpu_cores),
            "memory": int(memory_mb),
            "scsihw": "virtio-scsi-pci",
            "scsi0": (
                f"{settings.PROXMOX_DEFAULT_STORAGE}:{int(storage_gb)},"
                "discard=on,ssd=1"
            ),
            "net0": "virtio,bridge=vmbr0",
            "ostype": "l26",
            "agent": 1,  # qemu-guest-agent for later IP/health reporting
        }
        # ``image`` names the installation ISO; attach it as a CD-ROM when it is
        # a full volume id (``storage:iso/<name>.iso``).
        if image and ":" in image:
            params["ide2"] = f"{image},media=cdrom"

        await self._run_task(node, "POST", f"/nodes/{node}/qemu", data=params)
        await self._run_task(
            node, "POST", f"/nodes/{node}/qemu/{vmid}/status/start"
        )
        logger.info("Proxmox: created VM %s (%s) on node %s", name, vmid, node)
        return await self.get_instance(str(vmid)) or ProviderInstance(
            provider_instance_id=str(vmid), name=name, status="RUNNING"
        )

    async def delete_instance(self, provider_instance_id: str) -> None:
        node = await self._locate_node(provider_instance_id)
        if node is None:
            return  # already gone: deleting twice must not fail
        await self._run_task(
            node,
            "POST",
            f"/nodes/{node}/qemu/{provider_instance_id}/status/stop",
            data={"forceStop": 1},
        )
        await self._run_task(
            node, "DELETE", f"/nodes/{node}/qemu/{provider_instance_id}",
            params={"purge": 1},
        )
        logger.info("Proxmox: removed VM %s on node %s", provider_instance_id, node)

    async def _locate_node(self, vmid: str) -> str | None:
        """Find the node hosting ``vmid`` (VMIDs are cluster-wide unique)."""
        resources = await self._request(
            "GET", "/cluster/resources", params={"type": "vm"}
        )
        for item in resources or []:
            if str(item.get("vmid")) == str(vmid) and item.get("node"):
                return str(item["node"])
        return self.node or None

    async def get_instance(self, provider_instance_id: str) -> ProviderInstance | None:
        node = await self._locate_node(provider_instance_id)
        if node is None:
            return None
        data = await self._request(
            "GET", f"/nodes/{node}/qemu/{provider_instance_id}/status/current"
        )
        if not isinstance(data, dict):
            return None
        config = await self._request(
            "GET", f"/nodes/{node}/qemu/{provider_instance_id}/config"
        )
        name = (config or {}).get("name") if isinstance(config, dict) else None
        return self._to_instance(
            {"vmid": provider_instance_id, "name": name, "status": data.get("status")}
        )

    async def find_instance_by_name(self, name: str) -> ProviderInstance | None:
        resources = await self._request(
            "GET", "/cluster/resources", params={"type": "vm"}
        )
        for item in resources or []:
            if str(item.get("name") or "") == name:
                return self._to_instance(item)
        return None

    async def health_check(self) -> bool:
        data = await self._request("GET", "/version")
        return isinstance(data, dict)

