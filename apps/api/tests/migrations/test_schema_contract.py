from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Select, select, text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import IntegrityError

from tests.support.sync_contract_database import insert_contract_user

_REPO_ROOT: Path = Path(__file__).resolve().parents[4]
_API_ROOT: Path = _REPO_ROOT / "apps" / "api"
_ALEMBIC_ROOT: Path = _API_ROOT / "alembic"
_ALEMBIC_INI_PATH: Path = _API_ROOT / "alembic.ini"


def _build_alembic_command_config(*, engine: Engine) -> Config:
    config = Config(str(_ALEMBIC_INI_PATH))
    config.set_main_option("script_location", str(_ALEMBIC_ROOT))
    config.set_main_option("sqlalchemy.url", str(engine.url))
    return config


def _upgrade_to_heads(*, engine: Engine) -> None:
    config = _build_alembic_command_config(engine=engine)

    # Let Alembic create its own connection.  This is required for migrations
    # that use PostgreSQL autocommit (for example CREATE INDEX CONCURRENTLY).
    command.upgrade(config, "heads")


def _upgrade_to_heads_with_external_connection(*, engine: Engine) -> None:
    config = _build_alembic_command_config(engine=engine)
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, "heads")


def _upgrade_to_snapshot_parents(*, engine: Engine) -> None:
    config = _build_alembic_command_config(engine=engine)
    command.upgrade(config, "f0d85d209e68")
    command.upgrade(config, "fbe1c2d3e4f5")


def _upgrade_to_channel_statistics(*, engine: Engine) -> None:
    config = _build_alembic_command_config(engine=engine)
    command.upgrade(config, "b1c2d3e4f5a6")


def _upgrade_to_token_index_repair(*, engine: Engine, external: bool = False) -> None:
    config = _build_alembic_command_config(engine=engine)
    if external:
        with engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, "c2d3e4f5a6b7")
        return
    command.upgrade(config, "c2d3e4f5a6b7")


def _insert_job(
    connection: Connection,
    *,
    job_id: str,
    user_id: str,
    document_id: str,
    status: str,
) -> None:
    timestamp = datetime.now(timezone.utc).replace(tzinfo=None)
    job_metadata = json.dumps(
        {
            "document_id": document_id,
            "namespace": "migration-contract",
            "source_type": "file",
        }
    )

    connection.execute(
        text(
            """
            INSERT INTO jobs (
                job_id,
                user_id,
                job_type,
                status,
                source_type,
                webhook_enabled,
                job_metadata,
                version,
                created_at,
                updated_at,
                credits_charged,
                billing_status
            ) VALUES (
                :job_id,
                :user_id,
                :job_type,
                :status,
                :source_type,
                :webhook_enabled,
                CAST(:job_metadata AS JSON),
                :version,
                :created_at,
                :updated_at,
                :credits_charged,
                :billing_status
            )
            """
        ),
        {
            "job_id": job_id,
            "user_id": user_id,
            "job_type": "document_ingestion",
            "status": status,
            "source_type": "file",
            "webhook_enabled": False,
            "job_metadata": job_metadata,
            "version": 0,
            "created_at": timestamp,
            "updated_at": timestamp,
            "credits_charged": 0,
            "billing_status": "pending",
        },
    )


@pytest.fixture
def migrated_head_engine(alembic_engine: Engine) -> Iterator[Engine]:
    _upgrade_to_heads(engine=alembic_engine)
    yield alembic_engine


def test_should_enforce_one_active_document_ingestion_job_per_user(
    migrated_head_engine: Engine,
) -> None:
    user_id = f"migration-user-{uuid4().hex[:12]}"
    document_id = f"doc_migration_{uuid4().hex[:12]}"

    with migrated_head_engine.begin() as connection:
        insert_contract_user(connection, user_id=user_id)
        _insert_job(
            connection,
            job_id=f"job_migration_{uuid4().hex[:12]}",
            user_id=user_id,
            document_id=document_id,
            status="running",
        )

    with pytest.raises(IntegrityError) as exc_info:
        with migrated_head_engine.begin() as connection:
            _insert_job(
                connection,
                job_id=f"job_migration_{uuid4().hex[:12]}",
                user_id=user_id,
                document_id=document_id,
                status="waiting-file",
            )

    assert "uq_jobs_user_active_document" in str(exc_info.value)


