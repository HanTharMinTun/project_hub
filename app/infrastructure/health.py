"""Provider health reporting.

The provider clients in this package are scaffolds: they define the contract for
a later provisioning stage and never invent credentials.  The health check
therefore always reports a *validated configuration* plus an honest
``provider_connected`` flag rather than pretending the endpoint is reachable.

Credentials (Docker TLS material, Proxmox API tokens, ...) are **never** part of
:class:`ProviderHealth`, nor of any API response: they are only ever read from
the environment inside a provider client.
"""

from __future__ import annotations

import asyncio
import ipaddress
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone

from app.infrastructure.base import ProviderClient
from app.infrastructure.docker_client import DockerProviderClient
from app.infrastructure.proxmox_client import ProxmoxProviderClient
from app.models.enums import ProviderType

# Ports each provider actually speaks on.
_PROVIDER_DEFAULT_PORT: dict[str, int] = {
    ProviderType.DOCKER.value: 2376,  # Docker Engine over TLS
    ProviderType.PROXMOX.value: 8006,  # Proxmox VE web/API
}


@dataclass(frozen=True, slots=True)
class ProviderHealth:
    """Sanitised health snapshot of one server (safe to serialize)."""

    reachable: bool
    provider_connected: bool
    tcp_ok: bool
    latency_ms: float | None
    checked_at: datetime
    message: str
    notes: list[str] = field(default_factory=list)


def build_provider_client(
    provider_type: str, host: str, port: int, *, node: str | None = None
) -> ProviderClient:
    """Instantiate the client for ``provider_type``.

    Credentials are resolved from the environment *inside* the client, so this
    factory never handles secrets.  ``node`` is only used by Proxmox (the
    ``servers.node`` value, when the host was registered with one).
    """
    if provider_type == ProviderType.DOCKER.value:
        return DockerProviderClient(host=host, port=port)
    if provider_type == ProviderType.PROXMOX.value:
        return ProxmoxProviderClient(host=host, port=port, node=node)
    raise ValueError(f"Unsupported provider_type: {provider_type}")


def validate_endpoint(provider_type: str, host: str, port: int) -> list[str]:
    """Return human-readable warnings about an endpoint configuration."""
    notes: list[str] = []

    if not (1 <= port <= 65535):
        notes.append("Port is outside the valid 1-65535 range.")

    try:
        ipaddress.ip_address(host)
        return notes
    except ValueError:
        pass

    # A hostname is fine; just note that DNS resolution is required.
    notes.append(f"Host {host!r} is a hostname and must resolve via DNS.")

    expected = _PROVIDER_DEFAULT_PORT.get(provider_type)
    if expected and port != expected:
        notes.append(
            f"Port {port} differs from the usual {provider_type} port ({expected})."
        )

    return notes


async def probe_tcp(
    host: str, port: int, timeout: float = 2.0
) -> tuple[bool, float | None]:
    """Attempt a TCP connection; returns ``(ok, latency_ms)``.

    Never raises: an unreachable host is a normal health result.
    """
    started = time.perf_counter()
    writer = None
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=timeout
        )
        return True, round((time.perf_counter() - started) * 1000, 2)
    except (OSError, ValueError, asyncio.TimeoutError):
        return False, None
    except Exception:  # noqa: BLE001 - health checks must never crash
        return False, None
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:  # noqa: BLE001 - close is best-effort
                pass


async def check_server_health(
    *,
    provider_type: str,
    host: str,
    port: int,
    timeout: float = 2.0,
) -> ProviderHealth:
    """Probe a server and build a sanitised :class:`ProviderHealth`.

    Returns configuration notes, TCP reachability/latency and whether the
    provider API is wired up.  It never raises and never includes credentials.
    """
    notes = validate_endpoint(provider_type, host, port)
    tcp_ok, latency = await probe_tcp(host, port, timeout)

    provider_connected = False
    try:
        client = build_provider_client(provider_type, host, port)
        provider_connected = await client.health_check()
    except Exception:  # noqa: BLE001 - scaffold clients must not break health
        provider_connected = False

    if not tcp_ok:
        message = f"{provider_type} endpoint {host}:{port} is not reachable"
    elif not provider_connected:
        message = (
            f"{provider_type} endpoint {host}:{port} accepted a TCP connection "
            "but the provider API is not wired up in this build"
        )
    else:
        message = f"{provider_type} endpoint {host}:{port} is healthy"

    return ProviderHealth(
        reachable=tcp_ok,
        provider_connected=provider_connected,
        tcp_ok=tcp_ok,
        latency_ms=latency,
        checked_at=datetime.now(timezone.utc),
        message=message,
        notes=notes,
    )
