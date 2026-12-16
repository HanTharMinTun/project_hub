"""Declarative base and shared column mixins for SQLAlchemy models.

The models map to the **existing** ``project_hub`` tables.  We use
``Mapped``/``mapped_column`` (SQLAlchemy 2.0 typed style) and ``__table_args__``
so Alembic can compare metadata with the live schema without altering it.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Iterable

from sqlalchemy import DateTime, MetaData, func, text
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    """Root declarative class for every ORM model.

    The naming convention mirrors the identifiers already present in the
    existing schema (``<table>_pkey``, ``<table>_<cols>_key``,
    ``<table>_<col>_fkey``) so metadata-derived DDL stays consistent with it.
    """

    __abstract__ = True

    metadata = MetaData(
        naming_convention={
            "uq": "%(table_name)s_%(column_0_N_name)s_key",
            "fk": "%(table_name)s_%(column_0_name)s_fkey",
            "pk": "%(table_name)s_pkey",
        }
    )


def check_in(column: str, values: Iterable[str]) -> str:
    """Return a ``<column> IN ('A', 'B')`` predicate for a CHECK constraint.

    The existing schema stores "enums" as ``VARCHAR`` + ``CHECK ... IN (...)``
    rather than native PostgreSQL enum types, so models reproduce the same
    constraint.
    """
    allowed = ", ".join(f"'{value}'" for value in values)
    return f"{column} IN ({allowed})"


def uuid_pk() -> Mapped[uuid.UUID]:
    """PostgreSQL ``UUID PRIMARY KEY DEFAULT gen_random_uuid()`` column."""
    return mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        server_default=text("gen_random_uuid()"),
    )


class TimestampMixin:
    """``created_at`` / ``updated_at`` columns backed by ``NOW()`` defaults."""

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )


class CreatedAtMixin:
    """``created_at`` only (for append-only event/log tables)."""

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )
