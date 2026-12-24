"""Real PostgreSQL contract for filling page-vector prefixes."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection, Engine

_ROOT: Path = Path(__file__).resolve().parents[4]
_PARENT_REVISION: str = "fd9e1c3f6324"
_REVISION: str = "c4d8e2f6a1b3"
_TABLE: str = "document_page_embeddings"
_VECTOR_INDEX: str = "idx_document_page_embeddings_hnsw_cosine"


def _build_config() -> Config:
    config: Config = Config(str(_ROOT / "apps/api/alembic.ini"))
    config.set_main_option("script_location", str(_ROOT / "apps/api/alembic"))
    return config


def _seed_page_vectors(connection: Connection, *, pages: int) -> None:
    connection.execute(
        text("INSERT INTO \"user\" (id, name, email) VALUES ('owner', 'o', 'o@test.invalid')")
    )
    connection.execute(
        text(
            "INSERT INTO jobs (job_id, user_id, job_type, status, source_type, "
            "webhook_enabled, job_metadata, version, created_at, updated_at, "
            "credits_charged, billing_status) VALUES ('job', 'owner', "
            "'document_ingestion', 'done', 'file', false, '{}', 0, now(), now(), 0, 'skipped')"
        )
    )
    connection.execute(
        text(
            "INSERT INTO job_results (id, job_id, delivery_mode, document_metadata, "
            "created_at, updated_at) VALUES ('result', 'job', 'inline', '{}', now(), now())"
        )
    )
    connection.execute(
        text(
            "INSERT INTO documents (document_id, user_id, namespace, status, "
            "current_job_result_id, parse_track, created_at, updated_at) "
            "VALUES ('doc', 'owner', 'scans', 'active', 'result', 'page_memory', now(), now())"
        )
    )
    connection.execute(
        text(
            f"INSERT INTO {_TABLE} (id, user_id, namespace, document_id, job_result_id, "
            "chunk_id, page_num, modality, model, dims, embedding, created_at) "
            "SELECT 'vector-' || page, 'owner', 'scans', 'doc', 'result', 'chunk', page, "
            "'visual', 'test', 3072, "
            "CAST((SELECT array_agg(sin(page * position)) "
            "FROM generate_series(1, 3072) AS position) AS halfvec(3072)), now() "
            "FROM generate_series(1, :pages) AS page"
        ),
        {"pages": pages},
    )


def _count_wrong_prefixes(engine: Engine) -> int:
    with engine.connect() as connection:
        return int(
            connection.scalar(
                text(
                    f"SELECT count(*) FROM {_TABLE} WHERE embedding_prefix "
                    "IS DISTINCT FROM CAST(subvector(embedding, 1, 768) AS halfvec(768))"
                )
            )
            or 0
        )


def _index_names(engine: Engine) -> set[str | None]:
    return {index["name"] for index in inspect(engine).get_indexes(_TABLE)}


def test_should_fill_prefixes_and_resume_after_an_interruption(
    alembic_engine: Engine,
) -> None:
    config: Config = _build_config()
    command.upgrade(config, _PARENT_REVISION)
    with alembic_engine.begin() as connection:
        # More than one backfill batch.
        _seed_page_vectors(connection, pages=520)
    assert _VECTOR_INDEX in _index_names(alembic_engine)

    command.upgrade(config, _REVISION)
    assert _count_wrong_prefixes(alembic_engine) == 0
    assert _VECTOR_INDEX not in _index_names(alembic_engine)

    with alembic_engine.begin() as connection:
        connection.execute(
            text(f"UPDATE {_TABLE} SET embedding_prefix = NULL WHERE page_num > 500")
        )
    command.stamp(config, _PARENT_REVISION)
    command.upgrade(config, _REVISION)
    assert _count_wrong_prefixes(alembic_engine) == 0

    command.downgrade(config, _PARENT_REVISION)
    columns: set[str] = {
        column["name"] for column in inspect(alembic_engine).get_columns(_TABLE)
    }
    assert "embedding_prefix" not in columns
    assert _VECTOR_INDEX in _index_names(alembic_engine)