def test_should_allow_a_new_active_document_job_after_a_terminal_job(
    migrated_head_engine: Engine,
) -> None:
    user_id = f"migration-user-{uuid4().hex[:12]}"
    document_id = f"doc_migration_{uuid4().hex[:12]}"

    with migrated_head_engine.begin() as connection:
        insert_contract_user(connection, user_id=user_id)
        _insert_job(
            connection,
            job_id=f"job_migration_{uuid4().hex[:12]}",
            user_id=user_id,
            document_id=document_id,
            status="done",
        )
        _insert_job(
            connection,
            job_id=f"job_migration_{uuid4().hex[:12]}",
            user_id=user_id,
            document_id=document_id,
            status="running",
        )

        result = connection.execute(
            text(
                """
                SELECT COUNT(*)
                FROM jobs
                WHERE user_id = :user_id
                  AND job_metadata ->> 'document_id' = :document_id
                """
            ),
            {
                "user_id": user_id,
                "document_id": document_id,
            },
        )

    assert int(result.scalar_one()) == 2


@pytest.mark.parametrize("external_transaction", [False, True])
@pytest.mark.parametrize(
    "existing_index",
    [
        "absent", "wrong-columns", "wrong-predicate", "wrong-key-case",
        "wrong-key-suffix", "intended",
    ],
)
def test_should_index_future_source_hashes_without_backfilling_existing_jobs(
    alembic_engine: Engine,
    external_transaction: bool,
    existing_index: str,
) -> None:
    from shared.models.database.job import Job

    config: Config = _build_alembic_command_config(engine=alembic_engine)
    command.upgrade(config, "4d5e6f7a8b9c")
    user_id: str = f"hash-index-user-{uuid4().hex[:12]}"
    job_id: str = f"job_hash_{uuid4().hex[:12]}"
    with alembic_engine.begin() as connection:
        insert_contract_user(connection, user_id=user_id)
        _insert_job(
            connection,
            job_id=job_id,
            user_id=user_id,
            document_id=f"doc_hash_{uuid4().hex[:12]}",
            status="done",
        )
        index_definitions: dict[str, str] = {
            "wrong-columns": "ON jobs (status)",
            "wrong-predicate": (
                "ON jobs (user_id, (job_metadata ->> 'source_content_sha256')) "
                "WHERE status = 'done'"
            ),
            "wrong-key-case": (
                "ON jobs (user_id, (job_metadata ->> 'SOURCE_CONTENT_SHA256')) "
                "WHERE job_metadata ->> 'SOURCE_CONTENT_SHA256' IS NOT NULL"
            ),
            "wrong-key-suffix": (
                "ON jobs (user_id, (job_metadata ->> 'source_content_sha256::text')) "
                "WHERE job_metadata ->> 'source_content_sha256::text' IS NOT NULL"
            ),
            "intended": (
                "ON jobs (user_id, (job_metadata ->> 'source_content_sha256')) "
                "WHERE job_metadata ->> 'source_content_sha256' IS NOT NULL"
            ),
        }
        if existing_index != "absent":
            connection.execute(
                text(
                    "CREATE INDEX idx_jobs_user_source_content_hash "
                    + index_definitions[existing_index]
                )
            )
        previous_index_id: int | None = connection.execute(
            text("SELECT to_regclass('idx_jobs_user_source_content_hash')::oid")
        ).scalar_one()
    if external_transaction:
        _upgrade_to_heads_with_external_connection(engine=alembic_engine)
    else:
        _upgrade_to_heads(engine=alembic_engine)

    with alembic_engine.begin() as connection:
        current_index_id: int = connection.execute(
            text("SELECT to_regclass('idx_jobs_user_source_content_hash')::oid")
        ).scalar_one()
        if existing_index == "intended":
            assert current_index_id == previous_index_id
        elif existing_index != "absent":
            assert current_index_id != previous_index_id
        assert connection.execute(
            text("SELECT job_metadata ->> 'source_content_sha256' FROM jobs WHERE job_id = :job_id"),
            {"job_id": job_id},
        ).scalar_one() is None
        connection.execute(
            text("UPDATE jobs SET job_metadata = jsonb_set(job_metadata::jsonb, '{source_content_sha256}', to_jsonb(CAST(:hash AS text)))::json WHERE job_id = :job_id"),
            {"job_id": job_id, "hash": "a" * 64},
        )
        connection.execute(text("SET LOCAL enable_seqscan = off"))
        lookup: Select[tuple[str]] = (
            select(Job.job_id)
            .where(Job.user_id == user_id)
            .where(Job.job_metadata["source_content_sha256"].as_string() == "a" * 64)
            .limit(1)
        )
        compiled_lookup: str = str(
            lookup.compile(
                dialect=connection.dialect,
                compile_kwargs={"literal_binds": True},
            )
        )
        plan: str = "\n".join(
            str(row[0]) for row in connection.execute(
                text(f"EXPLAIN {compiled_lookup}"),
            )
        )
    assert "idx_jobs_user_source_content_hash" in plan
    index_conditions: list[str] = [
        line for line in plan.splitlines() if "Index Cond:" in line
    ]
    assert any(
        "user_id" in condition and "source_content_sha256" in condition
        for condition in index_conditions
    )


