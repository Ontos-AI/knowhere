import asyncio
from collections.abc import AsyncGenerator, Callable, Coroutine, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from types import SimpleNamespace
from typing import Any, Literal, cast
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from httpx import AsyncClient
from loguru import logger
from pytest import MonkeyPatch
from sqlalchemy.ext.asyncio import AsyncSession

from tests.support.contract_database import ContractDatabase

from shared.services.ai.retrieval_ledger import (
    cleanup_retrieval_ledger,
    init_retrieval_ledger,
)
from shared.services.retrieval.agent_explore.evidence_pool import Candidate
from shared.services.retrieval.execution import routes as retrieval_routes
from shared.services.retrieval.execution.reference_resolver import (
    ResolvedWorkflowReferences,
)
from shared.services.retrieval.execution.route_types import RetrievalRouteContext

LLMFnInput = str | Sequence[dict[str, Any]]
LLMFn = Callable[[LLMFnInput], Coroutine[Any, Any, str]]


async def _seed_retrieval_document(
    *,
    user_id: str,
    namespace: str,
    source_file_name: str,
    section_path: str,
    content: str,
    chunk_id: str | None = None,
    chunk_type: str = "text",
    file_path: str | None = None,
    chunk_metadata: dict[str, Any] | None = None,
) -> dict[str, str]:
    document_id = f"doc_{uuid4().hex[:12]}"
    job_id = f"job_{uuid4().hex[:12]}"
    job_result_id = str(uuid4())
    section_id = f"sec_{uuid4().hex[:12]}"
    resolved_chunk_id = chunk_id or f"chunk_{uuid4().hex[:12]}"

    await ContractDatabase.insert_job(
        job_id=job_id,
        user_id=user_id,
        status="done",
        source_type="file",
        job_metadata={
            "document_id": document_id,
            "namespace": namespace,
            "source_type": "file",
        },
    )
    await ContractDatabase.insert_document(
        document_id=document_id,
        user_id=user_id,
        namespace=namespace,
        source_file_name=source_file_name,
    )
    await ContractDatabase.insert_job_result(
        job_result_id=job_result_id,
        job_id=job_id,
        document_id=document_id,
        delivery_mode="inline",
    )
    await ContractDatabase.execute(
        """
        UPDATE documents
        SET current_job_result_id = :job_result_id
        WHERE document_id = :document_id
        """,
        {
            "job_result_id": job_result_id,
            "document_id": document_id,
        },
    )
    await ContractDatabase.insert_document_section(
        section_id=section_id,
        user_id=user_id,
        namespace=namespace,
        document_id=document_id,
        job_result_id=job_result_id,
        section_path=section_path,
        section_title=section_path.split("/")[-1],
    )
    await ContractDatabase.insert_document_chunk(
        chunk_id=resolved_chunk_id,
        user_id=user_id,
        namespace=namespace,
        document_id=document_id,
        job_result_id=job_result_id,
        section_id=section_id,
        chunk_type=chunk_type,
        content=content,
        section_path=section_path,
        file_path=file_path,
        chunk_metadata=chunk_metadata,
    )

    return {
        "document_id": document_id,
        "job_id": job_id,
        "job_result_id": job_result_id,
        "section_id": section_id,
        "chunk_id": resolved_chunk_id,
        "section_path": section_path,
    }


async def _seed_retrieval_chunk_for_existing_document(
    *,
    user_id: str,
    namespace: str,
    document: dict[str, str],
    section_path: str,
    content: str,
    chunk_id: str,
) -> dict[str, str]:
    section_id = f"sec_{uuid4().hex[:12]}"

    await ContractDatabase.insert_document_section(
        section_id=section_id,
        user_id=user_id,
        namespace=namespace,
        document_id=document["document_id"],
        job_result_id=document["job_result_id"],
        section_path=section_path,
        section_title=section_path.split("/")[-1],
    )
    await ContractDatabase.insert_document_chunk(
        chunk_id=chunk_id,
        user_id=user_id,
        namespace=namespace,
        document_id=document["document_id"],
        job_result_id=document["job_result_id"],
        section_id=section_id,
        chunk_type="text",
        content=content,
        section_path=section_path,
    )

    return {
        "document_id": document["document_id"],
        "job_id": document["job_id"],
        "job_result_id": document["job_result_id"],
        "section_id": section_id,
        "chunk_id": chunk_id,
        "section_path": section_path,
    }


