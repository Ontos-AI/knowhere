"""Nearest-page search ranks by the in-row prefix and answers by the full vector."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Iterator, Mapping, Sequence

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import Session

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
    from shared.services.retrieval.search.visual_discovery import (
        VisualQueryEmbedding,
        visual_page_discovery,
    )

    class _FixedQueryEmbedding(VisualQueryEmbedding):
        async def get(self) -> list[float]:
            return _QUERY_VECTOR

    async def search() -> list[int]:
        async with get_db_context() as database:
            result = await visual_page_discovery(
                database,
                user_id=_SCOPE.user_ref,
                namespace=_SCOPE.namespace_ref,
                query="chart",
                top_k=top_k,
                section_targets=section_targets,
                query_embedding=_FixedQueryEmbedding("chart"),
            )
        rows = result.payload["fused_rows"]
        assert all("nearest_page_count" not in row for row in rows)
        return [page for row in rows for page in row["matched_page_nums"]]

    return asyncio.run(search())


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
