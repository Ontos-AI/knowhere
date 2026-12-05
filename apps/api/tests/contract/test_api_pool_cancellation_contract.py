"""Owned PostgreSQL checks for how the API pool treats cancelled database work.

A v2 retrieval request is cancelled when its client disconnects. The
cancellation can reach SQLAlchemy while it is already closing a connection,
and whatever that request left on the connection reaches the pool's reset.
"""

from __future__ import annotations

import asyncio
from importlib import import_module
from types import ModuleType
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.util import greenlet_spawn

from shared.testing.contract_runtime import (
    PostgreSQLProcess,
    clear_application_modules,
    configure_contract_environment,
    get_contract_database_url,
)

CANCELLATION_REPEATS: int = 20


def loadApiDatabase(
    monkeypatch: pytest.MonkeyPatch, postgresql_proc: PostgreSQLProcess
) -> ModuleType:
    configure_contract_environment(monkeypatch, postgresql_proc)
    # Production runs the queue pool; the contract default of NullPool has no slots to leak.
    monkeypatch.setenv("DB_USE_NULL_POOL", "false")
    url: URL = make_url(get_contract_database_url()).set(database="postgres")
    monkeypatch.setenv("DATABASE_URL", url.render_as_string(hide_password=False))
    clear_application_modules()
    return import_module("shared.core.database")


@pytest.mark.asyncio
async def test_repeated_cancellation_returns_the_connection(
    monkeypatch: pytest.MonkeyPatch,
    postgresql_proc: PostgreSQLProcess,
) -> None:
    database: ModuleType = loadApiDatabase(monkeypatch, postgresql_proc)
    pool: Any = database.engine.sync_engine.pool
    isQueryRunning: asyncio.Event = asyncio.Event()

    async def runSlowQuery() -> None:
        async with database.AsyncSessionFactory() as session:
            await session.scalar(text("SELECT 1"))
            isQueryRunning.set()
            await session.execute(text("SELECT pg_sleep(30)"))

    try:
        query: asyncio.Task[None] = asyncio.create_task(runSlowQuery())
        await asyncio.wait_for(isQueryRunning.wait(), timeout=10)
        await asyncio.sleep(0.2)
        # Nested task cancellation or an AnyIO cancel scope delivers the
        # cancellation again while SQLAlchemy closes the invalidated connection.
        for _ in range(CANCELLATION_REPEATS):
            if query.done():
                break
            query.cancel()
            await asyncio.sleep(0)
        await asyncio.wait_for(asyncio.gather(query, return_exceptions=True), timeout=10)

        assert query.cancelled()
        assert pool.checkedout() == 0
        async with database.AsyncSessionFactory() as session:
            assert await session.scalar(text("SELECT 1")) == 1
    finally:
        await database.dispose_all_engines()


@pytest.mark.asyncio
async def test_pool_reset_discards_stranded_writes(
    monkeypatch: pytest.MonkeyPatch,
    postgresql_proc: PostgreSQLProcess,
) -> None:
    database: ModuleType = loadApiDatabase(monkeypatch, postgresql_proc)
    pool: Any = database.engine.sync_engine.pool

    def strandWrite() -> None:
        # A connection released without its transaction being ended is reset by the pool.
        pooledConnection: Any = pool.connect()
        cursor: Any = pooledConnection.cursor()
        cursor.execute("INSERT INTO pool_reset_probe (value) VALUES (1)")
        cursor.close()
        pooledConnection.close()

    try:
        async with database.engine.begin() as connection:
            await connection.exec_driver_sql(
                "CREATE TABLE IF NOT EXISTS pool_reset_probe (value integer NOT NULL)"
            )
            await connection.exec_driver_sql("TRUNCATE pool_reset_probe")

        await greenlet_spawn(strandWrite)

        async with database.engine.connect() as connection:
            assert await connection.scalar(text("SELECT count(*) FROM pool_reset_probe")) == 0
    finally:
        async with database.engine.begin() as connection:
            await connection.exec_driver_sql("DROP TABLE IF EXISTS pool_reset_probe")
        await database.dispose_all_engines()