def _result_source(result: dict[str, object]) -> dict[str, object]:
    return cast(dict[str, object], result["source"])


async def test_should_return_seeded_retrieval_results_for_the_authenticated_user(
    developer_api_client_factory: Callable[
        [], AbstractAsyncContextManager[AsyncClient]
    ],
) -> None:
    async with developer_api_client_factory() as api_client:
        seeded_document = await _seed_retrieval_document(
            user_id="local-dev-user",
            namespace="contract-retrieval",
            source_file_name="contract-retrieval.pdf",
            section_path="contract/intro",
            content="alpha contract retrieval content",
        )

        response = await api_client.post(
            "/api/v1/retrieval/query",
            json={
                "namespace": "contract-retrieval",
                "query": "alpha",
                "top_k": 10,
            },
        )

    assert response.status_code == 200

    response_json = cast(dict[str, object], response.json())
    results = cast(list[dict[str, object]], response_json["results"])

    assert response_json["namespace"] == "contract-retrieval"
    assert response_json["query"] == "alpha"
    assert response_json["router_used"] == "small_corpus_all"
    assert len(results) == 1
    assert results[0]["chunk_type"] == "text"
    assert results[0]["content"] == "alpha contract retrieval content"
    assert results[0]["score"] == 1.0
    assert results[0]["source"] == {
        "document_id": seeded_document["document_id"],
        "job_result_id": seeded_document["job_result_id"],
        "source_file_name": "contract-retrieval.pdf",
        "section_path": "contract/intro",
    }


async def test_should_default_the_namespace_to_default_when_it_is_omitted(
    developer_api_client_factory: Callable[
        [], AbstractAsyncContextManager[AsyncClient]
    ],
) -> None:
    async with developer_api_client_factory() as api_client:
        seeded_document = await _seed_retrieval_document(
            user_id="local-dev-user",
            namespace="default",
            source_file_name="default-retrieval.pdf",
            section_path="default/overview",
            content="default namespace retrieval text",
        )

        response = await api_client.post(
            "/api/v1/retrieval/query",
            json={
                "query": "default namespace",
                "top_k": 10,
            },
        )

    assert response.status_code == 200

    response_json = cast(dict[str, object], response.json())
    results = cast(list[dict[str, object]], response_json["results"])

    assert response_json["namespace"] == "default"
    assert len(results) == 1
    assert _result_source(results[0])["document_id"] == seeded_document["document_id"]


async def test_should_return_empty_results_for_an_empty_query(
    developer_api_client_factory: Callable[
        [], AbstractAsyncContextManager[AsyncClient]
    ],
) -> None:
    async with developer_api_client_factory() as api_client:
        response = await api_client.post(
            "/api/v1/retrieval/query",
            json={"namespace": "default", "query": "   "},
        )

    assert response.status_code == 200
    response_json = response.json()
    assert response_json["namespace"] == "default"
    assert response_json["query"] == ""
    assert response_json["router_used"] == "empty_query_filtered"
    assert response_json["evidence_text"] == ""
    assert response_json["answer_text"] == ""
    assert response_json["results"] == []
    assert response_json["referenced_chunks"] == []


async def test_retrieval_should_use_classic_topk_when_agentic_is_false(
    developer_api_client_factory: Callable[
        [], AbstractAsyncContextManager[AsyncClient]
    ],
) -> None:
    from tests.contract.test_retrieval_classic_map_unit_contract import (
        _publish_document,
    )

    async with developer_api_client_factory() as api_client:
        await _publish_document(
            namespace="contract-agentic-only",
            source_file_name="a.pdf",
            chunks=[
                {
                    "chunk_id": "classic-a",
                    "type": "text",
                    "content": "same ranking marker a",
                    "path": "a.pdf/Root/agentic/a",
                    "order": 1,
                    "metadata": {},
                }
            ],
        )
        await _publish_document(
            namespace="contract-agentic-only",
            source_file_name="b.pdf",
            chunks=[
                {
                    "chunk_id": "classic-b",
                    "type": "text",
                    "content": "same ranking marker b",
                    "path": "b.pdf/Root/agentic/b",
                    "order": 1,
                    "metadata": {},
                }
            ],
        )
        response = await api_client.post(
            "/api/v1/retrieval/query",
            json={
                "namespace": "contract-agentic-only",
                "query": "same ranking marker",
                "top_k": 1,
                "use_agentic": False,
            },
        )

    assert response.status_code == 200

    response_json = cast(dict[str, object], response.json())
    assert response_json["router_used"] == "classic_topk"


