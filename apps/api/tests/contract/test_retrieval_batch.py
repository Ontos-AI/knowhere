"""Automatic batch retrieval uses the same scoped result contract as v2 queries."""

from __future__ import annotations

import asyncio
import json
import threading
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import Engine, event, text
from starlette.types import Message, Scope

from shared.testing.contract_runtime import PostgreSQLProcess
from tests.contract.test_job_rate_limit_contract import _create_rate_limited_developer_api_client
from tests.contract.test_retrieval_classic_map_unit_contract import _USER_ID, _publish_document
from tests.support.retrieval_snapshot_support import contract_db_session

_ClientFactory = Callable[[], AbstractAsyncContextManager[AsyncClient]]
_BATCH = "/api/v2/retrieval/query-batch"
_SINGLE = "/api/v2/retrieval/query"


def _make_group(group_id: str, namespace: str, document_id: str) -> dict[str, object]:
    return {
        "group_id": group_id,
        "namespace": namespace,
        "include_document_ids": [document_id],
        "top_k": 1,
        "data_type": 1,
        "use_agentic": False,
        "include_images": False,
        "include_page_asset_urls": False,
        "purpose": "automatic",
    }


async def test_batch_matches_independent_queries_with_separate_document_scopes(
    developer_api_client_factory: _ClientFactory,
) -> None:
    async with developer_api_client_factory() as client:
        schema = await client.get("/api/openapi.json")
        assert schema.status_code == 200
        operation = schema.json()["paths"]["/v2/retrieval/query-batch"]["post"]
        assert "application/x-ndjson" in operation["responses"]["200"]["content"]
        groups: list[dict[str, object]] = []
        for name in ("first", "second"):
            published = await _publish_document(
                namespace="batch",
                source_file_name=f"{name}.pdf",
                chunks=[{
                    "chunk_id": name,
                    "type": "text",
                    "content": f"calibration {name}",
                    "path": f"{name}.pdf/Root/Part/body",
                    "order": 1,
                }],
            )
            groups.append(_make_group(name, "batch", published["document_id"]))
        groups.append(_make_group("wrong-namespace", "other", published["document_id"]))
        response = await client.post(_BATCH, json={"query": "calibration", "groups": groups})
        assert response.status_code == 200
        assert response.headers["content-type"] == "application/x-ndjson"
        lines = [json.loads(line) for line in response.iter_lines()]
        assert len(lines) == len(groups)
        for group in groups:
            group_id = group.pop("group_id")
            single = await client.post(_SINGLE, json={"query": "calibration", **group})
            assert single.status_code == 200
            expected = single.json()
            assert len(expected["results"]) == (0 if group_id == "wrong-namespace" else 1)
            assert {"group_id": group_id, "status": "ok", "result": expected} in lines


async def test_batch_consumes_the_single_query_rate_limit_for_each_group(
    monkeypatch: pytest.MonkeyPatch, postgresql_proc: PostgreSQLProcess,
) -> None:
    async with _create_rate_limited_developer_api_client(
        monkeypatch, postgresql_proc, default_system_rpm=2
    ) as client:
        groups = [_make_group(name, "batch", name) for name in ("one", "two")]
        response = await client.post(_BATCH, json={"query": "topic", "groups": groups})
        assert response.status_code == 200
        single = await client.post(_SINGLE, json={"query": "topic", "use_agentic": False})
        assert single.status_code == 429
        rejected = await client.post(_BATCH, json={"query": "topic", "groups": groups})
        assert rejected.status_code == 429
        assert rejected.headers["retry-after"]


async def test_guest_can_only_search_its_own_documents(
    developer_api_client_factory: _ClientFactory,
) -> None:
    async with developer_api_client_factory() as client:
        group = await _publish_visual_group("private")
        guest = await client.post("/api/v1/guest", json={
            "device_id": f"contract-guest-{uuid4().hex[:12]}",
            "client": "knowhere-hub", "platform": "macos", "app_version": "1.0.0",
        })
        assert guest.status_code == 200
        response = await client.post(
            _BATCH, json={"query": "revenue", "groups": [group]},
            headers={"Authorization": f"Bearer {guest.json()['api_key']}"},
        )
        assert response.status_code == 200
        line = response.json()
        assert line["status"] == "ok" and line["result"]["results"] == []


