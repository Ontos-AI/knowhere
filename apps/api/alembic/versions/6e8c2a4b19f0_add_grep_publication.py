"""Add the independent grep inventory without changing any previous writer contract."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "6e8c2a4b19f0"
down_revision: str | None = "fd9e1c3f6324"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("grep_namespace_indexes"):
        op.create_table(
            "grep_namespace_indexes",
            sa.Column("id", sa.String(64), primary_key=True),
            sa.Column("owner_id", sa.Text, nullable=False),
            sa.Column("namespace", sa.String(255), nullable=False),
            sa.Column("cluster_uuid", sa.String(64), nullable=False),
            sa.Column("backend_epoch", sa.Integer, nullable=False),
            sa.Column("index_name", sa.String(128), nullable=False),
            sa.Column("index_uuid", sa.String(64), nullable=True),
            sa.Column("mapping_version", sa.String(64), nullable=False),
            sa.Column("tokenizer_version", sa.String(64), nullable=False),
            sa.Column("compatibility_version", sa.String(64), nullable=False),
            sa.Column("state", sa.String(32), nullable=False),
            sa.Column("operation_id", sa.String(36), nullable=True),
            sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("index_name"),
            sa.UniqueConstraint("owner_id", "namespace", name="uq_grep_namespace_scope"),
        )
    if not inspector.has_table("grep_operation_leases"):
        op.create_table(
            "grep_operation_leases",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("namespace_index_id", sa.String(64), sa.ForeignKey("grep_namespace_indexes.id"), nullable=False),
            sa.Column("backend_epoch", sa.Integer, nullable=False),
            sa.Column("kind", sa.String(32), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("idx_grep_live_leases", "grep_operation_leases", ["namespace_index_id", "expires_at"],
        )
    if not inspector.has_table("grep_build_receipts"):
        op.create_table(
            "grep_build_receipts",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("namespace_index_id", sa.String(64), nullable=False),
            sa.Column("document_id", sa.String(36), nullable=False),
            sa.Column("revision_id", sa.String(36), nullable=False),
            sa.Column("source_build_id", sa.String(36), nullable=False),
            sa.Column("attempt_id", sa.String(36), nullable=True),
            sa.Column("owner_token", sa.String(36), nullable=False),
            sa.Column("publication_number", sa.BigInteger, nullable=False),
            sa.Column("parent_number", sa.BigInteger, nullable=False),
            sa.Column("epoch", sa.Integer, nullable=False),
            sa.Column("index_uuid", sa.String(64), nullable=False),
            sa.Column("bm25_index_uuid", sa.String(128), nullable=False),
            sa.Column("source_hash", sa.String(64), nullable=False),
            sa.Column("bm25_hash", sa.String(64), nullable=False),
            sa.Column("expected_count", sa.Integer, nullable=False),
            sa.Column("state", sa.String(32), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("cleanup_after", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("idx_grep_receipt_document", "grep_build_receipts", ["namespace_index_id", "document_id", "state"],
        )
        op.create_index("idx_grep_receipt_cleanup", "grep_build_receipts", ["cleanup_after"],
        )
        op.create_index("uq_grep_live_source", "grep_build_receipts", ["namespace_index_id", "document_id", "source_build_id"], unique=True,
              postgresql_where=sa.text("state = 'published'"), sqlite_where=sa.text("state = 'published'"),
        )
    if not inspector.has_table("grep_release_checkpoints"):
        op.create_table(
            "grep_release_checkpoints",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("state", sa.String(32), nullable=False),
            sa.Column("cursor", sa.String(36), nullable=True),
            sa.Column("checked_count", sa.Integer, nullable=False),
            sa.Column("written_count", sa.Integer, nullable=False),
            sa.Column("failed_document_id", sa.String(36), nullable=True),
            sa.Column("error_type", sa.String(128), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table("grep_release_checkpoints"):
        op.drop_table("grep_release_checkpoints")
    if inspector.has_table("grep_build_receipts"):
        op.drop_table("grep_build_receipts")
    if inspector.has_table("grep_operation_leases"):
        op.drop_table("grep_operation_leases")
    if inspector.has_table("grep_namespace_indexes"):
        op.drop_table("grep_namespace_indexes")
