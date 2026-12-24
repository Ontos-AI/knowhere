"""The coverage columns can be added and removed again without touching committed rows."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection, Engine

_MIGRATION: Path = (
    Path(__file__).resolve().parents[2] / "alembic/versions/7f9d3b5c2a10_add_grep_coverage_state.py"
)
_ADDED: frozenset[str] = frozenset({"checked_at", "incomplete_since"})


def _loadMigration() -> ModuleType:
    specification = importlib.util.spec_from_file_location("grep_coverage_state_migration", _MIGRATION)
    assert specification is not None and specification.loader is not None
    migration: ModuleType = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(migration)
    return migration


def _getColumns(connection: Connection) -> set[str]:
    return {str(column["name"]) for column in inspect(connection).get_columns("grep_namespace_indexes")}


def test_coverage_state_is_repeatable_in_both_directions(
    alembic_engine: Engine, monkeypatch: pytest.MonkeyPatch,
) -> None:
    migration: ModuleType = _loadMigration()
    with alembic_engine.begin() as connection:
        connection.execute(text("CREATE TABLE grep_namespace_indexes (id varchar PRIMARY KEY)"))
        connection.execute(text("INSERT INTO grep_namespace_indexes VALUES ('kept')"))
        monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))
        for _ in range(2):
            migration.upgrade()
            assert _getColumns(connection) == {"id", *_ADDED}
        row = connection.execute(text("SELECT id, checked_at, incomplete_since FROM grep_namespace_indexes")).one()
        assert tuple(row) == ("kept", None, None)
        for _ in range(2):
            migration.downgrade()
            assert _getColumns(connection) == {"id"}
