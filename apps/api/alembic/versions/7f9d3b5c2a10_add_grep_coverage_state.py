"""Record the hourly grep coverage check on each physical grep index."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "7f9d3b5c2a10"
down_revision: str | None = "6e8c2a4b19f0"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None

_TABLE: str = "grep_namespace_indexes"
_COLUMNS: tuple[str, ...] = ("checked_at", "incomplete_since")


def _getColumns() -> set[str]:
    return {str(column["name"]) for column in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade() -> None:
    existing: set[str] = _getColumns()
    for name in _COLUMNS:
        if name not in existing:
            op.add_column(_TABLE, sa.Column(name, sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    existing: set[str] = _getColumns()
    for name in reversed(_COLUMNS):
        if name in existing:
            op.drop_column(_TABLE, name)
