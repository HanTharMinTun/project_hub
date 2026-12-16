"""Shared Pydantic v2 configuration for all schemas."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class SchemaBase(BaseModel):
    """Base for all API schemas: ORM-mode + strict typing."""

    model_config = ConfigDict(
        from_attributes=True,
        populate_by_name=True,
        str_strip_whitespace=True,
    )


class ORMSchema(SchemaBase):
    """Base for schemas read directly from SQLAlchemy ORM objects."""

    model_config = ConfigDict(from_attributes=True)
