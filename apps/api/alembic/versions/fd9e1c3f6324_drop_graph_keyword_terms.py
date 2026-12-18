"""Drop keyword terms from the document graph; entities are the only link signal.

Document nodes no longer store ``top_keywords`` and edges are built from typed
entity overlap only. This removes the stale ``top_keywords`` node property, the
keyword-overlap edges (``edge_basis = 'keywords'``) and the GIN indexes that
served the keyword candidate filter, for private and shared demo graphs alike.
Downgrade restores the indexes only; removed properties and edges are rebuilt
when a document's graph is published again.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op


revision: str = "fd9e1c3f6324"
down_revision: str | None = "a7c3e9f1b2d4"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None

_KEYWORD_INDEXES: tuple[tuple[str, str], ...] = (
    ("idx_graph_nodes_top_keywords_gin", "graph_nodes"),
    ("idx_demo_graph_nodes_top_keywords_gin", "demo_graph_nodes"),
)
_NODE_TABLES: tuple[str, ...] = ("graph_nodes", "demo_graph_nodes")
_EDGE_TABLES: tuple[str, ...] = ("graph_edges", "demo_graph_edges")


def _remove_keyword_graph_data() -> None:
    # Shared demo graph tables force row-level security to maintainer writes.
    op.execute("SELECT set_config('knowhere.demo_maintainer', 'migration', true)")
    for table in _NODE_TABLES:
        op.execute(
            f"UPDATE {table} "
            "SET properties = (properties::jsonb - 'top_keywords')::json "
            "WHERE properties::jsonb ? 'top_keywords'"
        )
    for table in _EDGE_TABLES:
        op.execute(
            f"DELETE FROM {table} "
            "WHERE properties::jsonb ->> 'edge_basis' = 'keywords'"
        )


def _drop_indexes(*, concurrently: bool) -> None:
    concurrent_clause = "CONCURRENTLY " if concurrently else ""
    for index_name, _table in _KEYWORD_INDEXES:
        op.execute(f"DROP INDEX {concurrent_clause}IF EXISTS {index_name}")


def upgrade() -> None:
    _remove_keyword_graph_data()
    uses_external_transaction = bool(
        op.get_context().opts.get("knowhere_external_transaction", False)
    )
    if uses_external_transaction:
        _drop_indexes(concurrently=False)
        return
    with op.get_context().autocommit_block():
        _drop_indexes(concurrently=True)


def downgrade() -> None:
    for index_name, table in _KEYWORD_INDEXES:
        op.execute(
            f"CREATE INDEX IF NOT EXISTS {index_name} "
            f"ON {table} USING gin ((properties::jsonb -> 'top_keywords'))"
        )