async def test_batch_rejects_ambiguous_scopes_and_overrides_before_streaming(
    developer_api_client_factory: _ClientFactory,
) -> None:
    group = _make_group("only", "batch", "document")
    invalid = [
        [], [group, group], [{**group, "group_id": str(i)} for i in range(14)],
        *[[{**group, **override}] for override in (
            {"include_document_ids": []}, {"include_document_ids": [" "]},
            {"group_id": ""}, {"namespace": " "}, {"top_k": 0}, {"top_k": 13},
            {"use_agentic": True}, {"use_agentic": 0}, {"data_type": True},
            {"include_images": True}, {"purpose": "explicit"},
            {"include_page_asset_urls": True}, {"data_type": 2}, {"query": "other"},
            {"llm_config": {"api_key": "private-marker"}}, {"user_id": "other"},
        )],
    ]
    async with developer_api_client_factory() as client:
        for groups in invalid:
            response = await client.post(_BATCH, json={"query": "topic", "groups": groups})
            assert response.status_code == 400
            assert response.json()["error"]["code"] == "INVALID_ARGUMENT"
            assert "private-marker" not in response.text
        client.headers.pop("Authorization")
        response = await client.post(_BATCH, json={"query": "topic", "groups": [group]})
        assert response.status_code == 401


async def _publish_visual_group(name: str) -> dict[str, object]:
    from shared.models.database.document import DocumentPageEmbedding
    from shared.services.ai.embedding.multimodal_client import DEFAULT_EMBEDDING_DIM

    published = await _publish_document(
        namespace=name, source_file_name="report.pdf",
        chunks=[
            {
                "chunk_id": f"{name}-page-{page}",
                "type": "page",
                "content": f"Revenue for quarter {page}",
                "path": f"report.pdf/Root/Quarter {page}/body",
                "order": page,
                "metadata": {"page_nums": [page]},
            }
            for page in (1, 2)
        ],
    )
    async with contract_db_session() as database:
        database.add(DocumentPageEmbedding(
            user_id=_USER_ID, namespace=name, document_id=published["document_id"],
            job_result_id=published["job_result_id"], chunk_id=f"{name}-page-1",
            page_num=1, embedding=[0.1] * DEFAULT_EMBEDDING_DIM,
        ))
        await database.commit()
    return _make_group(name, name, published["document_id"])


