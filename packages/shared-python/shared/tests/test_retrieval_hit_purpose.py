"""Only explicit retrieval records hits, on a fresh run and on a cache hit.

Explicit and automatic retrieval make the day active; background makes neither.
"""

from __future__ import annotations

import os
from types import SimpleNamespace
from typing import Any

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("TMP_PATH", "/tmp/knowhere-kw04-unit")
os.environ.setdefault("S3_BUCKET_NAME", "test-uploads")
os.environ.setdefault("S3_ACCESS_KEY_ID", "test")
os.environ.setdefault("S3_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("S3_TEMP_PATH", "/tmp")

import pytest

from shared.core.config import settings
from shared.services.retrieval.execution import plan
from shared.services.retrieval.execution.query_request import RetrievalQuery
from shared.services.retrieval.execution.revision_pins import RetrievalRevisionPins
from shared.services.retrieval.execution.route_types import RetrievalRouteOutcome

HIT: dict[str, Any] = {"source": {"document_id": "doc", "chunk_id": "chunk"}}


def recordScheduledHits(monkeypatch: pytest.MonkeyPatch) -> list[list[dict[str, Any]]]:
    scheduled: list[list[dict[str, Any]]] = []

    def schedule(*, user_id: str, namespace: str, results: list[dict[str, Any]]) -> None:
        scheduled.append(results)

    monkeypatch.setattr(plan, "schedule_retrieval_hit_stats_update", schedule)

    async def project(response: dict[str, Any], *, include_page_asset_urls: bool) -> dict[str, Any]:
        assert include_page_asset_urls
        return response

    monkeypatch.setattr(plan, "project_public_retrieval_response", project)
    return scheduled


def recordScheduledActiveDays(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    scheduled: list[tuple[str, str]] = []

    def schedule(*, user_id: str, namespace: str) -> None:
        scheduled.append((user_id, namespace))

    monkeypatch.setattr(plan, "schedule_active_day_update", schedule)
    return scheduled


def buildRequest(purpose: str) -> RetrievalQuery:
    return RetrievalQuery.from_parameters(
        db=SimpleNamespace(in_transaction=lambda: True),
        user_id="user",
        namespace="ns",
        query="query",
        top_k=1,
        exclude_document_ids=[],
        exclude_sections=[],
        use_agentic=False,
        purpose=purpose,
    )


def stubRetrieval(monkeypatch: pytest.MonkeyPatch, *, cached: dict[str, Any] | None) -> None:
    async def epoch(request: RetrievalQuery) -> int:
        return 1

    async def pins(*arguments: object, **keywords: object) -> RetrievalRevisionPins:
        return RetrievalRevisionPins({"doc": "rev"})

    async def readCache(**arguments: object) -> tuple[int | None, dict[str, Any] | None]:
        return (3, cached) if cached is not None else (None, None)

    async def route(context: object) -> RetrievalRouteOutcome:
        return RetrievalRouteOutcome(
            response={"router_used": "classic_topk", "results": [HIT]},
            hit_stats_results=[HIT],
            completion_count=1,
        )

    monkeypatch.setattr(settings, "KNOWHERE_LEXICAL_BACKEND", "postgresql")
    monkeypatch.setattr(plan.RetrievalExecutionPlan, "_capture_postgresql_epoch", staticmethod(epoch))
    monkeypatch.setattr(plan, "capture_revision_pins", pins)
    monkeypatch.setattr(plan, "get_cached_retrieval_query_result", readCache)
    monkeypatch.setattr(plan, "run_retrieval_route", route)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("purpose", "isRecorded"), [("explicit", True), ("automatic", False), ("background", False)]
)
async def test_fresh_retrieval_records_hits_only_when_explicit(
    monkeypatch: pytest.MonkeyPatch, purpose: str, isRecorded: bool
) -> None:
    scheduled = recordScheduledHits(monkeypatch)
    recordScheduledActiveDays(monkeypatch)
    stubRetrieval(monkeypatch, cached=None)

    response = await plan.RetrievalExecutionPlan(buildRequest(purpose)).execute()

    assert response["results"] == [HIT]
    assert scheduled == ([[HIT]] if isRecorded else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("cached", [None, {"router_used": "classic_topk", "results": [HIT]}])
@pytest.mark.parametrize(
    ("purpose", "isActive"), [("explicit", True), ("automatic", True), ("background", False)]
)
async def test_retrieval_makes_the_day_active_unless_background(
    monkeypatch: pytest.MonkeyPatch,
    purpose: str,
    isActive: bool,
    cached: dict[str, Any] | None,
) -> None:
    recordScheduledHits(monkeypatch)
    activeDays = recordScheduledActiveDays(monkeypatch)
    stubRetrieval(monkeypatch, cached=cached)

    await plan.RetrievalExecutionPlan(buildRequest(purpose)).execute()

    assert activeDays == ([("user", "ns")] if isActive else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("isRecorded", [True, False])
async def test_cache_hit_records_hits_only_when_asked(
    monkeypatch: pytest.MonkeyPatch, isRecorded: bool
) -> None:
    scheduled = recordScheduledHits(monkeypatch)

    async def cached(**arguments: object) -> tuple[int, dict[str, Any]]:
        return 3, {"results": [HIT]}

    monkeypatch.setattr(plan, "get_cached_retrieval_query_result", cached)

    version, response = await plan._read_cached_response(
        user_id="user",
        namespace="ns",
        query="query",
        top_k=1,
        exclude_document_ids=[],
        exclude_sections=[],
        cache_extra={},
        records_hits=isRecorded,
    )

    assert version == 3
    assert response == {"results": [HIT]}
    assert scheduled == ([[HIT]] if isRecorded else [])


@pytest.mark.asyncio
async def test_cached_pages_support_both_link_modes_without_changing_the_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shared.services.storage.result_storage import JobResultStorage

    reference = {"page_num": 4, "artifact_ref": "page_citation_assets/4.png"}
    hit = {
        "chunk_type": "page", "document_id": "doc", "page_nums": [4], "job_id": "job",
        "chunk_metadata": {"page_assets": [reference]},
    }
    cache_keys: list[dict[str, Any]] = []

    async def cached(**arguments: Any) -> tuple[int, dict[str, Any]]:
        cache_keys.append(arguments)
        return 3, {"results": [hit]}

    stubRetrieval(monkeypatch, cached=None)
    monkeypatch.setattr(plan, "get_cached_retrieval_query_result", cached)
    monkeypatch.setattr(JobResultStorage, "generate_artifact_url", lambda *a, **kw: "https://test.invalid/4")
    recordScheduledActiveDays(monkeypatch)

    async def search(**options: bool) -> dict[str, Any]:
        return await plan.run_retrieval_query(
            db=SimpleNamespace(in_transaction=lambda: True), user_id="user", namespace="ns",
            query="query", top_k=1, exclude_document_ids=[], exclude_sections=[],
            use_agentic=False, purpose="automatic", include_images=False, **options,
        )

    unsigned = await search(include_page_asset_urls=False)
    signed = await search()
    assert len(cache_keys) == 2 and cache_keys[0] == cache_keys[1]
    assert unsigned["results"][0]["metadata"]["page_assets"] == [reference]
    assert "asset_url" not in unsigned["results"][0]
    assert signed["results"][0]["metadata"]["page_assets"][0]["asset_url"] == "https://test.invalid/4"
    assert "asset_url" not in reference


def test_purpose_defaults_to_explicit_and_stays_out_of_the_cache_key() -> None:
    def build(**keywords: Any) -> RetrievalQuery:
        return RetrievalQuery.from_parameters(
            db=SimpleNamespace(),
            user_id="user",
            namespace="ns",
            query="query",
            top_k=1,
            exclude_document_ids=[],
            exclude_sections=[],
            **keywords,
        )

    assert build().records_hits
    assert not build(purpose="automatic").records_hits
    assert not build(purpose="background").records_hits
    assert build().records_activity and build(purpose="automatic").records_activity
    assert not build(purpose="background").records_activity
    assert build().build_cache_extra() == build(purpose="automatic").build_cache_extra()
    assert build().build_cache_extra() == build(purpose="background").build_cache_extra()


def test_include_images_defaults_on_reaches_the_route_and_splits_the_cache_key() -> None:
    def build(**keywords: Any) -> RetrievalQuery:
        return RetrievalQuery.from_parameters(
            db=SimpleNamespace(),
            user_id="user",
            namespace="ns",
            query="query",
            top_k=1,
            exclude_document_ids=[],
            exclude_sections=[],
            **keywords,
        )

    assert build().include_images
    assert build().build_route_context().include_images
    assert not build(include_images=False).build_route_context().include_images
    assert build().build_cache_extra() != build(include_images=False).build_cache_extra()