def test_should_seed_v2_job_polling_system_limit(
    migrated_head_engine: Engine,
) -> None:
    with migrated_head_engine.begin() as connection:
        result = connection.execute(
            text(
                """
                SELECT priority, rpm, period, description
                FROM system_limits
                WHERE method = 'GET'
                  AND api_pattern = '/v2/jobs/*'
                """
            )
        ).mappings().one()

    assert result["priority"] == 200
    assert result["rpm"] == 200
    assert result["period"] == "minute"
    assert result["description"] == "Job queries - prevent polling"


def test_should_index_document_chunks_in_snapshot_pagination_order(
    migrated_head_engine: Engine,
) -> None:
    with migrated_head_engine.begin() as connection:
        index_definition = connection.execute(
            text(
                """
                SELECT indexdef
                FROM pg_indexes
                WHERE schemaname = current_schema()
                  AND tablename = 'document_chunks'
                  AND indexname = 'idx_document_chunks_revision_snapshot_order'
                """
            )
        ).scalar_one()

    assert "(document_id, job_result_id, sort_order, chunk_id, id)" in str(
        index_definition
    )


def test_should_index_document_chunks_in_lazy_section_order(
    migrated_head_engine: Engine,
) -> None:
    with migrated_head_engine.begin() as connection:
        index_definition = connection.execute(
            text(
                """
                SELECT indexdef
                FROM pg_indexes
                WHERE schemaname = current_schema()
                  AND tablename = 'document_chunks'
                  AND indexname = 'idx_document_chunks_revision_section_order'
                """
            )
        ).scalar_one()

    assert (
        "(document_id, job_result_id, section_id, sort_order, chunk_id, id)"
        in str(index_definition)
    )


