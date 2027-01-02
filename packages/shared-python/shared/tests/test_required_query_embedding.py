"""Required visual retrieval failures cannot become successful partial answers."""

import asyncio
import threading
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock

import pytest

from shared.services.retrieval.required_query_embedding import (
    RequiredQueryEmbeddingException,
)
from shared.services.retrieval.agent_explore.dispatch import dispatch_tool_call
from shared.services.retrieval.agent_tools.registry import (
    ToolContext,
    ToolRegistry,
    ToolSpec,
)
from shared.services.retrieval.corpus_revision_context import CorpusRevisionContext
from shared.services.retrieval.search import visual_discovery


@pytest.mark.asyncio
async def test_cancelling_one_visual_consumer_keeps_the_provider_call_for_peers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release = threading.Event()
    calls: list[str] = []

    def embed(query: str, *, usage_task: str) -> list[float]:
        calls.append(query)
        loop.call_soon_threadsafe(started.set)
        assert release.wait(timeout=10)
        return [0.1] * 3072

    monkeypatch.setattr(visual_discovery, "embed_query", embed)
    async with visual_discovery.VisualQueryEmbedding.share_for_batch("chart") as embedding:
        assert not embedding.has_vector and not calls
        first = asyncio.create_task(embedding.get())
        second = asyncio.create_task(embedding.get())
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
        finally:
            release.set()
        assert (await second)["query_embedding_prefix"]
        assert embedding.has_vector
    assert calls == ["chart"]


@pytest.mark.asyncio
@pytest.mark.parametrize("has_pages", [False, True])
async def test_batch_starts_encoding_only_after_visible_pages_are_confirmed(
    monkeypatch: pytest.MonkeyPatch, has_pages: bool,
) -> None:
    from shared.services.retrieval.corpus_storage import CorpusStorage

    calls = Mock(return_value=[0.1] * 3072)
    monkeypatch.setattr(visual_discovery, "embed_query", calls)
    storage = Mock()
    storage.usesAdditivePublication.return_value = True
    monkeypatch.setattr(CorpusStorage, "resolve_namespace", Mock(return_value=storage))
    monkeypatch.setattr(visual_discovery, "AsyncSession", Mock(return_value=AsyncMock()))
    monkeypatch.setattr(visual_discovery, "own_read_session", Mock())

    async def check(*args: object, **kwargs: object) -> bool:
        calls.assert_not_called()
        return has_pages

    async def release(db: object) -> None:
        # The batch can start encoding while returning its first read connection.
        if has_pages:
            async with asyncio.timeout(1):
                while not calls.called:
                    await asyncio.sleep(0.005)

    empty = visual_discovery.DiscoveryResult(status="discovery_done", payload={"fused_rows": []})
    monkeypatch.setattr(visual_discovery, "release_read_connection", release)
    monkeypatch.setattr(visual_discovery, "has_visual_query_embeddings", check)
    monkeypatch.setattr(visual_discovery, "_has_page_mappings", AsyncMock(return_value=True))
    monkeypatch.setattr(visual_discovery, "map_unit_discovery", AsyncMock(return_value=empty))
    monkeypatch.setattr(visual_discovery, "visual_page_discovery", AsyncMock(return_value=empty))
    monkeypatch.setattr(visual_discovery.settings, "VISUAL_RETRIEVAL_ENABLED", True)
    async with visual_discovery.VisualQueryEmbedding.share_for_batch("chart") as embedding:
        await visual_discovery.hybrid_discovery(
            Mock(), user_id="owner", namespace="library", query="chart", top_k=6, query_embedding=embedding,
        )
        if has_pages:
            assert (await embedding.get())["query_embedding"]
        assert calls.call_count == int(has_pages)


@pytest.mark.asyncio
async def test_visual_discovery_marks_required_embedding_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = Mock()
    db.execute = AsyncMock()
    db.execute.return_value = Mock()
    db.execute.return_value.scalar.return_value = True
    monkeypatch.setattr(visual_discovery.settings, "VISUAL_RETRIEVAL_ENABLED", True)

    def fail_embedding(*args: object, **kwargs: object) -> list[float]:
        raise RuntimeError("provider unavailable")

    monkeypatch.setattr(visual_discovery, "embed_query", fail_embedding)
    with pytest.raises(RequiredQueryEmbeddingException):
        await visual_discovery.visual_page_discovery(
            db, user_id="u", namespace="n", query="q", top_k=1
        )


