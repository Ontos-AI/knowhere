"""A search holds no database connection while it waits for something else."""

from collections.abc import AsyncIterator
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from shared.services.retrieval.hydration import result_assembly
from shared.services.retrieval.read_connection import own_read_session
from shared.services.retrieval.search import visual_discovery


@pytest_asyncio.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    """A session on this engine can begin a transaction; only a query would connect."""
    unused = create_async_engine("postgresql+asyncpg://unused:unused@127.0.0.1:1/unused")
    yield unused
    await unused.dispose()


def _found(*chunk_ids: str) -> visual_discovery.DiscoveryResult:
    return visual_discovery.DiscoveryResult(status="discovery_done", payload={"fused_rows": [
        {"document_id": "doc", "chunk_id": chunk_id, "chunk_type": "text"} for chunk_id in chunk_ids
    ]}, latency_ms=1)


@pytest.mark.asyncio
@pytest.mark.parametrize("has_embeddings", [False, True])
async def test_page_image_check_is_released_before_text_search(
    monkeypatch: pytest.MonkeyPatch, engine: AsyncEngine, has_embeddings: bool,
) -> None:
    monkeypatch.setattr(visual_discovery.settings, "KNOWHERE_LEXICAL_BACKEND", "opensearch")
    monkeypatch.setattr(visual_discovery.settings, "VISUAL_RETRIEVAL_ENABLED", True)
    checked: list[AsyncSession] = []
    held: list[bool] = []

    async def check(db: AsyncSession, **kwargs: object) -> bool:
        await db.begin()
        checked.append(db)
        return has_embeddings

    async def text(db: AsyncSession, **kwargs: object) -> visual_discovery.DiscoveryResult:
        held.append(checked[0].in_transaction())
        return _found("words")

    async def visual(db: AsyncSession, **kwargs: object) -> visual_discovery.DiscoveryResult:
        return _found("page")

    monkeypatch.setattr(visual_discovery, "has_visual_query_embeddings", check)
    monkeypatch.setattr(visual_discovery, "map_unit_discovery", text)
    monkeypatch.setattr(visual_discovery, "visual_page_discovery", visual)
    async with AsyncSession(engine) as session:
        result = await visual_discovery.hybrid_discovery(
            session, user_id="user", namespace="release", query="a chart", top_k=5)

    assert held == [False]
    expected = ["words", "page"] if has_embeddings else ["words"]
    assert [row["chunk_id"] for row in result.payload["fused_rows"]] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("is_owned", [True, False])
async def test_only_an_owned_read_is_released_for_the_query_vector(
    monkeypatch: pytest.MonkeyPatch, engine: AsyncEngine, is_owned: bool,
) -> None:
    monkeypatch.setattr(visual_discovery.settings, "VISUAL_RETRIEVAL_ENABLED", True)
    held: list[bool] = []

    class VectorRequested(Exception):
        pass

    async def check(db: AsyncSession, scope: object) -> bool:
        await db.begin()
        return True

    class Embedding:
        async def get(self) -> list[float]:
            held.append(session.in_transaction())
            raise VectorRequested

    monkeypatch.setattr(visual_discovery, "_has_visual_embeddings", check)
    async with AsyncSession(engine) as session:
        if is_owned:
            own_read_session(session)
        with pytest.raises(VectorRequested):
            await visual_discovery.visual_page_discovery(
                session, user_id="user", namespace="release", query="a chart", top_k=5,
                query_embedding=Embedding())  # type: ignore[arg-type]

    assert held == [not is_owned]


@pytest.mark.asyncio
@pytest.mark.parametrize("is_owned", [True, False])
async def test_only_an_owned_read_is_released_for_evidence_downloads(
    monkeypatch: pytest.MonkeyPatch, engine: AsyncEngine, is_owned: bool,
) -> None:
    held: list[bool] = []

    async def hydrate(*, db: AsyncSession, **kwargs: object) -> list[dict[str, Any]]:
        await db.begin()
        return []

    def compose(*args: object, **kwargs: object) -> list[dict[str, Any]]:
        held.append(session.in_transaction())
        return [{"type": "text", "text": "body"}]

    monkeypatch.setattr(result_assembly, "hydrate_connected_target_rows", hydrate)
    monkeypatch.setattr(result_assembly, "compose_evidence_parts", compose)
    async with AsyncSession(engine) as session:
        if is_owned:
            own_read_session(session)
        rows = await result_assembly.assemble_retrieval_results(
            db=session, rows=[{"document_id": "doc", "chunk_id": "c", "chunk_type": "text", "content": "body"}],
            exclude_document_ids=[], exclude_sections=[])

    assert held == [not is_owned]
    assert [row["chunk_id"] for row in rows] == ["c"]