async def test_should_exclude_matching_document_ids_from_the_response(
    developer_api_client_factory: Callable[
        [], AbstractAsyncContextManager[AsyncClient]
    ],
) -> None:
    async with developer_api_client_factory() as api_client:
        included_document = await _seed_retrieval_document(
            user_id="local-dev-user",
            namespace="contract-retrieval",
            source_file_name="included.pdf",
            section_path="contract/included",
            content="retrieval included content",
        )
        excluded_document = await _seed_retrieval_document(
            user_id="local-dev-user",
            namespace="contract-retrieval",
            source_file_name="excluded.pdf",
            section_path="contract/excluded",
            content="retrieval excluded content",
        )

        response = await api_client.post(
            "/api/v1/retrieval/query",
            json={
                "namespace": "contract-retrieval",
                "query": "retrieval",
                "exclude_document_ids": [excluded_document["document_id"]],
            },
        )

    assert response.status_code == 200

    response_json = cast(dict[str, object], response.json())
    results = cast(list[dict[str, object]], response_json["results"])

    assert len(results) == 1
    assert _result_source(results[0])["document_id"] == included_document["document_id"]


async def test_should_exclude_matching_sections_from_the_response(
    developer_api_client_factory: Callable[
        [], AbstractAsyncContextManager[AsyncClient]
    ],
) -> None:
    async with developer_api_client_factory() as api_client:
        included_document = await _seed_retrieval_document(
            user_id="local-dev-user",
            namespace="contract-retrieval",
            source_file_name="included-section.pdf",
            section_path="contract/keep",
            content="section keep content",
        )
        excluded_document = await _seed_retrieval_document(
            user_id="local-dev-user",
            namespace="contract-retrieval",
            source_file_name="excluded-section.pdf",
            section_path="contract/exclude",
            content="section exclude content",
        )

        response = await api_client.post(
            "/api/v1/retrieval/query",
            json={
                "namespace": "contract-retrieval",
                "query": "section",
                "exclude_sections": [
                    {
                        "document_id": excluded_document["document_id"],
                        "section_path": excluded_document["section_path"],
                    }
                ],
            },
        )

    assert response.status_code == 200

    response_json = cast(dict[str, object], response.json())
    results = cast(list[dict[str, object]], response_json["results"])

    assert len(results) == 1
    assert _result_source(results[0])["document_id"] == included_document["document_id"]
    assert _result_source(results[0])["section_path"] == included_document["section_path"]



def _episode_keeping_refs(
    *,
    documents: list[dict[str, str]],
    notes: str = "",
) -> Any:
    from shared.services.retrieval.agent_explore.types import AgentStep, EpisodeResult

    pool: list[Candidate] = []
    for index, doc in enumerate(documents, start=1):
        chunk_id = doc.get("chunk_id") or ""
        pool.append(
            Candidate(
                handle=f"R1.{index}",
                kind="read",
                document_id=doc["document_id"],
                source_file_name="",
                section_path=doc.get("section_path"),
                chunk_ids=(chunk_id,) if chunk_id else (),
            )
        )
    return EpisodeResult(
        pool=pool,
        steps=[
            AgentStep(
                step_index=1,
                tool_name="finish",
                tool_args={"notes": notes},
                observation_text=notes or "done",
                error=None,
                elapsed_ms=1,
                round_index=1,
            )
        ],
        stop_reason="finished",
        tokens_used=1,
        model_name="test",
    )


class _FakeHarness:
    def __init__(self, episode: Any) -> None:
        self._episode = episode

    async def run_episode(self, **_kwargs: Any) -> Any:
        return self._episode


def _patch_harness(monkeypatch: MonkeyPatch, episode: Any) -> None:
    monkeypatch.setattr(
        "shared.services.retrieval.agent_explore.harness.resolve_harness",
        lambda **_kwargs: _FakeHarness(episode),
    )