@pytest.mark.asyncio
async def test_registry_and_dispatch_propagate_required_embedding_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shared.services.retrieval.agent_explore import dispatch

    registry = ToolRegistry()

    async def fail_tool(ctx: ToolContext, args: dict[str, object]):
        raise RequiredQueryEmbeddingException(internal_message="provider unavailable")

    registry.register(
        ToolSpec(
            name="test.recall",
            description="test",
            json_schema={"type": "object"},
            run=fail_tool,
        )
    )
    monkeypatch.setattr(dispatch, "REGISTRY", registry)

    @asynccontextmanager
    async def open_db():
        yield Mock()

    with CorpusRevisionContext.bind({"d": "r"}):
        with pytest.raises(RequiredQueryEmbeddingException):
            await dispatch_tool_call(
                "test.recall", {}, db_factory=open_db, user_id="u", namespace="n"
            )


@pytest.mark.asyncio
async def test_invalid_tool_arguments_still_return_normal_error() -> None:
    registry = ToolRegistry()
    result = await registry.dispatch("unknown", Mock(), {})
    assert result.error == "unknown tool: unknown"


@pytest.mark.asyncio
async def test_hybrid_does_not_return_lexical_hits_after_required_visual_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    from shared.services.retrieval.search.map_unit_discovery import DiscoveryResult

    monkeypatch.setattr(visual_discovery.settings, "KNOWHERE_LEXICAL_BACKEND", "postgresql")
    monkeypatch.setattr(visual_discovery.settings, "VISUAL_RETRIEVAL_ENABLED", True)
    monkeypatch.setattr(visual_discovery, "map_unit_discovery", AsyncMock(return_value=DiscoveryResult(
        status="discovery_done", payload={"fused_rows": [{"chunk_id": "lexical-hit"}]},
    )))
    monkeypatch.setattr(visual_discovery, "visual_page_discovery", AsyncMock(side_effect=RequiredQueryEmbeddingException(internal_message="provider unavailable")))
    with pytest.raises(RequiredQueryEmbeddingException):
        await visual_discovery.hybrid_discovery(Mock(), user_id="u", namespace="n", query="q", top_k=1)


