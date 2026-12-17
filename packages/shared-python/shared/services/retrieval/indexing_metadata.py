"""The JSON values each indexing consumer needs from a persisted chunk."""

from enum import Enum

from sqlalchemy import Table
from sqlalchemy.engine import RowMapping
from sqlalchemy.sql.elements import ColumnElement


class IndexingMetadata(Enum):
    # Project each value in SQL. Loading the full object before filtering would
    # allocate page evidence in the worker and charge it to the indexing budget.
    COMPILER = ("connect_to", "asset_title", "summary")
    GRAPH = ("entities", "keywords", "tokens", "document_top_summary")
    MANIFEST = ("connect_to",)

    def columns(self, table: Table) -> tuple[ColumnElement[object], ...]:
        return tuple(table.c.chunk_metadata[key].label(key) for key in self.value)

    def read(self, row: RowMapping) -> dict[str, object]:
        return {key: row[key] for key in self.value if row[key] is not None}