@pytest.mark.parametrize(
    ("status", "provider_message", "expected_reason"),
    [
        ("error", "You're out of usage. Switch to Auto.", "usage_limit"),
        ("error", "Unknown upstream error.", "provider_error"),
        ("cancelled", "", "cancelled"),
    ],
)
async def test_cursor_run_failure_is_reported_without_caching_empty_results(
    developer_api_client_factory: Callable[
        [], AbstractAsyncContextManager[AsyncClient]
    ],
    monkeypatch: MonkeyPatch,
    status: Literal["error", "cancelled"],
    provider_message: str,
    expected_reason: str,
) -> None:
    import cursor_sdk
    from shared.services.retrieval.cache_service import (
        get_retrieval_namespace_cache_version,
        set_cached_retrieval_query_result,
    )

    namespace = "contract-cursor-failure"
    dummy_key = "crsr_test_secret"
    run = SimpleNamespace(
        request_id="req_cursor_test",
        wait=AsyncMock(
            side_effect=[
                cursor_sdk.RunResult(
                    id="run-cursor-test",
                    agent_id="agent-cursor-test",
                    status=status,
                    error_code="upstream_error" if status == "error" else None,
                    error_message=f"{provider_message} {dummy_key}",
                ),
                cursor_sdk.RunResult(
                    id="run-cursor-healthy", agent_id="agent-cursor-test", status="finished"
                ),
            ]
        ),
    )
    agent = MagicMock()
    agent.__aenter__.return_value.send = AsyncMock(return_value=run)
    bridge = MagicMock()
    bridge.__aenter__.return_value.agents.create = AsyncMock(return_value=agent)
    errors: list[tuple[dict[str, Any], str]] = []

    monkeypatch.setenv("AGENT_EXPLORE_HARNESS", "cursor_sdk")
    monkeypatch.setenv("CURSOR_API_KEY", dummy_key)
    async with developer_api_client_factory() as api_client:
        monkeypatch.setattr(
            cursor_sdk.AsyncClient, "launch_bridge", AsyncMock(return_value=bridge)
        )
        for filename in ("target.pdf", "filler.pdf"):
            await _seed_retrieval_document(
                user_id="local-dev-user",
                namespace=namespace,
                source_file_name=filename,
                section_path="Findings",
                content=f"searchable text for {filename}",
            )
        payload = {
            "namespace": namespace,
            "query": "Find the evidence",
            "top_k": 1,
            "use_agentic": True,
            "agent_explore_model": "composer-2.5",
        }
        if expected_reason == "usage_limit":
            # A cached response from an earlier release can hide a fresh run.
            cache_version = await get_retrieval_namespace_cache_version(
                user_id="local-dev-user", namespace=namespace
            )
            await set_cached_retrieval_query_result(
                user_id="local-dev-user",
                namespace=namespace,
                version=cache_version,
                query="Find the evidence",
                top_k=1,
                exclude_document_ids=[],
                exclude_sections=[],
                use_agentic=True,
                agent_explore_model="composer-2.5",
                harness="cursor_sdk",
                response={
                    "namespace": namespace,
                    "query": "Find the evidence",
                    "router_used": "agent_explore",
                    "stop_reason": "finished",
                    "results": [],
                },
            )
        sink = logger.add(
            lambda message: errors.append((message.record["extra"], str(message))),
            level="ERROR",
        )
        try:
            response = await api_client.post("/api/v2/retrieval/query", json=payload)
        finally:
            logger.remove(sink)

        assert response.status_code == 503
        error = response.json()["error"]
        assert error["code"] == "UNAVAILABLE"
        assert error["details"] == {"service": "cursor", "reason": expected_reason}
        assert ("usage limit" in error["message"]) == (expected_reason == "usage_limit")
        assert dummy_key not in response.text
        assert "run-cursor-test" not in response.text
        assert "req_cursor_test" not in response.text
        matching_logs = [
            (entry, formatted)
            for entry, formatted in errors
            if entry.get("request_id") == error["request_id"]
            and entry.get("event") == "exception.system"
        ]
        assert len(matching_logs) == 1
        entry, formatted = matching_logs[0]
        assert entry["cursor_model"] == "composer-2.5"
        assert entry["cursor_status"] == status
        assert entry["cursor_run_id"] == "run-cursor-test"
        assert entry["cursor_request_id"] == "req_cursor_test"
        assert entry.get("cursor_error_code") == (
            "upstream_error" if status == "error" else None
        )
        assert dummy_key not in repr(entry)
        assert dummy_key not in formatted

        healthy = await api_client.post("/api/v2/retrieval/query", json=payload)
        assert healthy.status_code == 200
        assert healthy.json()["stop_reason"] == "finished"
        assert healthy.json()["results"] == []
        assert run.wait.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("changed_revision", [False, True])
