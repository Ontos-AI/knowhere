"""One search records all its hits in two ordered statements."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Any
from uuid import uuid4

import pytest
from httpx import AsyncClient
from loguru import logger
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

from shared.services.retrieval.stats.service import record_retrieval_hits
from tests.contract.test_retrieval_classic_map_unit_contract import _USER_ID, _publish_document
from tests.support.retrieval_snapshot_support import contract_db_session

_APIClientFactory = Callable[[], AbstractAsyncContextManager[AsyncClient]]


async def _publish(namespace: str, name: str) -> str:
    published = await _publish_document(
        namespace=namespace,
        source_file_name=f"{name}.pdf",
        chunks=[
            {
                "chunk_id": f"{namespace}-{name}-{index}",
                "type": "text",
                "content": content,
                "path": f"{name}.pdf/Root/Part {index}/body",
                "order": index,
            }
            for index, content in enumerate(
                ("quasar calibration", "astronomy reference", "arithmetic tutorial")
            )
        ],
    )
    return published["document_id"]


async def _load_hits(
    db: AsyncSession, namespace: str
) -> dict[tuple[str, str, str | None], int]:
    rows = await db.execute(
        text(
            "SELECT hit_kind, document_id, chunk_id, hit_count FROM retrieval_hit_stats "
            "WHERE namespace = :namespace"
        ),
        {"namespace": namespace},
    )
    return {(kind, document, chunk): count for kind, document, chunk, count in rows.all()}


async def test_hits_are_recorded_once_per_key_in_two_statements(
    developer_api_client_factory: _APIClientFactory,
) -> None:
    namespace = f"hits-{uuid4().hex[:8]}"
    async with developer_api_client_factory():
        first, second = await _publish(namespace, "first"), await _publish(namespace, "second")
        results: list[dict[str, Any]] = [
            {"document_id": second, "chunk_id": "b"},
            {"document_id": first, "chunk_id": "b"},
            {"document_id": first, "chunk_id": "a"},
            {"document_id": first, "chunk_id": "a"},
            {"document_id": second, "chunk_id": None},
            {"document_id": None, "chunk_id": "without-document"},
        ]
        expected_keys = {
            ("document", first, None),
            ("document", second, None),
            ("chunk", first, "a"),
            ("chunk", first, "b"),
            ("chunk", second, "b"),
        }
        async with contract_db_session() as db:
            statements: list[str] = []
            connection = await db.connection()

            def collect(_connection: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
                statements.append(statement)

            event.listen(connection.sync_connection, "before_cursor_execute", collect)
            await record_retrieval_hits(db, user_id=_USER_ID, namespace=namespace, results=results)
            event.remove(connection.sync_connection, "before_cursor_execute", collect)
            assert len(statements) == 2
            assert await _load_hits(db, namespace) == dict.fromkeys(expected_keys, 1)

            await record_retrieval_hits(db, user_id=_USER_ID, namespace=namespace, results=results)
            assert await _load_hits(db, namespace) == dict.fromkeys(expected_keys, 1)

            await db.execute(
                text(
                    "UPDATE retrieval_hit_stats SET last_hit_at = last_hit_at - interval '1 day' "
                    "WHERE namespace = :namespace"
                ),
                {"namespace": namespace},
            )
            await record_retrieval_hits(db, user_id=_USER_ID, namespace=namespace, results=results)
            assert await _load_hits(db, namespace) == dict.fromkeys(expected_keys, 2)

            await record_retrieval_hits(
                db, user_id=_USER_ID, namespace=namespace, results=[{"chunk_id": "orphan"}]
            )
            assert len(await _load_hits(db, namespace)) == len(expected_keys)


@pytest.mark.parametrize("hit_kind", ["document", "chunk"])
async def test_hits_lock_rows_in_key_order_whatever_the_ranking(
    developer_api_client_factory: _APIClientFactory, hit_kind: str
) -> None:
    """A writer waiting for the lowest key holds no later key, so no cycle can form."""
    namespace = f"hit-order-{uuid4().hex[:8]}"
    async with developer_api_client_factory():
        if hit_kind == "document":
            documents = [await _publish(namespace, "one"), await _publish(namespace, "two")]
            results = [{"document_id": document} for document in documents]
        else:
            document = await _publish(namespace, "one")
            results = [{"document_id": document, "chunk_id": chunk} for chunk in ("a", "b")]
        key = "chunk_id" if hit_kind == "chunk" else "document_id"
        async with contract_db_session() as db:
            await record_retrieval_hits(db, user_id=_USER_ID, namespace=namespace, results=results)
            await db.commit()

        lock_row = text(
            f"SELECT {key} FROM retrieval_hit_stats WHERE namespace = :namespace "
            f"AND hit_kind = :hit_kind AND {key} = :key FOR UPDATE NOWAIT"
        )
        scope = {"namespace": namespace, "hit_kind": hit_kind}
        highest_first = sorted(results, key=lambda row: row[key], reverse=True)
        highest, lowest = (row[key] for row in highest_first)
        async with contract_db_session() as holder, contract_db_session() as writer:
            await holder.execute(lock_row, {**scope, "key": lowest})
            writer_id = (await writer.execute(text("SELECT pg_backend_pid()"))).scalar_one()
            writing = asyncio.create_task(
                record_retrieval_hits(
                    writer, user_id=_USER_ID, namespace=namespace, results=highest_first
                )
            )
            try:
                async with contract_db_session() as observer, asyncio.timeout(10):
                    while not (
                        await observer.execute(
                            text("SELECT cardinality(pg_blocking_pids(:writer_id)) > 0"),
                            {"writer_id": writer_id},
                        )
                    ).scalar_one():
                        assert not writing.done()
                        await asyncio.sleep(0.02)
                    await observer.execute(lock_row, {**scope, "key": highest})
            finally:
                await holder.rollback()
                await asyncio.wait_for(writing, timeout=10)
                await writer.rollback()


async def test_a_search_logs_one_completion_line(
    developer_api_client_factory: _APIClientFactory,
) -> None:
    namespace = f"search-log-{uuid4().hex[:8]}"
    async with developer_api_client_factory() as client:
        await _publish(namespace, "logged")
        records: list[Any] = []
        sink = logger.add(lambda message: records.append(message.record), level="INFO")
        try:
            response = await client.post(
                "/api/v2/retrieval/query",
                json={
                    "namespace": namespace,
                    "query": "quasar calibration",
                    "top_k": 2,
                    "use_agentic": False,
                },
            )
        finally:
            logger.remove(sink)

    assert response.status_code == 200
    lines = [
        record
        for record in records
        if record["name"].startswith("shared.services.retrieval.execution")
        and record["level"].name == "INFO"
    ]
    assert len(lines) == 1
    extra = lines[0]["extra"]
    assert extra["event"] == "retrieval.query.complete"
    assert extra["route"] == "classic_topk"
    assert extra["namespace"] == namespace and extra["top_k"] == 2
    assert extra["result_count"] == len(response.json()["results"]) == 1
    assert extra["duration_ms"] >= 0
    assert "quasar" not in lines[0]["message"]
