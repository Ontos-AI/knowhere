"""Visual search contributes independently of textual hits."""

import asyncio

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from shared.services.retrieval.search import visual_discovery


@pytest.mark.asyncio
async def test_visual_channel_runs_while_text_is_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(visual_discovery.settings, "KNOWHERE_LEXICAL_BACKEND", "opensearch")
    monkeypatch.setattr(visual_discovery.settings, "VISUAL_RETRIEVAL_ENABLED", True)
    ready = asyncio.Event()

    async def text(db: AsyncSession, **kwargs: object) -> visual_discovery.DiscoveryResult:
        await asyncio.wait_for(ready.wait(), timeout=0.5)
        return visual_discovery.DiscoveryResult(status="discovery_done", payload={"fused_rows": []}, latency_ms=1)

    async def canSearch(db: AsyncSession, **kwargs: object) -> bool:
        return True

    async def visual(db: AsyncSession, **kwargs: object) -> visual_discovery.DiscoveryResult:
        assert db is not session
        ready.set()
        return visual_discovery.DiscoveryResult(status="discovery_done",
            payload={"fused_rows": [{"document_id": "scan", "chunk_id": "matching-page"}]}, latency_ms=1)

    monkeypatch.setattr(visual_discovery, "map_unit_discovery", text)
    monkeypatch.setattr(visual_discovery, "has_visual_query_embeddings", canSearch)
    monkeypatch.setattr(visual_discovery, "visual_page_discovery", visual)
    engine = create_async_engine("postgresql+asyncpg://unused:unused@127.0.0.1:1/unused")
    try:
        async with AsyncSession(engine) as session:
            result = await visual_discovery.hybrid_discovery(session, user_id="user",
                namespace="parallel-content", query="a chart", top_k=5)
            assert [row["chunk_id"] for row in result.payload["fused_rows"]] == ["matching-page"]
    finally:
        await engine.dispose()


class _VisualRow:
    def __init__(self, **mapping: object) -> None:
        self._mapping = mapping


def test_visual_hit_keeps_its_best_page_similarity() -> None:
    rows = visual_discovery._aggregate_visual_page_hits([
        _VisualRow(document_id="doc", chunk_id="scan", page_num=3, similarity=0.71),
        _VisualRow(document_id="doc", chunk_id="scan", page_num=4, similarity=0.52),
    ])

    assert len(rows) == 1
    assert rows[0]["page_similarity"] == 0.71
    assert rows[0]["matched_page_nums"] == [3, 4]


@pytest.mark.asyncio
async def test_fusion_keeps_page_similarity_only_on_visual_hits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(visual_discovery.settings, "KNOWHERE_LEXICAL_BACKEND", "opensearch")
    monkeypatch.setattr(visual_discovery.settings, "VISUAL_RETRIEVAL_ENABLED", True)

    async def text(db: AsyncSession, **kwargs: object) -> visual_discovery.DiscoveryResult:
        return visual_discovery.DiscoveryResult(status="discovery_done", payload={"fused_rows": [
            {"document_id": "doc", "chunk_id": "both", "chunk_type": "text"},
            {"document_id": "doc", "chunk_id": "words-only", "chunk_type": "text"},
        ]}, latency_ms=1)

    async def canSearch(db: AsyncSession, **kwargs: object) -> bool:
        return True

    async def visual(db: AsyncSession, **kwargs: object) -> visual_discovery.DiscoveryResult:
        return visual_discovery.DiscoveryResult(status="discovery_done", payload={"fused_rows": [
            {"document_id": "doc", "chunk_id": "both", "chunk_type": "text", "page_similarity": 0.64},
            {"document_id": "doc", "chunk_id": "page-only", "chunk_type": "text", "page_similarity": 0.58},
        ]}, latency_ms=1)

    monkeypatch.setattr(visual_discovery, "map_unit_discovery", text)
    monkeypatch.setattr(visual_discovery, "has_visual_query_embeddings", canSearch)
    monkeypatch.setattr(visual_discovery, "visual_page_discovery", visual)
    engine = create_async_engine("postgresql+asyncpg://unused:unused@127.0.0.1:1/unused")
    try:
        async with AsyncSession(engine) as session:
            result = await visual_discovery.hybrid_discovery(session, user_id="user",
                namespace="similarity", query="a chart", top_k=5)
    finally:
        await engine.dispose()

    similarity = {row["chunk_id"]: row.get("page_similarity") for row in result.payload["fused_rows"]}
    assert similarity == {"both": 0.64, "words-only": None, "page-only": 0.58}


@pytest.mark.asyncio
async def test_page_only_hit_survives_a_full_text_channel(monkeypatch: pytest.MonkeyPatch) -> None:
    """Text and page channels weigh equally: a page-only first hit outranks lower text hits."""
    monkeypatch.setattr(visual_discovery.settings, "KNOWHERE_LEXICAL_BACKEND", "opensearch")
    monkeypatch.setattr(visual_discovery.settings, "VISUAL_RETRIEVAL_ENABLED", True)

    async def text(db: AsyncSession, **kwargs: object) -> visual_discovery.DiscoveryResult:
        return visual_discovery.DiscoveryResult(status="discovery_done", payload={"fused_rows": [
            {"document_id": "doc", "chunk_id": "both", "chunk_type": "text"},
            {"document_id": "doc", "chunk_id": "words-second", "chunk_type": "text"},
            {"document_id": "doc", "chunk_id": "words-third", "chunk_type": "text"},
        ]}, latency_ms=1)

    async def canSearch(db: AsyncSession, **kwargs: object) -> bool:
        return True

    async def visual(db: AsyncSession, **kwargs: object) -> visual_discovery.DiscoveryResult:
        return visual_discovery.DiscoveryResult(status="discovery_done", payload={"fused_rows": [
            {"document_id": "doc", "chunk_id": "page-only", "chunk_type": "text", "page_similarity": 0.61},
            {"document_id": "doc", "chunk_id": "both", "chunk_type": "text", "page_similarity": 0.55},
        ]}, latency_ms=1)

    monkeypatch.setattr(visual_discovery, "map_unit_discovery", text)
    monkeypatch.setattr(visual_discovery, "has_visual_query_embeddings", canSearch)
    monkeypatch.setattr(visual_discovery, "visual_page_discovery", visual)
    engine = create_async_engine("postgresql+asyncpg://unused:unused@127.0.0.1:1/unused")
    try:
        async with AsyncSession(engine) as session:
            result = await visual_discovery.hybrid_discovery(session, user_id="user",
                namespace="equal-channels", query="a chart", top_k=3)
    finally:
        await engine.dispose()

    rows = result.payload["fused_rows"]
    assert [row["chunk_id"] for row in rows] == ["both", "page-only", "words-second"]
    assert [row["score"] for row in rows] == pytest.approx([1.5, 1.0, 0.5])


@pytest.mark.asyncio
async def test_public_response_names_the_page_embedding_model_only_with_page_similarity() -> None:
    from shared.services.ai.embedding import resolve_embedding_model
    from shared.services.retrieval.execution.response_projection import project_public_retrieval_response

    scored = await project_public_retrieval_response({"results": [
        {"chunk_id": "page", "chunk_type": "text", "content": "x", "page_similarity": 0.6},
        {"chunk_id": "words", "chunk_type": "text", "content": "y"},
    ]})
    unscored = await project_public_retrieval_response({"results": [
        {"chunk_id": "words", "chunk_type": "text", "content": "y"},
    ]})

    assert [row.get("page_similarity") for row in scored["results"]] == [0.6, None]
    assert scored["page_embedding_model"] == resolve_embedding_model()
    assert "page_embedding_model" not in unscored
