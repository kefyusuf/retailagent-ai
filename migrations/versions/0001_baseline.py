"""Baseline revision.

Intentionally empty: it establishes the revision chain and ``alembic_version``
tracking. Domain tables arrive with the work items that need them.

Revision ID: 0001_baseline
Revises:
Create Date: 2026-12-04
"""

from collections.abc import Sequence

revision: str = "0001_baseline"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """No schema changes."""


def downgrade() -> None:
    """No schema changes."""
