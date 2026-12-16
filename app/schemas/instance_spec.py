"""Schemas for instance specification management.

Analogue of :mod:`app.schemas.server`: creation/update bodies, a read model and
pagination wrappers.  Resource values are validated as strictly positive to
mirror the database CHECK constraints.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import Field, field_validator

from app.schemas.base import ORMSchema, SchemaBase
from app.schemas.user import PaginationMeta

InstanceTypeLiteral = Literal["CONTAINER", "VM"]

# Generous sane upper bounds so one request cannot exhaust the platform.
MAX_CPU_CORES = 256
MAX_MEMORY_MB = 1_048_576  # 1 TiB
MAX_STORAGE_GB = 65_536    # 64 TiB


class _SpecFields(SchemaBase):
    """Fields shared by create and update."""

    name: str = Field(min_length=1, max_length=100, examples=["small-container"])
    instance_type: InstanceTypeLiteral = Field(
        description="CONTAINER or VM.", examples=["CONTAINER"]
    )
    cpu_cores: int = Field(gt=0, le=MAX_CPU_CORES, examples=[1])
    memory_mb: int = Field(gt=0, le=MAX_MEMORY_MB, description="Memory in MB.", examples=[512])
    storage_gb: int = Field(gt=0, le=MAX_STORAGE_GB, description="Disk in GB.", examples=[10])
    description: str | None = Field(default=None, max_length=2000)
    is_active: bool = Field(default=True)

    @field_validator("name")
    @classmethod
    def _clean_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("name must not be blank")
        return cleaned

    @field_validator("description")
    @classmethod
    def _clean_description(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class SpecCreate(_SpecFields):
    """Body of ``POST /api/v1/specs``."""


class SpecUpdate(_SpecFields):
    """Body of ``PUT /api/v1/specs/{spec_id}`` (full replacement)."""


class SpecStatusUpdate(SchemaBase):
    """Body of ``PATCH /api/v1/specs/{spec_id}/status``."""

    is_active: bool = Field(description="True to publish, False to hide from students.")


class SpecRead(ORMSchema):
    """Representation of an instance specification."""

    id: uuid.UUID
    name: str
    instance_type: InstanceTypeLiteral
    cpu_cores: int
    memory_mb: int
    storage_gb: int
    description: str | None = None
    is_active: bool
    created_at: datetime
    updated_at: datetime


class SpecListQuery(SchemaBase):
    """Query parameters for ``GET /api/v1/specs``."""

    page: int = Field(default=1, ge=1)
    limit: int = Field(default=20, ge=1, le=100)
    instance_type: InstanceTypeLiteral | None = None
    is_active: bool | None = None
    search: str | None = Field(default=None, max_length=100)

    @property
    def offset(self) -> int:
        return (self.page - 1) * self.limit


class PaginatedSpecs(SchemaBase):
    items: list[SpecRead]
    pagination: PaginationMeta


__all__ = [
    "SpecCreate",
    "SpecUpdate",
    "SpecStatusUpdate",
    "SpecRead",
    "SpecListQuery",
    "PaginatedSpecs",
    "InstanceTypeLiteral",
]
