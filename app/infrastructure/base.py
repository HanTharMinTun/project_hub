"""Abstract provider contract shared by Docker and Proxmox clients."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass


class InfrastructureError(Exception):
    """Raised when a provider (Docker/Proxmox) operation fails."""


@dataclass(frozen=True, slots=True)
class ProviderInstance:
    """Normalised view of a provisioned resource across providers."""

    provider_instance_id: str
    name: str
    ip_address: str | None = None
    status: str = "CREATING"


class ProviderClient(ABC):
    """Interface every infrastructure provider must implement."""

    @abstractmethod
    async def create_instance(
        self,
        *,
        name: str,
        image: str,
        cpu_cores: int,
        memory_mb: int,
        storage_gb: int,
    ) -> ProviderInstance:
        """Provision a new container/VM and return its provider metadata."""

    @abstractmethod
    async def delete_instance(self, provider_instance_id: str) -> None:
        """Tear down a previously provisioned resource."""

    @abstractmethod
    async def get_instance(self, provider_instance_id: str) -> ProviderInstance | None:
        """Look a resource up by its provider id (``None`` when it is gone).

        Used for retry reconciliation: before re-creating a resource, the job
        runner asks the provider whether a previous attempt already created it,
        so a failed job can be retried without spawning a duplicate container or
        VM.
        """

    @abstractmethod
    async def find_instance_by_name(self, name: str) -> ProviderInstance | None:
        """Look a resource up by name (``None`` when no such resource exists).

        Instance names are derived deterministically from the request id, which
        makes this the idempotency lookup for a retried ``CREATE``.
        """

    @abstractmethod
    async def health_check(self) -> bool:
        """Return ``True`` when the provider endpoint is reachable."""
