"""Record the pages and sheets each read returned for a progressive revision.

A coarse chapter or sheet group starts Fine once its read share passes the
configured threshold. Reads before this migration are not restored.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a7c3e9f1b2d4"
down_revision: str | None = "e71664cb1cee"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "document_read_pages",
        sa.Column(
            "job_result_id",
            sa.String(36),
            sa.ForeignKey("job_results.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("page", sa.Integer(), primary_key=True),
    )
    op.create_table(
        "document_read_sheets",
        sa.Column(
            "job_result_id",
            sa.String(36),
            sa.ForeignKey("job_results.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("sheet_name", sa.Text(), primary_key=True),
    )


def downgrade() -> None:
    op.drop_table("document_read_sheets")
    op.drop_table("document_read_pages")
