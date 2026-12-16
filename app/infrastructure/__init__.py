"""Infrastructure integrations (Docker Engine, Proxmox VE).

Provider clients define the contract the future provisioning service will use.
Credentials are read from the environment inside the clients and never appear in
API responses.
"""

from app.infrastructure.base import (
    InfrastructureError,
    ProviderClient,
    ProviderInstance,
)
from app.infrastructure.docker_client import DockerProviderClient
from app.infrastructure.health import (
    ProviderHealth,
    build_provider_client,
    check_server_health,
)
from app.infrastructure.proxmox_client import ProxmoxProviderClient

__all__ = [
    "ProviderClient",
    "ProviderInstance",
    "InfrastructureError",
    "DockerProviderClient",
    "ProxmoxProviderClient",
    "ProviderHealth",
    "build_provider_client",
    "check_server_health",
]
