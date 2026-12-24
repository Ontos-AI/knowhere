"""Merge the grep publication and page embedding prefix migration branches."""

from __future__ import annotations

from collections.abc import Sequence

revision: str = "8b1f4d6c2e90"
down_revision: tuple[str, str] = (
    "7f9d3b5c2a10",
    "c4d8e2f6a1b3",
)
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None


def upgrade() -> None:
    """Merge migration heads without applying additional schema changes."""


def downgrade() -> None:
    """Split the migration graph back into its two parent heads."""