async def test_selected_table_rows_reach_the_api_only_with_their_source_revision(
    developer_api_client_factory: Callable[[], AbstractAsyncContextManager[AsyncClient]],
    monkeypatch: MonkeyPatch,
    changed_revision: bool,
) -> None:
    from bs4 import BeautifulSoup
    from shared.services.retrieval.agent_explore.evidence_pool import EvidencePool
    from shared.services.retrieval.agent_explore.types import EpisodeResult
    from shared.services.retrieval.agent_tools import ToolResult
    from shared.services.retrieval.hydration.table_grid import grid_to_html

    namespace = "contract-selected-table"
    rows = [["Alpha", "cold"], ["Beta", "dry"], ["Gamma", "dark"]]
    headers = ["Product", "Requirement"]
    async with developer_api_client_factory() as api_client:
        target = await _seed_retrieval_document(
            user_id="local-dev-user", namespace=namespace, source_file_name="products.csv",
            section_path="Products", chunk_type="table",
            content=grid_to_html([headers, *rows, ["Other", "unrelated"]]),
        )
        await _seed_retrieval_document(
            user_id="local-dev-user", namespace=namespace, source_file_name="filler.txt",
            section_path="Notes", content="irrelevant",
        )
        pool = EvidencePool()
        pool.begin_round()
        pool.issue("corpus.query_table", ToolResult(
            text="three products",
            source_revision="old" if changed_revision else target["job_result_id"],
            payload={
                "document_id": target["document_id"], "chunk_id": target["chunk_id"],
                "source_file_name": "products.csv", "section_path": "Products",
                "rows": rows, "table_html": grid_to_html([headers, *rows]),
            },
        ))
        pool.begin_round()
        assert pool.apply_pick(["T1"]).added == ["T1"]
        _patch_harness(monkeypatch, EpisodeResult(pool=pool.entries))
        response = await api_client.post(
            "/api/v2/retrieval/query",
            json={"namespace": namespace, "query": "Requirements of Alpha, Beta and Gamma",
                  "top_k": 1, "use_agentic": True},
        )
    assert response.status_code == 200
    result = response.json()
    if changed_revision:
        assert result["stop_reason"] == "incomplete"
        assert result["failure_reason"]
        assert result["evidence"] == result["results"] == result["referenced_chunks"] == []
        return
    assert result["stop_reason"] == "finished"
    (ref,) = result["referenced_chunks"]
    assert "unrelated" not in result["results"][0]["content"]
    for key in ("document_id", "chunk_id", "job_result_id"):
        assert ref[key] == target[key]
    text = "".join(part["text"] for part in result["evidence"] if part["type"] == "text")
    table = BeautifulSoup(text, "html.parser")
    assert [[cell.get_text(strip=True) for cell in row.find_all(["td", "th"])]
            for row in table.find_all("tr")] == [headers, *rows]


