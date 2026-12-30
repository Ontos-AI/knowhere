"""Record which committed state of each document the grep operator has verified."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "9c4e7a1d3f52"
down_revision: str | None = "8b1f4d6c2e90"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None

_TABLE: str = "grep_document_checks"


def upgrade() -> None:
    if not sa.inspect(op.get_bind()).has_table(_TABLE):
        op.create_table(
            _TABLE,
            sa.Column("document_id", sa.String(36), primary_key=True),
            sa.Column("source_hash", sa.String(64), nullable=False),
            sa.Column("receipt_hash", sa.String(64), nullable=False),
            sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
        )


def downgrade() -> None:
    if sa.inspect(op.get_bind()).has_table(_TABLE):
        op.drop_table(_TABLE)
