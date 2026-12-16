"""baseline: existing project_hub schema

Revision ID: 0001_baseline
Revises:
Create Date: 2026-12-10 00:00:00

BASELINE MIGRATION - INTENTIONALLY EMPTY.

The eight tables in ``project_hub`` already exist and are the source of truth.
This revision does **not** create or alter anything; it only gives Alembic a
starting point so future, genuine schema changes can be versioned on top of it.

Mark it as applied without executing SQL::

    alembic stamp 0001_baseline

Never add table drops here - data must be preserved.
"""

from __future__ import annotations

from collections.abc import Sequence

# Alembic revision identifiers.
revision: str = "0001_baseline"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """No-op: the schema already exists."""
    pass


def downgrade() -> None:
    """No-op: downgrading must never drop existing schema."""
    pass
