"""Rank page vectors by a short prefix stored in the table row.

A 3072-dimension vector takes about 6 KB and is stored out of line, so ranking
a scope read one TOAST value per page. ``embedding_prefix`` keeps the first 768
dimensions in the row itself. A trigger derives it from ``embedding``, so every
writer, including the version that runs during a rolling release, stays correct
without knowing about the column.

The approximate index on the full vector is dropped: scope filters keep the
planner from using it, and it made every vector write expensive.

The migration can be interrupted and run again: only rows without a prefix are
filled, and searches fall back to the full vector for them.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c4d8e2f6a1b3"
down_revision: str | None = "fd9e1c3f6324"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None

_TABLES: tuple[str, ...] = (
    "document_page_embeddings",
    "demo_document_page_embeddings",
)
_FUNCTION: str = "set_page_embedding_prefix"
_TRIGGER: str = "derive_page_embedding_prefix"
_BACKFILL_BATCH_ROWS: int = 500


def _uses_external_transaction() -> bool:
    return bool(op.get_context().opts.get("knowhere_external_transaction", False))


def _add_derived_column() -> None:
    op.execute(
        f"CREATE OR REPLACE FUNCTION {_FUNCTION}() RETURNS trigger LANGUAGE plpgsql AS $$ "
        "BEGIN "
        "NEW.embedding_prefix := CAST(subvector(NEW.embedding, 1, 768) AS halfvec(768)); "
        "RETURN NEW; "
        "END $$"
    )
    for table in _TABLES:
        op.execute(
            f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS embedding_prefix halfvec(768)"
        )
        # PLAIN keeps the prefix in the row. The default would allow it to move
        # out of line, which is the read cost this column removes.
        op.execute(
            f"ALTER TABLE {table} ALTER COLUMN embedding_prefix SET STORAGE PLAIN"
        )
        op.execute(f"DROP TRIGGER IF EXISTS {_TRIGGER} ON {table}")
        op.execute(
            f"CREATE TRIGGER {_TRIGGER} BEFORE INSERT OR UPDATE OF embedding ON {table} "
            f"FOR EACH ROW EXECUTE FUNCTION {_FUNCTION}()"
        )


def _drop_vector_indexes(*, concurrently: bool) -> None:
    concurrent_clause: str = "CONCURRENTLY " if concurrently else ""
    for table in _TABLES:
        op.execute(f"DROP INDEX {concurrent_clause}IF EXISTS idx_{table}_hnsw_cosine")


def _set_demo_maintainer(value: str, *, is_local: bool) -> None:
    # Shared demo tables force row-level security to maintainer writes.
    op.get_bind().execute(
        sa.text("SELECT set_config('knowhere.demo_maintainer', :value, :is_local)"),
        {"value": value, "is_local": is_local},
    )


def _backfill_prefixes(table: str) -> None:
    connection = op.get_bind()
    # Written in scope order so that the rows one search reads sit together.
    row_ids: list[str] = list(
        connection.execute(
            sa.text(
                f"SELECT id FROM {table} WHERE embedding_prefix IS NULL "
                "ORDER BY user_id, namespace, document_id, job_result_id, page_num"
            )
        ).scalars()
    )
    for start in range(0, len(row_ids), _BACKFILL_BATCH_ROWS):
        connection.execute(
            sa.text(
                f"UPDATE {table} "
                "SET embedding_prefix = CAST(subvector(embedding, 1, 768) AS halfvec(768)) "
                "WHERE id = ANY(:row_ids) AND embedding_prefix IS NULL"
            ),
            {"row_ids": row_ids[start : start + _BACKFILL_BATCH_ROWS]},
        )


def _backfill_all_prefixes(*, is_local: bool) -> None:
    _set_demo_maintainer("migration", is_local=is_local)
    for table in _TABLES:
        _backfill_prefixes(table)
    _set_demo_maintainer("", is_local=is_local)


def upgrade() -> None:
    _add_derived_column()
    if _uses_external_transaction():
        _drop_vector_indexes(concurrently=False)
        _backfill_all_prefixes(is_local=True)
        return
    # Each statement commits by itself, so the backfill never holds locks on
    # more than one batch.
    with op.get_context().autocommit_block():
        _drop_vector_indexes(concurrently=True)
        _backfill_all_prefixes(is_local=False)


def downgrade() -> None:
    for table in _TABLES:
        op.execute(f"DROP TRIGGER IF EXISTS {_TRIGGER} ON {table}")
        op.execute(f"ALTER TABLE {table} DROP COLUMN IF EXISTS embedding_prefix")
        op.execute(
            f"CREATE INDEX IF NOT EXISTS idx_{table}_hnsw_cosine "
            f"ON {table} USING hnsw (embedding halfvec_cosine_ops)"
        )
    op.execute(f"DROP FUNCTION IF EXISTS {_FUNCTION}()")