@pytest.mark.asyncio
async def test_agent_explore_retrieval_should_return_seeded_chunk_via_fake_episode(
    developer_api_client_factory: Callable[
        [], AbstractAsyncContextManager[AsyncClient]
    ],
    monkeypatch: MonkeyPatch,
) -> None:
    async with developer_api_client_factory() as api_client:
        target = await _seed_retrieval_document(
            user_id="local-dev-user",
            namespace="contract-explore-seed",
            source_file_name="target.pdf",
            section_path="Findings",
            content="explore seeded EBITDA marker content",
        )
        await _seed_retrieval_document(
            user_id="local-dev-user",
            namespace="contract-explore-seed",
            source_file_name="filler.pdf",
            section_path="filler/section",
            content="unrelated filler content",
        )
        _patch_harness(
            monkeypatch,
            _episode_keeping_refs(
                documents=[target],
                notes="explore seeded EBITDA marker content",
            ),
        )

        response = await api_client.post(
            "/api/v1/retrieval/query",
            json={
                "namespace": "contract-explore-seed",
                "query": "EBITDA marker",
                "top_k": 1,
                "use_agentic": True,
            },
        )

    assert response.status_code == 200
    response_json = cast(dict[str, object], response.json())
    referenced_chunks = cast(list[dict[str, object]], response_json["referenced_chunks"])
    results = cast(list[dict[str, object]], response_json["results"])

    assert response_json["router_used"] == "agent_explore"
    assert response_json["stop_reason"] == "finished"
    decision_trace = cast(list[dict[str, object]], response_json["decision_trace"])
    assert decision_trace
    assert decision_trace[-1]["phase"] == "finish"
    assert any(
        ref.get("chunk_id") == target["chunk_id"]
        and ref.get("document_id") == target["document_id"]
        and ref.get("job_result_id") == target["job_result_id"]
        for ref in referenced_chunks
    )
    assert results[0]["content"] == "explore seeded EBITDA marker content"
    assert results[0]["source"] == {
        "document_id": target["document_id"],
        "job_result_id": target["job_result_id"],
        "source_file_name": "target.pdf",
        "section_path": target["section_path"],
    }


@pytest.mark.asyncio
async def test_agent_explore_should_not_hydrate_references_outside_request_scope(
    developer_api_client_factory: Callable[
        [], AbstractAsyncContextManager[AsyncClient]
    ],
    monkeypatch: MonkeyPatch,
) -> None:
    async with developer_api_client_factory() as api_client:
        await _seed_retrieval_document(
            user_id="local-dev-user",
            namespace="contract-explore-visible",
            source_file_name="visible.pdf",
            section_path="visible/section",
            content="visible scoped content",
        )
        await _seed_retrieval_document(
            user_id="local-dev-user",
            namespace="contract-explore-visible",
            source_file_name="visible-filler.pdf",
            section_path="visible/filler",
            content="visible scoped filler content",
        )
        foreign = await _seed_retrieval_document(
            user_id="local-dev-user",
            namespace="contract-explore-foreign",
            source_file_name="foreign.pdf",
            section_path="foreign/section",
            content="foreign scoped content should not leak",
        )
        _patch_harness(monkeypatch, _episode_keeping_refs(documents=[foreign]))

        response = await api_client.post(
            "/api/v1/retrieval/query",
            json={
                "namespace": "contract-explore-visible",
                "query": "visible",
                "top_k": 1,
                "use_agentic": True,
            },
        )

    assert response.status_code == 200
    response_json = cast(dict[str, object], response.json())
    assert response_json["router_used"] == "agent_explore"
    assert response_json["referenced_chunks"] == []
    assert response_json["results"] == []


@pytest.mark.asyncio
async def test_agent_explore_should_drop_references_with_mismatched_section_path(
    developer_api_client_factory: Callable[
        [], AbstractAsyncContextManager[AsyncClient]
    ],
    monkeypatch: MonkeyPatch,
) -> None:
    async with developer_api_client_factory() as api_client:
        visible = await _seed_retrieval_document(
            user_id="local-dev-user",
            namespace="contract-explore-section-mismatch",
            source_file_name="visible.pdf",
            section_path="visible/section",
            content="visible scoped content",
        )
        await _seed_retrieval_document(
            user_id="local-dev-user",
            namespace="contract-explore-section-mismatch",
            source_file_name="filler.pdf",
            section_path="filler/section",
            content="filler content",
        )
        mismatched = {
            "document_id": visible["document_id"],
            "section_path": "wrong/section/path",
        }
        _patch_harness(monkeypatch, _episode_keeping_refs(documents=[mismatched]))

        response = await api_client.post(
            "/api/v1/retrieval/query",
            json={
                "namespace": "contract-explore-section-mismatch",
                "query": "visible",
                "top_k": 1,
                "use_agentic": True,
            },
        )

    assert response.status_code == 200
    response_json = cast(dict[str, object], response.json())
    assert response_json["router_used"] == "agent_explore"
    assert response_json["referenced_chunks"] == []
    assert response_json["results"] == []


