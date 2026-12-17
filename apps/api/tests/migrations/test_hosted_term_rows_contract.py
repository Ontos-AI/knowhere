"""Real PostgreSQL contracts for the operator command that clears hosted term rows."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.engine import Engine

_ROOT: Path = Path(__file__).resolve().parents[4]
_BRANCH_ID: str = "br-contract-test"
_TERM_TABLES: dict[str, str] = {
    "private": "document_map_unit_tokens",
    "demo": "demo_document_map_unit_tokens",
}
_UNIT_TABLES: dict[str, str] = {
    "private": "document_map_units",
    "demo": "demo_document_map_units",
}


def _seed(engine: Engine) -> None:
    """Publish one indexed revision with one term row in each corpus."""
    config: Config = Config(str(_ROOT / "apps/api/alembic.ini"))
    config.set_main_option("script_location", str(_ROOT / "apps/api/alembic"))
    command.upgrade(config, "heads")
    with engine.begin() as connection:
        connection.execute(text(
            f"ALTER DATABASE \"{engine.url.database}\" SET neon.branch_id = '{_BRANCH_ID}'"
        ))
        connection.execute(text(
            "INSERT INTO lexical_backend_control (id, backend, mode, epoch) "
            "VALUES (1, 'opensearch', 'serving', 1) "
            "ON CONFLICT (id) DO UPDATE SET backend = 'opensearch', mode = 'serving'"
        ))
        # The command reads only these columns; their owners are irrelevant here.
        connection.execute(text("SET LOCAL session_replication_role = replica"))
        for corpus in _TERM_TABLES:
            connection.execute(text(
                "INSERT INTO job_results (id, job_id, delivery_mode, indexing_input_key, "
                "indexing_input_gc_state, created_at, updated_at) "
                "VALUES (:revision, :revision, 'url', :key, 'retained', now(), now())"
            ), {"revision": f"rev_{corpus}", "key": f"indexing-input/v1/{corpus}"})
        connection.execute(text(
            "INSERT INTO documents (document_id, user_id, namespace, status, "
            "current_job_result_id, parse_track, created_at, updated_at) VALUES ('doc_private', "
            "'reader', 'default', 'active', 'rev_private', 'chunk', now(), now())"
        ))
        connection.execute(text(
            "INSERT INTO demo_documents (document_id, demo_source_id, title, category_id, "
            "catalog_metadata, user_id, namespace, status, current_job_result_id, parse_track, "
            "created_at, updated_at) VALUES ('doc_demo', 'source', 'Demo', 'other', '{}', "
            "'__knowhere_demo__', '__knowhere_demo__', 'active', 'rev_demo', 'chunk', now(), now())"
        ))
        for corpus, unit_table in _UNIT_TABLES.items():
            connection.execute(text(
                f"INSERT INTO {unit_table} (id, document_id, job_result_id, unit_id, section_id, "
                "unit_kind, path_token_count, content_token_count, has_image, has_table, "
                "sort_order, created_at) VALUES (:unit, :document, :revision, 'unit', 'section', "
                "'leaf', 1, 1, false, false, 0, now())"
            ), {"unit": f"unit_{corpus}", "document": f"doc_{corpus}", "revision": f"rev_{corpus}"})
            connection.execute(text(
                f"INSERT INTO {_TERM_TABLES[corpus]} (id, map_unit_id, channel, token, token_hash, "
                "frequency) VALUES (:term, :unit, 'content', 'word', repeat('a', 64), 1)"
            ), {"term": f"term_{corpus}", "unit": f"unit_{corpus}"})


def _count(engine: Engine, table: str) -> int:
    with engine.connect() as connection:
        return int(connection.scalar(text(f"SELECT count(*) FROM {table}")) or 0)


def _describe_schema(engine: Engine, table: str) -> set[str]:
    with engine.connect() as connection:
        return {
            str(row[0]) for row in connection.execute(text(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conrelid = to_regclass(:table) "
                "UNION ALL SELECT indexdef FROM pg_indexes WHERE tablename = :table"
            ), {"table": table})
        }


def _run_operator(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(_ROOT / "scripts/clear_hosted_term_rows.py"), *arguments],
        env=os.environ.copy(), capture_output=True, text=True, timeout=30, check=False,
    )


def _apply(corpus: str, *, branch_id: str = _BRANCH_ID) -> subprocess.CompletedProcess[str]:
    return _run_operator("--corpus", corpus, "--apply", "--expected-branch-id", branch_id)


def test_should_inspect_without_changing_rows(alembic_engine: Engine) -> None:
    _seed(alembic_engine)

    result: subprocess.CompletedProcess[str] = _run_operator("--corpus", "private")

    assert result.returncode == 0, result.stderr
    report: dict[str, dict[str, str | int]] = json.loads(result.stdout)
    assert report["after"] is None
    assert report["before"]["branch_id"] == _BRANCH_ID
    assert report["before"]["current_revisions"] == 1
    assert report["before"]["unrebuildable_revisions"] == 0
    assert int(report["before"]["row_bytes"]) > 0
    assert _count(alembic_engine, _TERM_TABLES["private"]) == 1


@pytest.mark.parametrize(("corpus", "other"), (("private", "demo"), ("demo", "private")))
def test_should_clear_only_the_requested_corpus_and_keep_its_schema(
    alembic_engine: Engine, corpus: str, other: str,
) -> None:
    _seed(alembic_engine)
    schema: set[str] = _describe_schema(alembic_engine, _TERM_TABLES[corpus])
    assert schema

    # A repeated run finds nothing to clear and succeeds.
    for _ in range(2):
        result: subprocess.CompletedProcess[str] = _apply(corpus)
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["after"]["row_bytes"] == 0

    assert _count(alembic_engine, _TERM_TABLES[corpus]) == 0
    assert _count(alembic_engine, _TERM_TABLES[other]) == 1
    assert _count(alembic_engine, _UNIT_TABLES[corpus]) == 1
    assert _describe_schema(alembic_engine, _TERM_TABLES[corpus]) == schema


@pytest.mark.parametrize(
    ("damage", "message"),
    (
        ("UPDATE lexical_backend_control SET backend = 'postgresql'", "postgresql/serving"),
        ("UPDATE lexical_backend_control SET mode = 'gated'", "opensearch/gated"),
        ("DELETE FROM lexical_backend_control", "None/None"),
        ("UPDATE job_results SET indexing_input_key = NULL", "1 current revisions"),
        ("UPDATE job_results SET indexing_input_gc_state = 'deleted'", "1 current revisions"),
        ("UPDATE documents SET status = 'archived'", "No current revision"),
    ),
)
def test_should_refuse_when_rows_may_be_live_or_cannot_be_rebuilt(
    alembic_engine: Engine, damage: str, message: str,
) -> None:
    _seed(alembic_engine)
    with alembic_engine.begin() as connection:
        connection.execute(text(damage))

    result: subprocess.CompletedProcess[str] = _apply("private")

    assert result.returncode == 1
    assert message in result.stderr
    assert _count(alembic_engine, _TERM_TABLES["private"]) == 1


def test_should_refuse_another_or_unnamed_branch(alembic_engine: Engine) -> None:
    _seed(alembic_engine)

    other: subprocess.CompletedProcess[str] = _apply("private", branch_id="br-production")
    unnamed: subprocess.CompletedProcess[str] = _run_operator("--corpus", "private", "--apply")

    assert other.returncode == 1
    assert "expected br-production" in other.stderr
    assert unnamed.returncode == 2
    assert _count(alembic_engine, _TERM_TABLES["private"]) == 1


def test_should_give_up_when_a_publication_holds_the_table(alembic_engine: Engine) -> None:
    _seed(alembic_engine)
    with alembic_engine.begin() as publication:
        publication.execute(text(f"LOCK TABLE {_TERM_TABLES['private']} IN ROW EXCLUSIVE MODE"))
        result: subprocess.CompletedProcess[str] = _apply("private")

    assert result.returncode == 1
    assert "LockNotAvailable" in result.stderr
    assert _count(alembic_engine, _TERM_TABLES["private"]) == 1