@pytest.mark.asyncio
async def test_hybrid_reuses_one_query_vector_across_coarse_sections(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shared.services.retrieval.search.map_unit_discovery import DiscoveryResult

    # The PostgreSQL route uses one session for both discovery channels.
    monkeypatch.setattr(visual_discovery.settings, "KNOWHERE_LEXICAL_BACKEND", "postgresql")
    has_embeddings = Mock(scalar=Mock(return_value=True))

    def section_row(page: int) -> Mock:
        return Mock(position=page, _mapping={
            "document_id": "d", "chunk_id": f"p{page}", "page_num": page, "similarity": 0.9,
        })

    database_results: list[Mock] = [
        has_embeddings,
        Mock(all=Mock(return_value=[Mock(nearest_page_count=1, _mapping={
            "document_id": "d", "chunk_id": "p5", "matched_page_nums": [5], "similarity": 0.9,
        })])),
        Mock(all=Mock(return_value=[section_row(page) for page in range(1, 5)])),
    ]
    db = Mock(execute=AsyncMock(side_effect=database_results))
    embed = Mock(return_value=[0.25, 0.5] * 1536)
    dimensions: list[int] = []
    encode = visual_discovery.HalfVector.to_text

    def record_encoding(vector: visual_discovery.HalfVector) -> str:
        dimensions.append(len(vector.to_list()))
        return encode(vector)

    monkeypatch.setattr(visual_discovery.HalfVector, "to_text", record_encoding)
    lexical_rows: list[dict[str, object]] = [
        {"document_id": "d", "chunk_id": f"p{page}", "section_path": str(page),
         "chunk_type": "page", "chunk_metadata": {"enrichment_state": "coarse"}}
        for page in range(1, 5)
    ]
    monkeypatch.setattr(visual_discovery.settings, "VISUAL_RETRIEVAL_ENABLED", True)
    monkeypatch.setattr(visual_discovery, "embed_query", embed)
    monkeypatch.setattr(visual_discovery, "map_unit_discovery", AsyncMock(return_value=DiscoveryResult(
        status="discovery_done", payload={"fused_rows": lexical_rows},
    )))

    result = await visual_discovery.hybrid_discovery(db, user_id="u", namespace="n", query="q", top_k=5)

    assert {row["chunk_id"]: row.get("matched_page_nums") for row in result.payload["fused_rows"]} == {
        f"p{page}": [page] for page in range(1, 6)
    }
    embed.assert_called_once_with("q", usage_task="retrieval.query_embed")
    # One availability probe, the initial ranking, then one batched section lookup.
    assert db.execute.await_count == 3
    assert sorted(dimensions) == [768, 3072]
    initial, sections = [call.args[1] for call in db.execute.await_args_list[1:]]
    for key in ("query_embedding", "query_embedding_prefix"):
        assert initial[key] == sections[key]


async def test_hybrid_keeps_lexical_pages_when_visual_hit_uses_another_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shared.services.retrieval.search.map_unit_discovery import DiscoveryResult

    monkeypatch.setattr(visual_discovery.settings, "KNOWHERE_LEXICAL_BACKEND", "postgresql")
    lexical_row: dict[str, object] = {
        "document_id": "document",
        "chunk_id": "shared-chunk",
        "build_id": "captured-build",
        "chunk_type": "page",
        "chunk_metadata": {"enrichment_state": "refined"},
        "matched_page_nums": [2],
        "score": 0.7,
    }
    visual_row: dict[str, object] = {
        "document_id": "document",
        "chunk_id": "shared-chunk",
        "visual_build_id": "later-build",
        "matched_page_nums": [7],
    }
    monkeypatch.setattr(visual_discovery.settings, "VISUAL_RETRIEVAL_ENABLED", True)
    monkeypatch.setattr(
        visual_discovery, "map_unit_discovery",
        AsyncMock(return_value=DiscoveryResult(
            status="discovery_done", payload={"fused_rows": [lexical_row]},
        )),
    )
    monkeypatch.setattr(
        visual_discovery, "visual_page_discovery",
        AsyncMock(return_value=DiscoveryResult(
            status="discovery_done", payload={"fused_rows": [visual_row]},
        )),
    )

    result = await visual_discovery.hybrid_discovery(
        Mock(), user_id="u", namespace="n", query="q", top_k=1,
    )

    assert result.payload["fused_rows"] == [lexical_row]


async def test_section_lighting_does_not_copy_pages_from_another_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lexical_row = {
        "document_id": "document",
        "chunk_id": "shared-chunk",
        "build_id": "captured-build",
        "chunk_type": "page",
        "section_path": "Root / Section",
        "chunk_metadata": {"enrichment_state": "coarse"},
    }
    monkeypatch.setattr(visual_discovery.settings, "VISUAL_RETRIEVAL_ENABLED", True)
    monkeypatch.setattr(visual_discovery, "embed_query", Mock(return_value=[0.25, 0.5]))
    database: Mock = Mock(execute=AsyncMock(side_effect=[
        Mock(scalar=Mock(return_value=True)),
        Mock(all=Mock(return_value=[Mock(position=1, _mapping={
            "document_id": "document",
            "chunk_id": "shared-chunk",
            "visual_build_id": "later-build",
            "page_num": 7,
            "similarity": 0.9,
        })])),
    ]))

    await visual_discovery.light_unrefined_section_pages(
        database, user_id="u", namespace="n", query="q", rows=[lexical_row],
    )

    assert "matched_page_nums" not in lexical_row


async def test_inline_visual_assets_hydrate_against_the_scored_page_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shared.services.retrieval.lexical.reader import PublishedLexicalRead

    reader = Mock(
        scope=Mock(namespace="n", ownerId="u"),
        manifestId=None,
        builds={"d": "captured-build"},
    )
    database = Mock(execute=AsyncMock(side_effect=[
        Mock(scalar=Mock(return_value=True)),
        Mock(all=Mock(return_value=[Mock(nearest_page_count=1, _mapping={
            "document_id": "d",
            "chunk_id": "page",
            "chunk_type": "page",
            "visual_build_id": "captured-build",
            "chunk_metadata": {"connect_to": [{"target": "chart"}]},
            "matched_page_nums": [3],
            "similarity": 0.8,
        })])),
    ]))
    connected = AsyncMock(return_value=[{
        "document_id": "d", "chunk_id": "chart", "chunk_type": "image",
        "build_id": "captured-build",
    }])
    monkeypatch.setattr(PublishedLexicalRead, "current", lambda: reader)
    monkeypatch.setattr(visual_discovery.settings, "KNOWHERE_LEXICAL_BACKEND", "postgresql")
    monkeypatch.setattr(visual_discovery.settings, "VISUAL_RETRIEVAL_ENABLED", True)
    monkeypatch.setattr(visual_discovery, "embed_query", Mock(return_value=[0.25, 0.5]))
    monkeypatch.setattr(visual_discovery, "hydrate_connected_target_rows", connected)

    result = await visual_discovery.visual_page_discovery(
        database, user_id="u", namespace="n", query="q", top_k=1, chunk_types={"image"},
    )

    page = connected.await_args.kwargs["rows"][0]
    assert page["matched_page_nums"] == [3]
    assert page["build_id"] == "captured-build"
    assert page["uses_inline_build"] is True
    assert result.payload["fused_rows"][0]["visual_build_id"] == "captured-build"
