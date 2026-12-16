"""Docker Engine provider client.

Speaks the Docker Engine HTTP API (``/v1.44``) over TLS (port 2376) or plain
HTTP (port 2375 / ``DOCKER_TLS_VERIFY=false``).  Only the calls the provisioning
jobs need are implemented:

* ``create_instance``        - ``POST /containers/create`` + ``POST .../start``
* ``delete_instance``        - ``DELETE /containers/{id}`` (force)
* ``get_instance``           - ``GET /containers/{id}/json``
* ``find_instance_by_name``  - ``GET /containers/json?all=1&filters=...``
* ``health_check``           - ``GET /_ping``

Credentials (CA / client certificate / key) are read from the environment in
:mod:`app.core.config`; they never appear in API responses or logs.  Container
names are deterministic (``<request-name>-<request-id-prefix>``), which is what
makes a retried ``CREATE`` idempotent: :meth:`find_instance_by_name` finds the
container a previous attempt already started instead of creating a second one.
"""

from __future__ import annotations

import json
import ssl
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

#: Pin the API version so behaviour does not drift with a newer daemon.
DOCKER_API_VERSION = "v1.44"

#: Docker status strings -> the vocabulary the platform uses.
_STATUS_MAP = {
    "created": "CREATING",
    "restarting": "CREATING",
    "running": "RUNNING",
    "paused": "STOPPED",
    "exited": "STOPPED",
    "dead": "ERROR",
    "removing": "DELETING",
}


def _tls_enabled(port: int) -> bool:
    """Plain HTTP on 2375; otherwise follow ``DOCKER_TLS_VERIFY`` (default on)."""
    if port == 2375:
        return False
    return settings.DOCKER_TLS_VERIFY