def test_should_not_have_map_unit_term_search_text(
    migrated_head_engine: Engine,
) -> None:
    with migrated_head_engine.begin() as connection:
        columns = connection.execute(
            text(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = current_schema()
                  AND table_name = 'document_map_units'
                  AND column_name = 'term_search_text_lower'
                """
            )
        ).fetchall()
        index_count = connection.execute(
            text(
                """
                SELECT count(*)
                FROM pg_class
                JOIN pg_namespace ON pg_namespace.oid = pg_class.relnamespace
                WHERE pg_namespace.nspname = current_schema()
                  AND pg_class.relname = 'idx_document_map_units_term_trgm'
                """
            )
        ).scalar_one()

    assert columns == []
    assert index_count == 0


def test_should_not_have_content_trigram_index(
    migrated_head_engine: Engine,
) -> None:
    """Dropped: grep now searches term_search_text via idx_document_chunks_term_trgm."""
    with migrated_head_engine.begin() as connection:
        count = connection.execute(
            text(
                """
                SELECT count(*)
                FROM pg_class
                JOIN pg_namespace ON pg_namespace.oid = pg_class.relnamespace
                WHERE pg_namespace.nspname = current_schema()
                  AND pg_class.relname = 'idx_document_chunks_content_trgm'
                """
            )
        ).scalar_one()

    assert count == 0


def test_should_create_token_leading_map_unit_covering_index(
    migrated_head_engine: Engine,
) -> None:
    with migrated_head_engine.begin() as connection:
        index_row = connection.execute(
            text(
                """
                SELECT pg_get_indexdef(indexes.indexrelid),
                       indexes.indisvalid,
                       indexes.indisready,
                       indexes.indnkeyatts,
                       indexes.indnatts
                FROM pg_index AS indexes
                JOIN pg_class AS classes ON classes.oid = indexes.indexrelid
                JOIN pg_namespace AS namespaces
                  ON namespaces.oid = classes.relnamespace
                WHERE namespaces.nspname = current_schema()
                  AND classes.relname = 'idx_document_map_unit_tokens_token_lookup_binary'
                """
            )
        ).one()

    definition = str(index_row[0])
    assert "decode((token_hash)::text, 'hex'::text)" in definition
    assert "INCLUDE (map_unit_id, token, frequency)" in definition
    assert index_row[1] is True
    assert index_row[2] is True
    assert index_row[3] == 2
    assert index_row[4] == 5


def test_should_retire_superseded_token_lookup_indexes_after_binary_candidate(
    migrated_head_engine: Engine,
) -> None:
    with migrated_head_engine.begin() as connection:
        names = {
            str(row[0])
            for row in connection.execute(
                text(
                    "SELECT indexname FROM pg_indexes "
                    "WHERE schemaname = current_schema() "
                    "AND tablename = 'document_map_unit_tokens'"
                )
            ).all()
        }

    assert names == {
        "document_map_unit_tokens_pkey",
        "idx_document_map_unit_tokens_lookup",
        "idx_document_map_unit_tokens_unit",
        "idx_document_map_unit_tokens_token_lookup_binary",
        "idx_document_map_unit_tokens_unit_lookup",
    }


def test_should_defer_token_map_unit_foreign_key(
    migrated_head_engine: Engine,
) -> None:
    with migrated_head_engine.begin() as connection:
        is_deferrable, is_initially_deferred = connection.execute(
            text(
                "SELECT condeferrable, condeferred FROM pg_constraint "
                "WHERE conrelid = 'document_map_unit_tokens'::regclass "
                "AND conname = 'document_map_unit_tokens_map_unit_id_fkey'"
            )
        ).one()

    assert is_deferrable is True
    assert is_initially_deferred is True


def test_should_keep_only_the_graph_entity_candidate_index(
    migrated_head_engine: Engine,
) -> None:
    with migrated_head_engine.begin() as connection:
        definitions = {
            str(row[0]): str(row[1])
            for row in connection.execute(
                text(
                    "SELECT indexname, indexdef FROM pg_indexes "
                    "WHERE schemaname = current_schema() "
                    "AND tablename IN ('graph_nodes', 'demo_graph_nodes') "
                    "AND indexdef LIKE '%top_%'"
                )
            ).all()
        }

    assert set(definitions) == {
        "idx_graph_nodes_top_entities_gin",
        "idx_demo_graph_nodes_top_entities_gin",
    }
    assert all(
        "jsonb" in definition.lower() and "top_entities" in definition
        for definition in definitions.values()
    )


@pytest.mark.parametrize("external_connection", (False, True))
def test_should_drop_keyword_terms_from_existing_graphs(
    alembic_engine: Engine,
    external_connection: bool,
) -> None:
    config = _build_alembic_command_config(engine=alembic_engine)
    command.upgrade(config, "a7c3e9f1b2d4")
    timestamp = datetime.now(timezone.utc).replace(tzinfo=None)
    node_properties = json.dumps(
        {"top_keywords": ["alpha"], "top_entities": ["concept:alpha"]}
    )
    with alembic_engine.begin() as connection:
        # Graph rows only; skip the document/revision foreign keys they carry.
        connection.execute(text("SET LOCAL session_replication_role = replica"))
        for prefix in ("", "demo_"):
            for node_id in ("doc:a", "doc:b"):
                connection.execute(
                    text(
                        f"INSERT INTO {prefix}graph_nodes (node_id, user_id, "
                        "namespace, node_kind, owner_document_id, job_result_id, "
                        "properties, created_at, updated_at) VALUES (:node_id, "
                        "'graph-user', 'graph-namespace', 'document', 'doc_a', "
                        "'result_a', CAST(:properties AS JSON), :now, :now)"
                    ),
                    {
                        "node_id": f"{prefix}{node_id}",
                        "properties": node_properties,
                        "now": timestamp,
                    },
                )
            for basis in ("keywords", "entities"):
                connection.execute(
                    text(
                        f"INSERT INTO {prefix}graph_edges (edge_id, user_id, "
                        "namespace, edge_kind, source_node_id, target_node_id, "
                        "owner_document_id, job_result_id, is_directed, weight, "
                        "properties, created_at, updated_at) VALUES (:edge_id, "
                        "'graph-user', 'graph-namespace', 'related', :source, "
                        ":target, 'doc_a', 'result_a', false, 1.0, "
                        "CAST(:properties AS JSON), :now, :now)"
                    ),
                    {
                        "edge_id": f"{prefix}related:{basis}",
                        "source": f"{prefix}doc:a",
                        "target": f"{prefix}doc:b",
                        "properties": json.dumps({"edge_basis": basis}),
                        "now": timestamp,
                    },
                )

    if external_connection:
        _upgrade_to_heads_with_external_connection(engine=alembic_engine)
    else:
        _upgrade_to_heads(engine=alembic_engine)

    with alembic_engine.begin() as connection:
        for prefix in ("", "demo_"):
            node_properties_after = connection.execute(
                text(f"SELECT properties::jsonb FROM {prefix}graph_nodes")
            ).scalars().all()
            assert node_properties_after == [
                {"top_entities": ["concept:alpha"]},
                {"top_entities": ["concept:alpha"]},
            ]
            assert connection.execute(
                text(f"SELECT edge_id FROM {prefix}graph_edges")
            ).scalars().all() == [f"{prefix}related:entities"]


@pytest.mark.parametrize("external_connection", (False, True))
def test_should_restore_and_reapply_compact_token_indexes(
    alembic_engine: Engine,
    external_connection: bool,
) -> None:
    config = _build_alembic_command_config(engine=alembic_engine)
    # Exercise the reversible token-index chain independently of the retained
    # demo schema, whose rollback deliberately preserves revisions and assets.
    tokenIndexRevision: str = "3c4d5e6f7a8b"
    command.upgrade(config, tokenIndexRevision)

    if external_connection:
        with alembic_engine.begin() as connection:
            config.attributes["connection"] = connection
            command.downgrade(config, "1a2b3c4d5e6f")
    else:
        command.downgrade(config, "1a2b3c4d5e6f")

    with alembic_engine.begin() as connection:
        old_names = {
            str(row[0])
            for row in connection.execute(
                text(
                    "SELECT indexname FROM pg_indexes "
                    "WHERE schemaname = current_schema() "
                    "AND tablename = 'document_map_unit_tokens'"
                )
            ).all()
        }
    assert old_names == {
        "document_map_unit_tokens_pkey",
        "idx_document_map_unit_tokens_lookup",
        "idx_document_map_unit_tokens_token_lookup",
        "idx_document_map_unit_tokens_unit_lookup",
        "idx_document_map_unit_tokens_unit",
    }

    if external_connection:
        with alembic_engine.begin() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, tokenIndexRevision)
    else:
        command.upgrade(config, tokenIndexRevision)
    with alembic_engine.begin() as connection:
        compact_names = {
            str(row[0])
            for row in connection.execute(
                text(
                    "SELECT indexname FROM pg_indexes "
                    "WHERE schemaname = current_schema() "
                    "AND tablename = 'document_map_unit_tokens'"
                )
            ).all()
        }
    assert compact_names == {
        "document_map_unit_tokens_pkey",
        "idx_document_map_unit_tokens_lookup",
        "idx_document_map_unit_tokens_unit",
        "idx_document_map_unit_tokens_token_lookup_binary",
        "idx_document_map_unit_tokens_unit_lookup",
    }


def test_should_repair_a_missing_token_leading_map_unit_covering_index(
    alembic_engine: Engine,
) -> None:
    _upgrade_to_channel_statistics(engine=alembic_engine)
    with alembic_engine.begin() as connection:
        connection.execute(
            text("DROP INDEX idx_document_map_unit_tokens_token_lookup")
        )

    _upgrade_to_token_index_repair(engine=alembic_engine)

    with alembic_engine.begin() as connection:
        index_state = connection.execute(
            text(
                """
                SELECT indexes.indisvalid, indexes.indisready
                FROM pg_index AS indexes
                JOIN pg_class AS classes ON classes.oid = indexes.indexrelid
                JOIN pg_namespace AS namespaces
                  ON namespaces.oid = classes.relnamespace
                WHERE namespaces.nspname = current_schema()
                  AND classes.relname = 'idx_document_map_unit_tokens_token_lookup'
                """
            )
        ).one()

    assert index_state[0] is True
    assert index_state[1] is True


def test_should_repair_a_missing_covering_index_with_a_caller_owned_connection(
    alembic_engine: Engine,
) -> None:
    _upgrade_to_channel_statistics(engine=alembic_engine)
    with alembic_engine.begin() as connection:
        connection.execute(
            text("DROP INDEX idx_document_map_unit_tokens_token_lookup")
        )

    _upgrade_to_token_index_repair(engine=alembic_engine, external=True)

    with alembic_engine.begin() as connection:
        index_state = connection.execute(
            text(
                """
                SELECT indexes.indisvalid, indexes.indisready
                FROM pg_index AS indexes
                JOIN pg_class AS classes ON classes.oid = indexes.indexrelid
                JOIN pg_namespace AS namespaces
                  ON namespaces.oid = classes.relnamespace
                WHERE namespaces.nspname = current_schema()
                  AND classes.relname = 'idx_document_map_unit_tokens_token_lookup'
                """
            )
        ).one()

    assert index_state[0] is True
    assert index_state[1] is True


def test_should_repair_an_invalid_token_leading_map_unit_covering_index(
    alembic_engine: Engine,
) -> None:
    _upgrade_to_channel_statistics(engine=alembic_engine)
    with alembic_engine.begin() as connection:
        connection.execute(
            text(
                """
                UPDATE pg_index
                SET indisvalid = FALSE,
                    indisready = FALSE
                WHERE indexrelid =
                    'idx_document_map_unit_tokens_token_lookup'::regclass
                """
            )
        )

    _upgrade_to_token_index_repair(engine=alembic_engine)

    with alembic_engine.begin() as connection:
        index_state = connection.execute(
            text(
                """
                SELECT indexes.indisvalid, indexes.indisready
                FROM pg_index AS indexes
                JOIN pg_class AS classes ON classes.oid = indexes.indexrelid
                JOIN pg_namespace AS namespaces
                  ON namespaces.oid = classes.relnamespace
                WHERE namespaces.nspname = current_schema()
                  AND classes.relname = 'idx_document_map_unit_tokens_token_lookup'
                """
            )
        ).one()

    assert index_state[0] is True
    assert index_state[1] is True


def test_should_add_per_channel_map_unit_bm25_statistics(
    migrated_head_engine: Engine,
) -> None:
    with migrated_head_engine.begin() as connection:
        columns = {
            str(row[0]): str(row[1])
            for row in connection.execute(
                text(
                    """
                    SELECT column_name, is_nullable
                    FROM information_schema.columns
                    WHERE table_schema = current_schema()
                      AND table_name = 'document_map_unit_indexes'
                      AND column_name IN (
                        'path_document_count', 'path_total_length',
                        'content_document_count', 'content_total_length'
                      )
                    """
                )
            ).all()
        }

    assert columns == {
        "path_document_count": "YES",
        "path_total_length": "YES",
        "content_document_count": "YES",
        "content_total_length": "YES",
    }


def test_should_upgrade_with_a_caller_owned_connection(
    alembic_engine: Engine,
) -> None:
    _upgrade_to_heads_with_external_connection(engine=alembic_engine)


def test_standalone_upgrade_should_preserve_a_caller_owned_connection(
    standalone_alembic_engine: Engine,
) -> None:
    _upgrade_to_heads_with_external_connection(engine=standalone_alembic_engine)


def test_should_replace_a_same_named_index_with_the_wrong_definition(
    alembic_engine: Engine,
) -> None:
    _upgrade_to_snapshot_parents(engine=alembic_engine)
    with alembic_engine.begin() as connection:
        connection.execute(
            text(
                """
                CREATE INDEX idx_document_chunks_revision_snapshot_order
                ON document_chunks (document_id)
                """
            )
        )

    _upgrade_to_heads(engine=alembic_engine)

    with alembic_engine.begin() as connection:
        index_definition = connection.execute(
            text(
                """
                SELECT indexdef
                FROM pg_indexes
                WHERE schemaname = current_schema()
                  AND tablename = 'document_chunks'
                  AND indexname = 'idx_document_chunks_revision_snapshot_order'
                """
            )
        ).scalar_one()

    assert "(document_id, job_result_id, sort_order, chunk_id, id)" in str(
        index_definition
    )


def test_api_standalone_mode_should_create_auth_user_table_before_migrations(
    standalone_alembic_engine: Engine,
) -> None:
    _upgrade_to_heads(engine=standalone_alembic_engine)

    with standalone_alembic_engine.begin() as connection:
        columns = set(
            connection.execute(
                text(
                    """
                    SELECT column_name
                    FROM information_schema.columns
                    WHERE table_name = 'user'
                    """
                )
            )
            .scalars()
            .all()
        )
        email_unique_count = int(
            connection.execute(
                text(
                    """
                    SELECT COUNT(*)
                    FROM pg_constraint
                    WHERE conrelid = '"user"'::regclass
                      AND contype = 'u'
                      AND conkey = ARRAY[
                          (
                              SELECT attnum::smallint
                              FROM pg_attribute
                              WHERE attrelid = '"user"'::regclass
                                AND attname = 'email'
                          )
                      ]
                    """
                )
            ).scalar_one()
        )
        insert_contract_user(
            connection,
            user_id=f"standalone-user-{uuid4().hex[:12]}",
        )

    assert {
        "id",
        "name",
        "email",
        "emailVerified",
        "image",
        "role",
        "createdAt",
        "updatedAt",
    }.issubset(columns)
    assert email_unique_count == 1


def test_agentic_retrieval_trace_schema_matches_orm(migrated_head_engine: Engine) -> None:
    with migrated_head_engine.begin() as connection:
        run_columns = set(
            connection.execute(
                text(
                    """
                    SELECT column_name
                    FROM information_schema.columns
                    WHERE table_name = 'retrieval_runs'
                    """
                )
            )
            .scalars()
            .all()
        )

    assert {
        "parent_run_id",
        "workflow_step_id",
        "workflow_plan",
    }.issubset(run_columns)
