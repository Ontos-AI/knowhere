"""Request timing at the API boundary, including unsuccessful requests."""

import asyncio
import time
from collections.abc import Iterator
from unittest.mock import AsyncMock, Mock

import pytest
from loguru import logger
from sqlalchemy.engine import make_url
from starlette.types import ASGIApp, Receive, Scope, Send

from shared.testing.contract_runtime import PostgreSQLProcess, get_contract_database_url


@pytest.fixture
def records() -> Iterator[list[dict]]:
    entries: list[dict] = []
    sink = logger.add(
        lambda message: entries.append(message.record["extra"]),
        filter=lambda record: record["message"].startswith("Retrieval timing"),
    )
    try:
        yield entries
    finally:
        logger.remove(sink)


async def request(app: ASGIApp, path: str = "/v2/retrieval/query") -> AsyncMock:
    from app.core.middleware.telemetry import ApiTelemetryMiddleware

    send = AsyncMock()
    middleware = ApiTelemetryMiddleware(app, metrics=Mock())
    scope: Scope = {"type": "http", "method": "POST", "path": path, "query_string": b"private"}
    await middleware(scope, AsyncMock(), send)
    return send


@pytest.mark.asyncio
async def test_completed_query_measures_blocking_and_preserves_response(records: list[dict]) -> None:
    async def respond(scope: Scope, receive: Receive, send: Send) -> None:
        from shared.services.retrieval.execution.response_projection import project_public_retrieval_response

        result = await project_public_retrieval_response({"query": "private", "results": []})
        assert result["query"] == "private" and result["results"] == []
        time.sleep(0.09)  # Block through one sampling deadline without yielding.
        await send({"type": "http.response.start", "status": 200})
        await send({"type": "http.response.body", "body": b"private"})

    send = await request(respond)
    send.assert_awaited_with({"type": "http.response.body", "body": b"private"})
    [entry] = records
    assert entry["status_code"] == 200
    assert entry["elapsed_ms"] >= 85
    assert 85 <= entry["response_start_ms"] <= entry["elapsed_ms"]
    assert entry["loop_lag_max_ms"] >= 30
    assert entry["stages"]["projection"]["count"] == 1
    assert "private" not in str(entry)


@pytest.mark.asyncio
async def test_cancelled_query_records_partial_work_and_propagates(
    records: list[dict], monkeypatch: pytest.MonkeyPatch
) -> None:
    from shared.services.retrieval.execution import response_projection

    monkeypatch.setattr(
        response_projection, "enrich_rows_with_retrieval_asset_url", AsyncMock(side_effect=asyncio.CancelledError)
    )

    async def cancel(scope: Scope, receive: Receive, send: Send) -> None:
        await response_projection.project_public_retrieval_response({"results": []})

    for path in ("/health", "/v1/retrieval/query"):
        with pytest.raises(asyncio.CancelledError):
            await request(cancel, path)
    [entry] = records
    assert entry["cancelled"] is True
    assert entry["status_code"] == 499
    assert entry["stages"]["projection"]["end_ms"] <= entry["elapsed_ms"]


@pytest.mark.asyncio
async def test_disconnect_and_overlapping_requests_have_independent_stages(records: list[dict]) -> None:
    from shared.services.retrieval.execution.response_projection import project_public_retrieval_response

    async def disconnect(scope: Scope, receive: Receive, send: Send) -> None:
        await asyncio.create_task(project_public_retrieval_response({"results": []}))
        await send({"type": "http.response.start", "status": 499})

    async def reject(scope: Scope, receive: Receive, send: Send) -> None:
        await asyncio.sleep(0)
        await send({"type": "http.response.start", "status": 403})

    await asyncio.gather(request(disconnect), request(reject))
    cancelled, rejected = sorted(records, key=lambda item: -item["status_code"])
    assert cancelled["event"] == "retrieval.query.timing" and cancelled["cancelled"]
    assert cancelled["stages"]["projection"]["count"] == 1
    assert not rejected["cancelled"] and rejected["stages"] == {}


@pytest.mark.asyncio
async def test_connection_creation_reuse_and_contention(
    monkeypatch: pytest.MonkeyPatch, records: list[dict], postgresql_proc: PostgreSQLProcess
) -> None:
    from sqlalchemy import text
    from shared.core import database as database_module

    url = make_url(get_contract_database_url(postgresql_proc)).set(database="postgres")
    monkeypatch.setattr(database_module.settings, "DATABASE_URL", url.render_as_string(hide_password=False))
    monkeypatch.setattr(database_module.settings, "DB_POOL_SIZE", 1)
    monkeypatch.setattr(database_module.settings, "DB_MAX_OVERFLOW", 0)
    monkeypatch.setattr(database_module, "is_async_database_pool_disabled", False)
    engine = database_module._createApiEngine(statementTimeoutMs=3000, commandTimeoutSeconds=3)

    async def query(scope: Scope, receive: Receive, send: Send) -> None:
        async with engine.connect() as connection:
            assert await connection.scalar(text("select 1")) == 1
        await send({"type": "http.response.start", "status": 200})

    try:
        await request(query)
        await request(query)
        async with engine.connect():
            waiting = asyncio.create_task(request(query))
            await asyncio.sleep(0.06)
            assert not waiting.done()
        await asyncio.wait_for(waiting, timeout=3)
        cold, warm, contended = records
        assert cold["connect_count"] == 1 and cold["connect_ms"] > 0
        assert cold["pool_wait_count"] == warm["pool_wait_count"] == 0
        assert warm["connect_count"] == contended["connect_count"] == 0
        assert warm["checkout_count"] == 1 and warm["sql_ms"] > 0
        assert warm["stages"]["outside_stages"]["sql_max_ms"] > 0
        assert contended["pool_wait_count"] == 1 and contended["pool_wait_ms"] >= 40
        async with engine.connect():
            cancelled = asyncio.create_task(request(query))
            await asyncio.sleep(0.03)
            cancelled.cancel()
            with pytest.raises(asyncio.CancelledError):
                await cancelled
        assert records[-1]["cancelled"] and records[-1]["pool_wait_count"] == 1
        assert records[-1]["checkout_count"] == records[-1]["connect_count"] == 0
        await request(query)
        assert records[-1]["pool_wait_count"] == 0
    finally:
        await engine.dispose()