@pytest.mark.parametrize("provider_error", [None, RuntimeError, asyncio.CancelledError])
async def test_only_visual_groups_share_one_provider_call_within_each_batch(
    developer_api_client_factory: _ClientFactory, monkeypatch: pytest.MonkeyPatch,
    provider_error: type[BaseException] | None,
) -> None:
    async with developer_api_client_factory() as client:
        from shared.core.config import settings
        from shared.services.ai.embedding.multimodal_client import DEFAULT_EMBEDDING_DIM
        from shared.services.ai.retrieval_ledger import record_retrieval_call
        from shared.services.retrieval.search import visual_discovery

        queries: list[str] = []

        def embed(query: str, *, usage_task: str) -> list[float]:
            queries.append(query)
            if provider_error is not None:
                raise provider_error("private provider failure")
            record_retrieval_call({"total_tokens": 5}, task=usage_task, model="test-model")
            return [0.1] * DEFAULT_EMBEDDING_DIM

        monkeypatch.setattr(settings, "VISUAL_RETRIEVAL_ENABLED", True)
        monkeypatch.setattr(visual_discovery, "embed_query", embed)
        groups = [await _publish_visual_group(name) for name in ("alpha", "beta")]
        groups.append(_make_group("empty", "alpha", "unrelated"))
        response = await client.post(_BATCH, json={"query": "revenue", "groups": groups})
        assert response.status_code == 200
        assert "private provider failure" not in response.text
        lines = {entry["group_id"]: entry for entry in map(json.loads, response.iter_lines())}
        assert lines["empty"]["result"]["results"] == []
        for name in ("alpha", "beta"):
            if provider_error is not None:
                assert lines[name] == {"group_id": name, "status": "error", "retryable": False}
            else:
                assert lines[name]["result"]["results"][0]["chunk_id"] == f"{name}-page-1"
        assert queries == ["revenue"]
        if provider_error is None:
            async with contract_db_session() as database:
                usage = (await database.execute(text(
                    "SELECT r.result_count, r.token_count, s.token_count, s.action_type "
                    "FROM retrieval_runs r JOIN retrieval_steps s ON s.run_id = r.run_id "
                    "WHERE r.user_id = :owner AND r.query = 'revenue' AND r.completed_at IS NOT NULL"
                ), {"owner": _USER_ID})).all()
                assert usage == [(1, 5, 5, "retrieval.query_embed")]
        await client.post(_BATCH, json={"query": "revenue", "groups": [groups[2]]})
        assert queries == ["revenue"]
        await client.post(_BATCH, json={"query": "quarter", "groups": groups})
        assert queries == ["revenue", "quarter"]


@pytest.mark.parametrize("block_send", [False, True])
async def test_stream_delivers_completed_group_and_stops_when_the_client_leaves(
    developer_api_client_factory: _ClientFactory, monkeypatch: pytest.MonkeyPatch,
    block_send: bool,
) -> None:
    async with developer_api_client_factory() as client:
        from main import app
        from shared.core.config import settings
        from shared.services.retrieval.search import visual_discovery

        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()

        def block_provider(query: str, *, usage_task: str) -> list[float]:
            loop.call_soon_threadsafe(started.set)
            release.wait(timeout=30)
            return [0.1] * 3072

        monkeypatch.setattr(settings, "VISUAL_RETRIEVAL_ENABLED", True)
        monkeypatch.setattr(visual_discovery, "embed_query", block_provider)
        groups = [await _publish_visual_group("slow"), _make_group("ready", "other", "empty")]
        scope: Scope = {
            "type": "http", "method": "POST", "path": _BATCH,
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "scheme": "http", "query_string": b"",
            "headers": [
                (b"content-type", b"application/json"),
                (b"authorization", client.headers["authorization"].encode()),
            ],
        }
        messages: asyncio.Queue[Message] = asyncio.Queue()
        messages.put_nowait({
            "type": "http.request", "more_body": False,
            "body": json.dumps({"query": "revenue", "groups": groups}).encode(),
        })
        bodies: asyncio.Queue[bytes] = asyncio.Queue()

        async def send(message: Message) -> None:
            if message.get("body"):
                bodies.put_nowait(message["body"])
                if block_send:
                    await asyncio.Event().wait()

        request = asyncio.create_task(app(scope, messages.get, send))
        try:
            async with asyncio.timeout(15):
                await started.wait()
                first = json.loads(await bodies.get())
                assert first["group_id"] == "ready" and first["status"] == "ok"
                messages.put_nowait({"type": "http.disconnect"})
                await asyncio.wait_for(asyncio.shield(request), timeout=3)
                assert bodies.empty()
        finally:
            release.set()
            if not request.done():
                request.cancel()
            await asyncio.gather(request, return_exceptions=True)