class DockerProviderClient(ProviderClient):
    """Talks to a Docker Engine (containers back the lightweight projects)."""

    def __init__(self, host: str, port: int = 2376) -> None:
        self.host = host
        self.port = port
        self._tls = _tls_enabled(port)
        self._client: httpx.AsyncClient | None = None

    # ------------------------------------------------------------------
    # Transport
    # ------------------------------------------------------------------
    def _base_url(self) -> str:
        scheme = "https" if self._tls else "http"
        return f"{scheme}://{self.host}:{self.port}/{DOCKER_API_VERSION}"

    def _build_client(self) -> httpx.AsyncClient:
        kwargs: dict[str, Any] = {
            "base_url": self._base_url(),
            "timeout": settings.DOCKER_API_TIMEOUT_SECONDS,
        }
        if self._tls:
            verify: ssl.SSLContext | bool = True
            if settings.DOCKER_CA_CERT:
                verify = ssl.create_default_context(cafile=settings.DOCKER_CA_CERT)
            kwargs["verify"] = verify
            if settings.DOCKER_CLIENT_CERT and settings.DOCKER_CLIENT_KEY:
                kwargs["cert"] = (
                    settings.DOCKER_CLIENT_CERT,
                    settings.DOCKER_CLIENT_KEY,
                )
            elif settings.DOCKER_CLIENT_CERT:
                kwargs["cert"] = settings.DOCKER_CLIENT_CERT
        return httpx.AsyncClient(**kwargs)

    async def _http(self) -> httpx.AsyncClient:
        """Lazily create (and reuse) the HTTP client on the running loop."""
        if self._client is None or self._client.is_closed:
            self._client = self._build_client()
        return self._client

    async def aclose(self) -> None:
        """Release the HTTP client (called when a worker finishes a job)."""
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            client = await self._http()
            return await client.request(method, path, **kwargs)
        except (httpx.HTTPError, OSError) as exc:
            raise InfrastructureError(
                f"Docker API {method} {path} failed: {type(exc).__name__}: {exc}"
            ) from exc

    @staticmethod
    def _error(response: httpx.Response) -> InfrastructureError:
        message = response.text.strip() or response.reason_phrase
        try:
            payload = response.json()
            if isinstance(payload, dict) and payload.get("message"):
                message = str(payload["message"])
        except ValueError:  # pragma: no cover - non-JSON error body
            pass
        return InfrastructureError(
            f"Docker API returned {response.status_code}: {message[:300]}"
        )

    def _to_instance(self, payload: dict[str, Any]) -> ProviderInstance:
        config = payload.get("Config") or {}
        state = payload.get("State") or {}
        name = str(payload.get("Name") or config.get("Hostname") or "").lstrip("/")
        networks = (payload.get("NetworkSettings") or {}).get("Networks") or {}
        ip = next(
            (n["IPAddress"] for n in networks.values() if n.get("IPAddress")), None
        )
        status = state.get("Status") or (
            "running" if state.get("Running") else "created"
        )
        return ProviderInstance(
            provider_instance_id=str(payload.get("Id") or ""),
            name=name,
            ip_address=ip,
            status=_STATUS_MAP.get(str(status).lower(), "CREATING"),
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
        if existing is not None:  # idempotent: never create a duplicate
            return existing

        await self._pull_image(image)
        body: dict[str, Any] = {
            "Image": image,
            "Hostname": name[:63],
            "Labels": {
                "project-hub.managed": "true",
                "project-hub.name": name,
                # Docker has no per-container disk quota without a quota-enabled
                # storage driver, so the requested size is recorded, not enforced.
                "project-hub.storage-gb": str(int(storage_gb)),
            },
            "HostConfig": {
                "Memory": int(memory_mb) * 1024 * 1024,
                "NanoCpus": int(cpu_cores) * 1_000_000_000,
                "RestartPolicy": {"Name": "unless-stopped"},
            },
        }
        if settings.DOCKER_DEFAULT_NETWORK:
            body["HostConfig"]["NetworkMode"] = settings.DOCKER_DEFAULT_NETWORK

        created = await self._request(
            "POST", "/containers/create", params={"name": name}, json=body
        )
        if created.status_code not in (200, 201):
            raise self._error(created)
        container_id = str(created.json()["Id"])

        started = await self._request("POST", f"/containers/{container_id}/start")
        if started.status_code not in (204, 304):
            raise self._error(started)

        logger.info("Docker: created container %s (%s)", name, container_id[:12])
        return await self.get_instance(container_id) or ProviderInstance(
            provider_instance_id=container_id, name=name, status="RUNNING"
        )

    async def _pull_image(self, image: str) -> None:
        """Pull ``image`` unless it is present (streamed: no read timeout)."""
        try:
            client = await self._http()
            async with client.stream(
                "POST", "/images/create", params={"fromImage": image}, timeout=None
            ) as response:
                if response.status_code not in (200, 304):
                    await response.aread()
                    raise InfrastructureError(
                        f"Docker image pull failed ({response.status_code})"
                    )
                async for _chunk in response.aiter_bytes():
                    pass  # consume the stream so the daemon completes the pull
        except (httpx.HTTPError, OSError) as exc:
            raise InfrastructureError(
                f"Docker image pull failed: {type(exc).__name__}: {exc}"
            ) from exc

    async def delete_instance(self, provider_instance_id: str) -> None:
        response = await self._request(
            "DELETE",
            f"/containers/{provider_instance_id}",
            params={"force": 1, "v": 1},
        )
        if response.status_code not in (204, 404):  # 404: already gone -> success
            raise self._error(response)
        logger.info("Docker: removed container %s", provider_instance_id[:12])

    async def get_instance(self, provider_instance_id: str) -> ProviderInstance | None:
        response = await self._request("GET", f"/containers/{provider_instance_id}/json")
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise self._error(response)
        return self._to_instance(response.json())

    async def find_instance_by_name(self, name: str) -> ProviderInstance | None:
        response = await self._request(
            "GET",
            "/containers/json",
            params={"all": 1, "filters": json.dumps({"name": [name]})},
        )
        if response.status_code != 200:
            raise self._error(response)
        for item in response.json():
            # Docker's ``name`` filter is a substring match: require the exact name.
            names = [str(n).lstrip("/") for n in item.get("Names") or []]
            if name in names:
                return await self.get_instance(str(item["Id"]))
        return None

    async def health_check(self) -> bool:
        response = await self._request("GET", "/_ping")
        return response.status_code == 200 and response.text.strip() == "OK"
