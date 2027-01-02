"""Nearest-page search ranks by the in-row prefix and answers by the full vector."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Iterator, Mapping, Sequence
from importlib import import_module
from typing import Any

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.engine.interfaces import DBAPICursor
from sqlalchemy.orm import Session

from shared.services.retrieval.document_scope import DocumentScope
from shared.services.retrieval.section_target import SectionTarget
from shared.testing.contract_runtime import (
    PostgreSQLProcess,
    configure_contract_environment,
    get_contract_database_url,
    prepare_contract_storage,
)
from tests.support.publication_benchmark_support import ensure_benchmark_import_path

ensure_benchmark_import_path()

from scripts.publication_benchmark.publication_execution import (  # noqa: E402
    PublicationScope,
    seed_publication_fixture,
)

_DIMENSIONS: int = 3072
_PREFIX_DIMENSIONS: int = 768
_DOCUMENT_ID: str = "doc_page_ranking"
_SCOPE: PublicationScope = PublicationScope(
    user_ref="page-ranking-user",
    namespace_ref="page-ranking",
    source_file_name="scan.pdf",
    job_ref="page-ranking-job",
    revision_ref="page-ranking-result",
)
_QUERY_VECTOR: list[float] = [1.0] + [0.0] * (_DIMENSIONS - 1)


def _vector(values: Mapping[int, float]) -> list[float]:
    vector: list[float] = [0.0] * _DIMENSIONS
    for index, value in values.items():
        vector[index] = value
    return vector


def _vector_with_similarity(similarity: float) -> list[float]:
    """A unit vector whose prefix and full vector agree on the similarity."""
    return _vector({0: similarity, 1: math.sqrt(1.0 - similarity**2)})


@pytest.fixture(params=["postgresql", "opensearch"])
def engine(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    postgresql_proc: PostgreSQLProcess,
) -> Iterator[Engine]:
    configure_contract_environment(monkeypatch, postgresql_proc)
    asyncio.run(prepare_contract_storage())
    from shared.core.config import settings

    monkeypatch.setattr(settings, "KNOWHERE_LEXICAL_BACKEND", request.param)
    monkeypatch.setattr(settings, "VISUAL_RETRIEVAL_ENABLED", True)
    # Contract setup reloads retrieval modules for each backend.
    discovery = import_module("shared.services.retrieval.search.visual_discovery")
    monkeypatch.setattr(discovery, "embed_query", lambda *args, **kwargs: _QUERY_VECTOR)
    database_url = make_url(get_contract_database_url()).set(
        drivername="postgresql+psycopg2"
    )
    engine: Engine = create_engine(database_url)
    try:
        yield engine
    finally:
        engine.dispose()


def _seed_document(
    engine: Engine,
    *,
    vectors_by_page: Mapping[int, list[float]],
    hidden_pages: Sequence[int] = (),
    second_section_pages: Sequence[int] = (),
) -> None:
    from shared.models.database.document import (
        Document,
        DocumentChunk,
        DocumentPageEmbedding,
        DocumentSection,
    )

    identity: dict[str, str] = {
        "user_id": _SCOPE.user_ref,
        "namespace": _SCOPE.namespace_ref,
        "document_id": _DOCUMENT_ID,
        "job_result_id": _SCOPE.revision_ref,
    }
    with Session(engine) as session:
        seed_publication_fixture(session, scope=_SCOPE)
        session.add(
            Document(
                document_id=_DOCUMENT_ID,
                user_id=_SCOPE.user_ref,
                namespace=_SCOPE.namespace_ref,
                status="active",
                source_file_name=_SCOPE.source_file_name,
                current_job_result_id=_SCOPE.revision_ref,
            )
        )
        session.flush()
        for name in ("First", "Second"):
            session.add(
                DocumentSection(
                    section_id=f"section-{name}",
                    section_path=f"{_SCOPE.source_file_name} / {name}",
                    section_title=name,
                    **identity,
                )
            )
        session.flush()
        for page, vector in vectors_by_page.items():
            session.add(
                DocumentPageEmbedding(
                    id=f"vector-{page}",
                    chunk_id=f"page-{page}",
                    page_num=page,
                    embedding=vector,
                    **identity,
                )
            )
            if page in hidden_pages:
                continue
            section: str = "Second" if page in second_section_pages else "First"
            session.add(
                DocumentChunk(
                    id=f"row-{page}",
                    chunk_id=f"page-{page}",
                    section_id=f"section-{section}",
                    chunk_type="page",
                    content="",
                    chunk_metadata={"page_nums": [page]},
                    sort_order=page,
                    **identity,
                )
            )
        session.commit()


def _search_pages(
    *, top_k: int, section_targets: list[SectionTarget] | None = None
) -> list[int]:
    from shared.core.database import get_db_context
    from shared.services.retrieval.search.visual_discovery import visual_page_discovery

    async def search() -> list[int]:
        async with get_db_context() as database:
            result = await visual_page_discovery(
                database,
                user_id=_SCOPE.user_ref,
                namespace=_SCOPE.namespace_ref,
                query="chart",
                top_k=top_k,
                section_targets=section_targets,
            )
        rows = result.payload["fused_rows"]
        assert all("nearest_page_count" not in row for row in rows)
        return [page for row in rows for page in row["matched_page_nums"]]

    return asyncio.run(search())


def _lookup_section_pages(
    rows: list[dict[str, Any]],
    *,
    document_scope: DocumentScope = DocumentScope(),
    revision_pins: Mapping[str, str] | None = None,
    reuse_query_vector: bool = False,
) -> int:
    from shared.core.database import get_db_context
    from shared.services.retrieval.search.visual_discovery import (
        VisualQueryEmbedding,
        light_unrefined_section_pages,
    )

    queries: list[str] = []

    def capture_query(
        connection: object, cursor: object, statement: str, *args: object
    ) -> None:
        if "document_page_embeddings" in statement:
            queries.append(statement)

    async def search() -> None:
        embedding = VisualQueryEmbedding("chart")
        if reuse_query_vector:
            await embedding.get()
        async with get_db_context() as database:
            connection = await database.connection()
            event.listen(connection.sync_connection, "before_cursor_execute", capture_query)
            try:
                await light_unrefined_section_pages(
                    database,
                    user_id=_SCOPE.user_ref,
                    namespace=_SCOPE.namespace_ref,
                    query="chart",
                    rows=rows,
                    document_scope=document_scope,
                    revision_pins=revision_pins,
                    query_embedding=embedding,
                )
            finally:
                event.remove(connection.sync_connection, "before_cursor_execute", capture_query)

    asyncio.run(search())
    return len(queries)


def _coarse_hit(section: str, page: int) -> dict[str, Any]:
    return {
        "document_id": _DOCUMENT_ID,
        "chunk_id": f"page-{page}",
        "chunk_type": "page",
        "section_path": f"scan.pdf / {section}",
        "chunk_metadata": {"enrichment_state": "coarse"},
    }


def test_section_search_reuses_query_vector_without_another_availability_probe(engine: Engine) -> None:
    _seed_document(engine, vectors_by_page={1: _QUERY_VECTOR})
    rows = [_coarse_hit("First", 1)]
    queries = _lookup_section_pages(rows, reuse_query_vector=True)
    assert rows[0]["matched_page_nums"] == [1]
    assert queries == 1

    excluded = [_coarse_hit("First", 1)]
    _lookup_section_pages(
        excluded, document_scope=DocumentScope(include=frozenset({"another"})), reuse_query_vector=True
    )
    assert "matched_page_nums" not in excluded[0]


def test_section_lookups_share_one_ranking_query_and_keep_separate_limits(
    engine: Engine,
) -> None:
    # With page 1 hidden, pages 2..200 take the first 199 prefix places.
    # Pages 201 and 202 beat all of them on full vectors. Only 201 qualifies.
    _seed_document(
        engine,
        vectors_by_page={
            **{
                page: _vector({0: 1.0, _PREFIX_DIMENSIONS + 1: 1.0 + page * 0.01})
                for page in range(1, 201)
            },
            201: _vector_with_similarity(0.9),
            202: _vector_with_similarity(0.8),
            **{page: _vector_with_similarity(0.1) for page in range(203, 231)},
        },
        second_section_pages=(229, 230),
        hidden_pages=(1,),
    )
    rows: list[dict[str, Any]] = [
        _coarse_hit("First", 10),
        _coarse_hit("First", 11),
        _coarse_hit("First", 201),
        _coarse_hit("First", 202),
        _coarse_hit("Second", 230),
    ]
    query_count: int = _lookup_section_pages(rows)
    assert [row.get("matched_page_nums") for row in rows] == [[10], None, [201], None, [230]]
    # Allow an existence check and one ranking query across all requested sections.
    assert 1 <= query_count <= 2


@pytest.mark.parametrize("parent_first", [False, True])
def test_overlapping_sections_keep_last_match_and_narrow_text_to_visible_pages(
    engine: Engine, parent_first: bool,
) -> None:
    _seed_document(
        engine,
        vectors_by_page={
            **{page: _vector_with_similarity(0.99 - page * 0.01) for page in range(1, 10)},
            10: _vector({0: 0.3, _PREFIX_DIMENSIONS + 1: 0.954}),
            11: _vector_with_similarity(0.8),
        },
        second_section_pages=(10, 11),
    )
    with engine.begin() as connection:
        connection.execute(text(
            "UPDATE document_sections SET section_path = 'scan.pdf / First / Child' "
            "WHERE section_id = 'section-Second'"
        ))
        connection.execute(text(
            """UPDATE document_chunks SET chunk_metadata = '{"page_nums":[10,11,11]}'
               WHERE id = 'row-10'"""
        ))

    child: dict[str, Any] = _coarse_hit("First / Child", 10)
    child["chunk_metadata"]["page_texts"] = [
        {"page_num": 10, "text": "earlier"},
        {"page_num": 11, "text": "later"},
    ]
    # The child ranks both pages. The parent has nine closer pages
    # and room only for page 11, even though the prefix prefers page 10.
    parent: dict[str, Any] = _coarse_hit("First", 1)
    shared: dict[str, Any] = _coarse_hit("First / Child", 11)
    rows: list[dict[str, Any]] = [parent, child, shared] if parent_first else [child, parent, shared]
    _lookup_section_pages(rows)
    assert parent["matched_page_nums"] == [1]
    assert shared["matched_page_nums"] == [11]
    assert child["matched_page_nums"] == ([11, 10] if parent_first else [11])
    assert child["content"] == ("earlier\n\nlater" if parent_first else "later")


@pytest.mark.parametrize(
    ("scope", "pins"),
    [
        (DocumentScope(exclude=frozenset({_DOCUMENT_ID})), None),
        (DocumentScope(), {_DOCUMENT_ID: "different-revision"}),
    ],
)
def test_section_targets_cannot_expand_the_request_read_view(
    engine: Engine, scope: DocumentScope, pins: Mapping[str, str] | None,
) -> None:
    _seed_document(
        engine,
        vectors_by_page={1: _vector_with_similarity(0.9), 2: _vector_with_similarity(0.8)},
        second_section_pages=(2,),
    )
    rows = [_coarse_hit("First", 1), _coarse_hit("Second", 2)]
    _lookup_section_pages(rows, document_scope=scope, revision_pins=pins)
    assert all("matched_page_nums" not in row for row in rows)


def test_full_vectors_decide_the_final_order(engine: Engine) -> None:
    tail: int = _PREFIX_DIMENSIONS + 100
    _seed_document(
        engine,
        vectors_by_page={
            # Same direction as the query within the prefix, far from it overall.
            1: _vector({0: 0.3, tail: 0.954}),
            2: _vector_with_similarity(0.9),
            3: _vector_with_similarity(0.6),
        },
    )

    assert _search_pages(top_k=2) == [2, 3]


def test_multi_page_hits_transfer_each_chunk_once_in_rank_order(engine: Engine) -> None:
    """Two overlapping chunks cover three hits with a fourth hidden page."""
    from shared.models.database.document import DocumentChunk

    _seed_document(
        engine,
        vectors_by_page={
            1: _vector_with_similarity(0.6),
            2: _vector_with_similarity(0.8),
            3: _vector_with_similarity(0.9),
            4: _vector_with_similarity(0.99),
        },
        hidden_pages=(3, 4),
    )
    with Session(engine) as session:
        first = session.get(DocumentChunk, "row-1")
        second = session.get(DocumentChunk, "row-2")
        assert first is not None and second is not None
        first.content = "large chapter " * 8192
        # A wide chapter includes legacy string page numbers and unrelated pages.
        first.chunk_metadata = {"page_nums": [1, "02", 3, "unknown", None, *range(5, 500)]}
        second.content = "overlapping chapter"
        second.chunk_metadata = {"page_nums": [2, 3]}
        session.commit()

    from shared.core.database import get_db_context
    from shared.services.retrieval.search.visual_discovery import visual_page_discovery

    payload_counts: list[int] = []

    def count_payloads(connection: object, cursor: DBAPICursor, *args: object) -> None:
        columns = {column[0] for column in cursor.description or ()}
        if {"content", "chunk_metadata", "similarity"} <= columns:
            payload_counts.append(cursor.rowcount)

    async def search() -> None:
        async with get_db_context() as database:
            bind = database.get_bind()
            event.listen(bind, "after_cursor_execute", count_payloads)
            try:
                result = await visual_page_discovery(
                    database,
                    user_id=_SCOPE.user_ref,
                    namespace=_SCOPE.namespace_ref,
                    query="chart",
                    top_k=3,
                )
            finally:
                event.remove(bind, "after_cursor_execute", count_payloads)
        rows = result.payload["fused_rows"]
        assert [row["chunk_id"] for row in rows] == ["page-1", "page-2"]
        assert [row["matched_page_nums"] for row in rows] == [[3, 2, 1], [3, 2]]
        assert [row["content"] for row in rows] == ["large chapter " * 8192, "overlapping chapter"]
        assert all(row["page_similarity"] == pytest.approx(0.9, abs=0.001) for row in rows)
        assert payload_counts == [2]

    asyncio.run(search())


def test_hybrid_search_checks_page_availability_once(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    from shared.core.config import settings
    from shared.core.database import get_db_context
    from shared.services.retrieval.search import visual_discovery

    _seed_document(engine, vectors_by_page={1: _QUERY_VECTOR})
    checks: list[str] = []

    def record_check(connection: object, cursor: DBAPICursor, statement: str, *args: object) -> None:
        if "SELECT EXISTS" in statement and "document_page_embeddings" in statement:
            checks.append(statement)

    async def empty_text(*args: object, **kwargs: object) -> visual_discovery.DiscoveryResult:
        return visual_discovery.DiscoveryResult(status="discovery_done", payload={"fused_rows": []})

    monkeypatch.setattr(visual_discovery, "map_unit_discovery", empty_text)

    async def search() -> None:
        async with get_db_context() as database:
            bind = database.get_bind()
            event.listen(bind, "after_cursor_execute", record_check)
            try:
                result = await visual_discovery.hybrid_discovery(
                    database, user_id=_SCOPE.user_ref, namespace=_SCOPE.namespace_ref, query="chart", top_k=1,
                )
            finally:
                event.remove(bind, "after_cursor_execute", record_check)
        assert [row["matched_page_nums"] for row in result.payload["fused_rows"]] == [[1]]
        assert len(checks) == 1, settings.KNOWHERE_LEXICAL_BACKEND

    asyncio.run(search())


@pytest.mark.parametrize("mapped", [False, True])
def test_batch_does_not_rank_unmapped_vectors_and_still_requires_the_provider(
    engine: Engine, monkeypatch: pytest.MonkeyPatch, mapped: bool,
) -> None:
    from shared.core.config import settings
    from shared.core.database import get_db_context
    from shared.services.retrieval.search import visual_discovery

    _seed_document(engine, vectors_by_page={1: _QUERY_VECTOR, 2: _vector_with_similarity(0.9)})
    with engine.begin() as connection:
        connection.execute(text(
            "UPDATE document_chunks SET chunk_metadata='{}' WHERE document_id=:doc "
            "AND (:no_mapping OR chunk_id='page-1')"
        ), {"doc": _DOCUMENT_ID, "no_mapping": not mapped})
    ranked: list[str] = []
    calls: list[str] = []

    def record_rank(connection: object, cursor: DBAPICursor, statement: str, *args: object) -> None:
        if "nearest_pages AS MATERIALIZED" in statement:
            ranked.append(statement)

    def embed(query: str, **kwargs: object) -> list[float]:
        calls.append(query)
        return _QUERY_VECTOR

    async def empty_text(*args: object, **kwargs: object) -> visual_discovery.DiscoveryResult:
        return visual_discovery.DiscoveryResult(status="discovery_done", payload={"fused_rows": []})

    monkeypatch.setattr(visual_discovery, "map_unit_discovery", empty_text)
    monkeypatch.setattr(visual_discovery, "embed_query", embed)

    async def search() -> None:
        async with get_db_context() as database, visual_discovery.VisualQueryEmbedding.share_for_batch("chart") as vector:
            bind = database.get_bind()
            event.listen(bind, "after_cursor_execute", record_rank)
            try:
                result = await visual_discovery.hybrid_discovery(
                    database, user_id=_SCOPE.user_ref, namespace=_SCOPE.namespace_ref, query="chart",
                    top_k=1, query_embedding=vector,
                )
            finally:
                event.remove(bind, "after_cursor_execute", record_rank)
        assert [row["matched_page_nums"] for row in result.payload["fused_rows"]] == ([[2]] if mapped else [])
        assert calls == ["chart"]
        if settings.KNOWHERE_LEXICAL_BACKEND == "opensearch":
            assert bool(ranked) == mapped

    asyncio.run(search())


def test_equal_chunk_ids_keep_the_publication_row_identity(engine: Engine) -> None:
    from shared.core.config import settings
    from shared.models.database.document import DocumentChunk

    _seed_document(
        engine,
        vectors_by_page={page: _vector_with_similarity(page / 4) for page in (1, 2, 3)},
        hidden_pages=(3,),
    )
    with Session(engine) as session:
        first = session.get(DocumentChunk, "row-1")
        second = session.get(DocumentChunk, "row-2")
        assert first is not None and second is not None
        first.chunk_metadata = {"page_nums": [1, 3]}
        second.chunk_id = first.chunk_id
        session.commit()

    # Additive publication keeps separate rows even for identical content.
    # Other corpora merge the hits by chunk ID in nearest-page order.
    expected = [3, 1, 2] if settings.KNOWHERE_LEXICAL_BACKEND == "opensearch" else [3, 2, 1]
    assert _search_pages(top_k=3) == expected


def test_hidden_pages_do_not_take_result_places(engine: Engine) -> None:
    hidden_pages: range = range(1, 13)
    _seed_document(
        engine,
        vectors_by_page={
            page: _vector_with_similarity(0.99 - page * 0.01) for page in range(1, 21)
        },
        hidden_pages=hidden_pages,
    )

    assert _search_pages(top_k=5) == [13, 14, 15, 16, 17]


def test_section_filter_applies_before_pages_are_dropped(engine: Engine) -> None:
    second_section_pages: tuple[int, ...] = (229, 230)
    _seed_document(
        engine,
        vectors_by_page={
            page: _vector_with_similarity(0.99 - page * 0.001) for page in range(1, 231)
        },
        second_section_pages=second_section_pages,
    )

    pages: list[int] = _search_pages(
        top_k=5,
        section_targets=[SectionTarget(_DOCUMENT_ID, f"{_SCOPE.source_file_name} / Second")],
    )

    assert pages == list(second_section_pages)


def test_rows_without_a_prefix_are_ranked_by_their_full_vector(engine: Engine) -> None:
    _seed_document(
        engine,
        vectors_by_page={
            page: _vector_with_similarity(0.99 - page * 0.01) for page in range(1, 9)
        },
    )
    with engine.begin() as connection:
        connection.execute(
            text(
                "UPDATE document_page_embeddings SET embedding_prefix = NULL "
                "WHERE page_num IN (1, 3)"
            )
        )

    assert _search_pages(top_k=4) == [1, 2, 3, 4]


def test_prefix_follows_the_full_vector_and_stays_in_the_row(engine: Engine) -> None:
    _seed_document(engine, vectors_by_page={1: _vector_with_similarity(0.5)})
    mismatch_query = text(
        "SELECT count(*) FROM document_page_embeddings WHERE embedding_prefix "
        "IS DISTINCT FROM CAST(subvector(embedding, 1, 768) AS halfvec(768))"
    )
    with engine.begin() as connection:
        assert connection.scalar(mismatch_query) == 0
        connection.execute(
            text("UPDATE document_page_embeddings SET embedding = CAST(:value AS halfvec)"),
            {"value": str(_vector_with_similarity(0.8))},
        )
        assert connection.scalar(mismatch_query) == 0
        assert (
            connection.scalar(
                text(
                    "SELECT attstorage FROM pg_attribute "
                    "WHERE attrelid = 'document_page_embeddings'::regclass "
                    "AND attname = 'embedding_prefix'"
                )
            )
            == "p"
        )