async def test_expired_group_is_terminal_and_does_not_disclose_internal_errors(
    developer_api_client_factory: _ClientFactory, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with developer_api_client_factory() as client:
        from shared.core.constants.api import APIConstants

        monkeypatch.setattr(APIConstants, "AI_QUERY_TIMEOUT", 0)
        response = await client.post(
            _BATCH, json={"query": "topic", "groups": [_make_group("one", "batch", "one")]},
        )
        assert response.status_code == 200
        assert response.json() == {"group_id": "one", "status": "timeout", "retryable": False}


async def test_native_batch_reads_registry_once_and_records_every_namespace(
    developer_api_client_factory: _ClientFactory, monkeypatch: pytest.MonkeyPatch,
) -> None:
    statements: list[str] = []

    def record_statement(connection: object, cursor: object, statement: str, *args: object) -> None:
        statements.append(statement)

    async with developer_api_client_factory() as client:
        from shared.core.config import settings
        from shared.services.retrieval.stats.recorder import drain_retrieval_hit_stats_updates

        monkeypatch.setattr(settings, "KNOWHERE_LEXICAL_BACKEND", "opensearch")
        monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_URL", "http://localhost:9200")
        groups = [_make_group(str(i), f"corpus-{i}", f"doc-{i}") for i in range(13)]
        async with contract_db_session() as database:
            await database.execute(text(
                "INSERT INTO lexical_backend_control (id, backend, mode, epoch) "
                "VALUES (1, 'opensearch', 'serving', 1) "
                "ON CONFLICT (id) DO UPDATE SET backend='opensearch', mode='serving'"
            ))
            await database.commit()
        event.listen(Engine, "before_cursor_execute", record_statement)
        try:
            response = await client.post(_BATCH, json={"query": "sample", "groups": groups})
            await drain_retrieval_hit_stats_updates()
        finally:
            event.remove(Engine, "before_cursor_execute", record_statement)
        assert response.status_code == 200
        entries = [json.loads(line) for line in response.iter_lines()]
        assert len(entries) == 13 and all(entry["status"] == "ok" for entry in entries)
        async with contract_db_session() as database:
            active = await database.scalars(text(
                "SELECT namespace FROM retrieval_active_days WHERE user_id = :owner"
            ), {"owner": _USER_ID})
            assert set(active) == {group["namespace"] for group in groups}
            runs = (await database.execute(text(
                "SELECT namespace, result_count, result_provenance, completed_at FROM retrieval_runs "
                "WHERE user_id = :owner AND query = 'sample'"
            ), {"owner": _USER_ID})).all()
            assert len(runs) == 13 and {run.namespace for run in runs} == {group["namespace"] for group in groups}
            assert all(run.result_count == 0 and run.completed_at is not None for run in runs)
            assert all(run.result_provenance["router"] == "classic_topk" for run in runs)
        assert sum("FROM lexical_backend_control" in call for call in statements) == 1
        assert sum("INSERT INTO retrieval_active_days" in call for call in statements) == 1
        assert sum("INSERT INTO retrieval_runs" in call for call in statements) == 13
        assert not any("UPDATE retrieval_runs" in call for call in statements)

        # A later batch must observe a changed registry. One invalid binding does
        # not prevent the remaining group from searching its own namespace.
        from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
        from shared.services.retrieval.lexical.scope import LexicalScope

        async with contract_db_session() as database:
            scope = LexicalScope(ownerId=_USER_ID, namespace="corpus-0")
            database.add(LexicalNamespaceIndex(
                id=scope.fingerprint, ownerId=scope.ownerId, namespace=scope.namespace,
                corpusKind="private", indexName="wrong-index",
            ))
            await database.commit()
        pair = {"query": "sample", "groups": groups[:2]}
        changed = await client.post(_BATCH, json=pair)
        assert {line["group_id"]: line["status"] for line in map(json.loads, changed.iter_lines())} == {
            "0": "error", "1": "ok",
        }
        async with contract_db_session() as database:
            await database.execute(text(
                "UPDATE lexical_backend_control SET mode='switching' WHERE id=1"
            ))
            await database.commit()
        gated = await client.post(_BATCH, json=pair)
        assert {line["group_id"]: line["status"] for line in map(json.loads, gated.iter_lines())} == {
            "0": "error", "1": "error",
        }