@pytest.mark.asyncio
async def test_agent_explore_should_fail_when_final_hydration_db_fails(
    developer_api_client_factory: Callable[
        [], AbstractAsyncContextManager[AsyncClient]
    ],
    monkeypatch: MonkeyPatch,
) -> None:
    async def fail_final_hydration(**_kwargs: object) -> object:
        raise RuntimeError("forced final hydration database failure")

    async with developer_api_client_factory() as api_client:
        visible = await _seed_retrieval_document(
            user_id="local-dev-user",
            namespace="contract-explore-hydration-failure",
            source_file_name="visible.pdf",
            section_path="visible/section",
            content="visible scoped content",
        )
        await _seed_retrieval_document(
            user_id="local-dev-user",
            namespace="contract-explore-hydration-failure",
            source_file_name="filler.pdf",
            section_path="filler/section",
            content="filler content",
        )
        from shared.services.retrieval.execution import routes as retrieval_routes

        _patch_harness(monkeypatch, _episode_keeping_refs(documents=[visible]))
        monkeypatch.setattr(
            retrieval_routes,
            "resolve_workflow_references",
            fail_final_hydration,
        )

        with pytest.raises(
            RuntimeError,
            match="forced final hydration database failure",
        ):
            await api_client.post(
                "/api/v1/retrieval/query",
                json={
                    "namespace": "contract-explore-hydration-failure",
                    "query": "visible",
                    "top_k": 1,
                    "use_agentic": True,
                },
            )


@pytest.mark.asyncio
async def test_agent_explore_should_preserve_same_chunk_id_across_documents(
    developer_api_client_factory: Callable[
        [], AbstractAsyncContextManager[AsyncClient]
    ],
    monkeypatch: MonkeyPatch,
) -> None:
    shared_chunk_id = f"chunk_{uuid4().hex[:12]}"

    async with developer_api_client_factory() as api_client:
        first = await _seed_retrieval_document(
            user_id="local-dev-user",
            namespace="contract-explore-shared-chunk",
            source_file_name="first.pdf",
            section_path="shared/first",
            content="first shared reference content",
            chunk_id=shared_chunk_id,
        )
        second_doc = await _seed_retrieval_document(
            user_id="local-dev-user",
            namespace="contract-explore-shared-chunk",
            source_file_name="second.pdf",
            section_path="shared/second-host",
            content="host content for second document",
        )
        second = await _seed_retrieval_chunk_for_existing_document(
            user_id="local-dev-user",
            namespace="contract-explore-shared-chunk",
            document=second_doc,
            section_path="shared/second",
            content="second shared reference content",
            chunk_id=shared_chunk_id,
        )

        _patch_harness(
            monkeypatch,
            _episode_keeping_refs(documents=[first, second]),
        )

        response = await api_client.post(
            "/api/v1/retrieval/query",
            json={
                "namespace": "contract-explore-shared-chunk",
                "query": "shared reference",
                "top_k": 1,
                "use_agentic": True,
            },
        )

    assert response.status_code == 200
    response_json = cast(dict[str, object], response.json())
    referenced_chunks = cast(list[dict[str, object]], response_json["referenced_chunks"])
    results = cast(list[dict[str, object]], response_json["results"])

    assert response_json["router_used"] == "agent_explore"
    assert len(referenced_chunks) == 2
    assert {ref["document_id"] for ref in referenced_chunks} == {
        first["document_id"],
        second["document_id"],
    }
    assert {ref["chunk_id"] for ref in referenced_chunks} == {shared_chunk_id}
    assert len(results) == 2


@pytest.mark.asyncio
async def test_agent_explore_should_release_route_session_before_final_hydration(
    monkeypatch: MonkeyPatch,
) -> None:
    from shared.services.retrieval.agent_explore.types import AgentStep, EpisodeResult

    events: list[str] = []
    route_db = _RecordingRouteSession(events)
    final_db = AsyncSession()

    @asynccontextmanager
    async def fake_open_fresh_database_context() -> AsyncGenerator[AsyncSession, None]:
        events.append("final_db_open")
        try:
            yield cast(AsyncSession, final_db)
        finally:
            events.append("final_db_close")

    class FakeHarness:
        async def run_episode(self, **kwargs: object) -> EpisodeResult:
            assert kwargs["db_factory"] is retrieval_routes.open_agent_explore_database_context
            events.append("episode")
            assert events[:2] == ["route_rollback", "episode"]
            # Model an episode exceeding a simulated idle-in-transaction
            # timeout without making the contract suite wait 60 seconds.
            simulated_idle_timeout_seconds = 0.001
            await asyncio.sleep(simulated_idle_timeout_seconds + 0.01)
            return EpisodeResult(
                pool=[
                    Candidate(
                        handle="R1.1",
                        kind="read",
                        document_id="doc_contract",
                        source_file_name="contract.pdf",
                        section_path="contract/section",
                        chunk_ids=("chunk_contract",),
                    )
                ],
                steps=[
                    AgentStep(
                        step_index=0,
                        tool_name="finish",
                        tool_args={},
                        observation_text="done",
                        error=None,
                        elapsed_ms=1,
                        round_index=1,
                    )
                ],
            )

    async def fake_resolve_workflow_references(
        *,
        db: AsyncSession,
        **_kwargs: object,
    ) -> ResolvedWorkflowReferences:
        assert db is final_db
        assert _kwargs["user_id"] == "contract-user"
        assert _kwargs["namespace"] == "contract-namespace"
        assert _kwargs["revision_pins"] is None
        events.append("resolve_references")
        row = {
            "document_id": "doc_contract",
            "chunk_id": "chunk_contract",
            "source_file_name": "contract.pdf",
            "section_path": "contract/section",
            "chunk_type": "text",
            "content": "contract content",
        }
        return ResolvedWorkflowReferences(refs=[row], rows=[row])

    async def fake_assemble_retrieval_results(
        *,
        db: AsyncSession,
        rows: list[dict[str, Any]],
        **_kwargs: object,
    ) -> list[dict[str, Any]]:
        assert db is final_db
        assert _kwargs["exclude_document_ids"] == []
        assert _kwargs["exclude_sections"] == []
        assert _kwargs["allowed_chunk_types"] is None
        assert _kwargs["revision_pins"] is None
        events.append("assemble_results")
        return [
            {
                **row,
                "sort_order": 0,
                "composed": [{"type": "text", "text": row["content"]}],
            }
            for row in rows
        ]

    class FakeTraceRecorder:
        def __init__(self, db: AsyncSession, **_kwargs: object) -> None:
            assert db is final_db
            events.append("trace_init")

        async def create_run(self) -> None:
            events.append("trace_create")

        def record_decision_trace_step(self, _step: object) -> None:
            events.append("trace_step")

        async def complete(self, *_args: object, **_kwargs: object) -> None:
            events.append("trace_complete")

    monkeypatch.setattr(retrieval_routes, "open_fresh_database_context", fake_open_fresh_database_context)
    monkeypatch.setattr(
        "shared.services.retrieval.agent_explore.harness.resolve_harness",
        lambda **_kwargs: FakeHarness(),
    )
    monkeypatch.setattr(retrieval_routes, "resolve_workflow_references", fake_resolve_workflow_references)
    monkeypatch.setattr(retrieval_routes, "assemble_retrieval_results", fake_assemble_retrieval_results)
    monkeypatch.setattr("shared.services.retrieval.trace.TraceRecorder", FakeTraceRecorder)

    init_retrieval_ledger()
    try:
        outcome = await retrieval_routes._run_agent_explore_route(
            RetrievalRouteContext(
                db=cast(AsyncSession, route_db),
                user_id="contract-user",
                namespace="contract-namespace",
                query="session lifetime",
                top_k=1,
                exclude_document_ids=[],
                exclude_sections=[],
                allowed_chunk_types=None,
                chunk_types=None,
                signal_paths=None,
                filter_mode="delete",
                rerank=False,
                threshold=0.0,
                internal_recall_k=None,
                effective_recall_k=3,
                use_agentic=True,
            )
        )
    finally:
        cleanup_retrieval_ledger()

    assert events == [
        "route_rollback",
        "episode",
        "final_db_open",
        "resolve_references",
        "assemble_results",
        "trace_init",
        "trace_create",
        "trace_step",
        "trace_complete",
        "final_db_close",
    ]
    assert outcome.response["router_used"] == "agent_explore"


class _RecordingRouteSession:
    def __init__(self, events: list[str]) -> None:
        self._events = events

    async def rollback(self) -> None:
        self._events.append("route_rollback")
