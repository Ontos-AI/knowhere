"""Verify namespace turnover using an explicitly isolated native test cluster."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import os
from threading import Event
import time
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import Session, sessionmaker

from shared.testing.contract_runtime import (
    PostgreSQLProcess,
    clear_application_modules,
    configure_contract_environment,
    get_contract_database_url,
    prepare_contract_storage,
)


def _fillReservations(engine: Engine, prefix: str, count: int) -> None:
    from shared.models.database.lexicalnamespace import LexicalNamespaceIndex

    with Session(engine) as database, database.begin():
        database.add_all(
            [
                LexicalNamespaceIndex(
                    id=f"{position:064x}",
                    ownerId="unresolved",
                    namespace=f"unresolved-{position}",
                    corpusKind="private",
                    indexName=f"{prefix}-unresolved-{position}",
                    state="uncertain",
                )
                for position in range(count)
            ]
        )


@pytest.fixture
def turnoverRuntime(
    monkeypatch: pytest.MonkeyPatch, postgresql_proc: PostgreSQLProcess
) -> Iterator[tuple[Engine, str, str]]:
    endpoint: str | None = os.environ.get("KNOWHERE_TEST_OPENSEARCH_URL")
    if not endpoint:
        pytest.skip("An isolated OpenSearch endpoint is required")
    prefix: str = f"knowhere-turnover-{uuid4().hex[:10]}"
    configure_contract_environment(monkeypatch, postgresql_proc)
    monkeypatch.setenv("KNOWHERE_LEXICAL_BACKEND", "opensearch")
    monkeypatch.setenv("KNOWHERE_OPENSEARCH_URL", endpoint)
    monkeypatch.setenv("KNOWHERE_OPENSEARCH_INDEX_PREFIX", prefix)
    clear_application_modules()
    asyncio.run(prepare_contract_storage())
    from shared.core.celery_app import celery_app
    from shared.services.retrieval.lexical.maintenance_signals import TURNOVER_TASK

    # Celery retains tasks across module reloads, including the previous test's settings.
    celery_app.tasks.pop(TURNOVER_TASK, None)
    engine: Engine = create_engine(
        make_url(get_contract_database_url()).set(drivername="postgresql+psycopg2")
    )
    try:
        yield engine, endpoint, prefix
    finally:
        engine.dispose()


def test_capacity_evicts_oldest_idle_index_and_reopens_its_data(
    turnoverRuntime: tuple[Engine, str, str],
) -> None:
    from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
    from shared.services.retrieval.lexical.coordination import LexicalCoordination
    from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
    from shared.services.retrieval.lexical.scope import LexicalScope
    from shared.services.retrieval.lexical.unit import LexicalUnit

    engine, endpoint, prefix = turnoverRuntime
    scopes: tuple[LexicalScope, ...] = tuple(
        LexicalScope(ownerId="turnover-contract", namespace=name)
        for name in ("old", "recent", "cold")
    )
    indexes: list[OpenSearchLexicalIndex] = [
        OpenSearchLexicalIndex(endpoint=endpoint, scope=scope, indexPrefix=prefix)
        for scope in scopes
    ]
    coordinator = LexicalCoordination(sessionmaker(engine, expire_on_commit=False))
    try:
        _fillReservations(engine, prefix, 398)
        firstUuid, _ = coordinator.ensureIndex(scope=scopes[0], native=indexes[0])
        indexes[0].writeBuild(
            buildId="published",
            units=(
                LexicalUnit(
                    documentId="document",
                    revisionId="revision",
                    unitId="unit",
                    sectionId="section",
                    contentTokens="test term",
                ),
            ),
        )
        coordinator.ensureIndex(scope=scopes[1], native=indexes[1])
        coordinator.ensureIndex(scope=scopes[2], native=indexes[2])
        with Session(engine) as database:
            assert (
                database.scalars(
                    select(LexicalNamespaceIndex.state).where(
                        LexicalNamespaceIndex.id == scopes[0].fingerprint
                    )
                ).one()
                == "closed"
            )
            assert (
                database.scalars(
                    select(func.count())
                    .select_from(LexicalNamespaceIndex)
                    .where(LexicalNamespaceIndex.state != "closed")
                ).one()
                == 400
            )
        assert (
            coordinator.ensureIndex(scope=scopes[0], native=indexes[0])[0] == firstUuid
        )
        assert indexes[0].search(
            buildIds=("published",), queryTokens=("term",), limit=1
        )
    finally:
        for index in indexes:
            httpx.delete(f"{endpoint}/{index.indexName}", timeout=5, trust_env=False)
            index.close()


def test_same_cold_index_waiters_share_one_eviction(
    turnoverRuntime: tuple[Engine, str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
    from shared.services.retrieval.lexical.coordination import LexicalCoordination
    from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
    from shared.services.retrieval.lexical.scope import LexicalScope

    engine, endpoint, prefix = turnoverRuntime
    scopes: tuple[LexicalScope, ...] = tuple(
        LexicalScope(ownerId="turnover-contract", namespace=name)
        for name in ("old", "recent", "cold")
    )
    indexes: list[OpenSearchLexicalIndex] = [
        OpenSearchLexicalIndex(endpoint=endpoint, scope=scope, indexPrefix=prefix)
        for scope in scopes
    ]
    coordinator = LexicalCoordination(sessionmaker(engine, expire_on_commit=False))
    firstClose: Event = Event()
    secondClose: Event = Event()
    release: Event = Event()
    secondObserved: Event = Event()
    setOpen = OpenSearchLexicalIndex.setIndexOpen
    getSnapshot = OpenSearchLexicalIndex.getLifecycleSnapshot

    def pauseClose(
        native: OpenSearchLexicalIndex,
        *,
        isOpen: bool,
        operationId: str,
        timeoutSeconds: float,
    ) -> None:
        if not isOpen and native.indexName == indexes[0].indexName:
            firstClose.set()
            assert release.wait(3)
        elif not isOpen:
            secondClose.set()
        setOpen(
            native,
            isOpen=isOpen,
            operationId=operationId,
            timeoutSeconds=timeoutSeconds,
        )

    def observe(
        native: OpenSearchLexicalIndex, *, isExact: bool, timeoutSeconds: float
    ):
        snapshot = getSnapshot(native, isExact=isExact, timeoutSeconds=timeoutSeconds)
        if (
            native.indexName == indexes[2].indexName
            and not isExact
            and firstClose.is_set()
        ):
            secondObserved.set()
        return snapshot

    try:
        _fillReservations(engine, prefix, 398)
        coordinator.ensureIndex(scope=scopes[0], native=indexes[0])
        coordinator.ensureIndex(scope=scopes[1], native=indexes[1])
        monkeypatch.setattr(OpenSearchLexicalIndex, "setIndexOpen", pauseClose)
        monkeypatch.setattr(OpenSearchLexicalIndex, "getLifecycleSnapshot", observe)
        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(
                coordinator.ensureIndex, scope=scopes[2], native=indexes[2]
            )
            try:
                assert firstClose.wait(2)
                second = executor.submit(
                    coordinator.ensureIndex, scope=scopes[2], native=indexes[2]
                )
                assert secondObserved.wait(2)
                secondClose.wait(0.5)
            finally:
                release.set()
            assert first.result(timeout=5) == second.result(timeout=5)
        with Session(engine) as database:
            assert (
                database.scalars(
                    select(LexicalNamespaceIndex.state).where(
                        LexicalNamespaceIndex.id == scopes[1].fingerprint
                    )
                ).one()
                == "open"
            )
    finally:
        for index in indexes:
            httpx.delete(f"{endpoint}/{index.indexName}", timeout=5, trust_env=False)
            index.close()


def test_lost_close_acknowledgment_is_settled_by_reading_native_state(
    turnoverRuntime: tuple[Engine, str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
    from shared.services.retrieval.lexical.coordination import LexicalCoordination
    from shared.services.retrieval.lexical.error import LexicalIndexError
    from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
    from shared.services.retrieval.lexical.scope import LexicalScope

    engine, endpoint, prefix = turnoverRuntime
    scope = LexicalScope(ownerId="turnover-contract", namespace="old")
    coldScope = LexicalScope(ownerId="turnover-contract", namespace="cold")
    index = OpenSearchLexicalIndex(endpoint=endpoint, scope=scope, indexPrefix=prefix)
    cold = OpenSearchLexicalIndex(
        endpoint=endpoint, scope=coldScope, indexPrefix=prefix
    )
    coordinator = LexicalCoordination(sessionmaker(engine, expire_on_commit=False))
    setOpen = OpenSearchLexicalIndex.setIndexOpen

    def loseResponse(
        native: OpenSearchLexicalIndex,
        *,
        isOpen: bool,
        operationId: str,
        timeoutSeconds: float,
    ) -> None:
        setOpen(
            native,
            isOpen=isOpen,
            operationId=operationId,
            timeoutSeconds=timeoutSeconds,
        )
        raise LexicalIndexError(
            "Injected lost lifecycle response", hasUnknownOutcome=True
        )

    try:
        _fillReservations(engine, prefix, 399)
        coordinator.ensureIndex(scope=scope, native=index)
        monkeypatch.setattr(OpenSearchLexicalIndex, "setIndexOpen", loseResponse)
        # The close took effect though its response was lost; the retry reads the
        # index first, records the close and releases the slot without resending.
        coordinator.ensureIndex(scope=coldScope, native=cold)
        assert index.getLifecycleSnapshot(isExact=True, timeoutSeconds=3).isClosed(
            index.indexName
        )
        with Session(engine) as database:
            row = database.get(LexicalNamespaceIndex, scope.fingerprint)
            assert row is not None and row.state == "closed" and row.operationId is None
            coldRow = database.get(LexicalNamespaceIndex, coldScope.fingerprint)
            assert coldRow is not None and coldRow.state == "open"
    finally:
        for target in (index, cold):
            httpx.delete(f"{endpoint}/{target.indexName}", timeout=5, trust_env=False)
            target.close()


def test_periodic_turnover_does_not_treat_native_use_as_a_close_fence(
    turnoverRuntime: tuple[Engine, str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shared.core.config import settings
    from shared.models.database.lexicallease import LexicalLease
    from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
    from shared.services.retrieval.lexical import turnover
    from shared.services.retrieval.lexical.coordination import LexicalCoordination
    from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
    from shared.services.retrieval.lexical.scope import LexicalScope

    engine, endpoint, prefix = turnoverRuntime
    scopes: tuple[LexicalScope, ...] = tuple(
        LexicalScope(ownerId="turnover-contract", namespace=name)
        for name in ("busy", "first", "second")
    )
    indexes: list[OpenSearchLexicalIndex] = [
        OpenSearchLexicalIndex(endpoint=endpoint, scope=scope, indexPrefix=prefix)
        for scope in scopes
    ]
    factory = sessionmaker(engine, expire_on_commit=False)
    coordinator = LexicalCoordination(factory)
    monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_IDLE_HIGH_WATERMARK", 3)
    monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_IDLE_LOW_WATERMARK", 1)
    try:
        for scope, index in zip(scopes, indexes, strict=True):
            coordinator.ensureIndex(scope=scope, native=index)
        with factory.begin() as database:
            database.add(
                LexicalLease(
                    namespaceIndexId=scopes[0].fingerprint,
                    kind="index_use",
                    ownerToken="old-owner",
                    backendEpoch=1,
                    expiresAt=coordinator.getDatabaseTime(database)
                    - timedelta(seconds=30),
                )
            )
        monkeypatch.setattr(turnover, "get_sync_session_factory", lambda: factory)
        task = turnover.turnOverLexicalIndexes
        assert task.run() == 2
        with Session(engine) as database:
            assert database.scalars(
                select(LexicalNamespaceIndex.namespace).where(
                    LexicalNamespaceIndex.state == "open"
                )
            ).all() == ["second"]
    finally:
        for index in indexes:
            httpx.delete(f"{endpoint}/{index.indexName}", timeout=5, trust_env=False)
            index.close()


def test_configured_open_index_limit_evicts_at_its_own_capacity(
    turnoverRuntime: tuple[Engine, str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shared.core.config import settings
    from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
    from shared.services.retrieval.lexical.coordination import LexicalCoordination
    from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
    from shared.services.retrieval.lexical.scope import LexicalScope

    engine, endpoint, prefix = turnoverRuntime
    scopes: tuple[LexicalScope, ...] = tuple(
        LexicalScope(ownerId="turnover-contract", namespace=name)
        for name in ("old", "recent", "cold")
    )
    indexes: list[OpenSearchLexicalIndex] = [
        OpenSearchLexicalIndex(endpoint=endpoint, scope=scope, indexPrefix=prefix)
        for scope in scopes
    ]
    coordinator = LexicalCoordination(sessionmaker(engine, expire_on_commit=False))
    monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_OPEN_INDEX_LIMIT", 2)
    try:
        for scope, index in zip(scopes, indexes, strict=True):
            coordinator.ensureIndex(scope=scope, native=index)
        with Session(engine) as database:
            states: dict[str, str] = dict(
                database.execute(
                    select(LexicalNamespaceIndex.namespace, LexicalNamespaceIndex.state)
                ).tuples().all()
            )
        assert states == {"old": "closed", "recent": "open", "cold": "open"}
    finally:
        for index in indexes:
            httpx.delete(f"{endpoint}/{index.indexName}", timeout=5, trust_env=False)
            index.close()


def test_unregistered_business_index_counts_at_capacity(
    turnoverRuntime: tuple[Engine, str, str],
) -> None:
    from shared.services.retrieval.lexical.coordination import LexicalCoordination
    from shared.services.retrieval.lexical.error import LexicalIndexError
    from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
    from shared.services.retrieval.lexical.scope import LexicalScope

    engine, endpoint, prefix = turnoverRuntime
    otherScope = LexicalScope(ownerId="turnover-contract", namespace="unregistered")
    scope = LexicalScope(ownerId="turnover-contract", namespace="waiting")
    native = OpenSearchLexicalIndex(endpoint=endpoint, scope=scope, indexPrefix=prefix)
    unregistered = native.forScope(otherScope)
    coordinator = LexicalCoordination(sessionmaker(engine, expire_on_commit=False))
    try:
        _fillReservations(engine, prefix, 399)
        unregistered.createIndex()
        started: float = time.monotonic()
        with pytest.raises(LexicalIndexError, match="admission timed out") as failure:
            coordinator.ensureIndex(scope=scope, native=native)
        assert failure.value.isRetryable
        assert time.monotonic() - started < 6
        inventory = native.getLifecycleSnapshot(isExact=False, timeoutSeconds=3)
        assert inventory.isReady(unregistered.indexName)
        assert inventory.getIndexUuid(native.indexName) is None
    finally:
        for index in (unregistered, native):
            httpx.delete(f"{endpoint}/{index.indexName}", timeout=5, trust_env=False)
            index.close()


def test_new_node_incarnation_reconciles_pending_close_before_serving(
    turnoverRuntime: tuple[Engine, str, str],
) -> None:
    from shared.models.database.lexicalcontrol import LexicalBackendControl
    from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
    from shared.services.retrieval.lexical.coordination import LexicalCoordination
    from shared.services.retrieval.lexical.error import LexicalIndexError
    from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
    from shared.services.retrieval.lexical.scope import LexicalScope

    engine, endpoint, prefix = turnoverRuntime
    first = LexicalScope(ownerId="turnover-contract", namespace="pending-close")
    second = LexicalScope(ownerId="turnover-contract", namespace="healthy")
    native = OpenSearchLexicalIndex(endpoint=endpoint, scope=first, indexPrefix=prefix)
    healthy = native.forScope(second)
    coordinator = LexicalCoordination(sessionmaker(engine, expire_on_commit=False))
    try:
        coordinator.ensureIndex(scope=first, native=native)
        identity, epoch = coordinator.ensureIndex(scope=second, native=healthy)
        with Session(engine) as database, database.begin():
            control = database.get(LexicalBackendControl, 1)
            row = database.get(LexicalNamespaceIndex, first.fingerprint)
            assert control is not None and row is not None
            control.nodeIncarnation = "previous-node-incarnation"
            row.state = "closing"
            row.operationId = str(uuid4())
        assert coordinator.ensureIndex(scope=second, native=healthy) == (
            identity,
            epoch,
        )
        with pytest.raises(LexicalIndexError, match="requires reconciliation"):
            coordinator.ensureIndex(scope=first, native=native)
        assert native.getLifecycleSnapshot(isExact=True, timeoutSeconds=3).isReady(
            native.indexName
        )
        # Resolution needs no operator: it closes the still-open index under a
        # fresh reservation, and later use reopens it through ordinary admission.
        assert coordinator.resolveUnsettled(scope=first, native=native) == "closed"
        assert native.getLifecycleSnapshot(isExact=True, timeoutSeconds=3).isClosed(
            native.indexName
        )
        assert coordinator.ensureIndex(scope=first, native=native)[0]
    finally:
        for index in (native, healthy):
            httpx.delete(f"{endpoint}/{index.indexName}", timeout=5, trust_env=False)
            index.close()


def test_full_capacity_uses_real_native_indexes(
    turnoverRuntime: tuple[Engine, str, str],
) -> None:
    if os.environ.get("KNOWHERE_TEST_OPENSEARCH_FULL_CAPACITY") != "1":
        pytest.skip(
            "Full capacity verification needs an explicitly enabled isolated node"
        )
    from shared.services.retrieval.lexical.coordination import LexicalCoordination
    from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
    from shared.services.retrieval.lexical.scope import LexicalScope

    engine, endpoint, prefix = turnoverRuntime
    scopes: list[LexicalScope] = [
        LexicalScope(ownerId="turnover-capacity", namespace=str(position))
        for position in range(401)
    ]
    native = OpenSearchLexicalIndex(
        endpoint=endpoint, scope=scopes[0], indexPrefix=prefix
    )
    coordinator = LexicalCoordination(sessionmaker(engine, expire_on_commit=False))
    names: list[str] = []
    identities: dict[int, str] = {}

    def admit(position: int) -> None:
        index: OpenSearchLexicalIndex = native.forScope(scopes[position])
        try:
            if position not in identities:
                names.append(index.indexName)
            identities[position] = coordinator.ensureIndex(
                scope=scopes[position], native=index
            )[0]
        finally:
            index.close()

    def verifyCounts(*, openCount: int, closedCount: int) -> None:
        inventory = native.getLifecycleSnapshot(isExact=False, timeoutSeconds=5)
        assert sum(inventory.isOpen(name) for name in names) == openCount
        assert sum(inventory.isClosed(name) for name in names) == closedCount
        print(
            f"verified native business indexes: open={openCount} closed={closedCount}",
            flush=True,
        )

    try:
        for position in range(360):
            admit(position)
        verifyCounts(openCount=360, closedCount=0)
        assert coordinator.trimIdle(native) == 40
        verifyCounts(openCount=320, closedCount=40)
        original: str = identities[0]
        for position in (*range(40), *range(360, 400)):
            admit(position)
        assert identities[0] == original
        verifyCounts(openCount=400, closedCount=0)
        admit(400)
        verifyCounts(openCount=400, closedCount=1)
        inventory = native.getLifecycleSnapshot(isExact=False, timeoutSeconds=5)
        assert inventory.isClosed(names[40])
    finally:
        with httpx.Client(base_url=endpoint, timeout=15, trust_env=False) as client:
            for offset in range(0, len(names), 20):
                response = client.delete("/" + ",".join(names[offset : offset + 20]))
                assert response.status_code in (200, 404)
        native.close()


def test_index_admission_wait_is_bounded_when_sql_gate_is_locked(
    turnoverRuntime: tuple[Engine, str, str],
) -> None:
    from shared.services.retrieval.lexical.coordination import LexicalCoordination
    from shared.services.retrieval.lexical.error import LexicalIndexError
    from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
    from shared.services.retrieval.lexical.scope import LexicalScope

    engine, endpoint, prefix = turnoverRuntime
    scope = LexicalScope(ownerId="turnover-contract", namespace="waiting")
    native = OpenSearchLexicalIndex(endpoint=endpoint, scope=scope, indexPrefix=prefix)
    coordinator = LexicalCoordination(sessionmaker(engine, expire_on_commit=False))
    try:
        with Session(engine) as database, database.begin():
            coordinator.lockControl(database)
        with ThreadPoolExecutor(max_workers=1) as executor:
            with Session(engine) as database, database.begin():
                coordinator.lockControl(database, isExclusive=True)
                waiter = executor.submit(
                    coordinator.ensureIndex, scope=scope, native=native
                )
                with pytest.raises(
                    LexicalIndexError, match="admission timed out"
                ) as failure:
                    waiter.result(timeout=6)
                assert failure.value.isRetryable
    finally:
        httpx.delete(f"{endpoint}/{native.indexName}", timeout=5, trust_env=False)
        native.close()


def test_concurrent_grep_admission_and_cold_reopen_preserve_both_identities(
    turnoverRuntime: tuple[Engine, str, str],
) -> None:
    from shared.models.database.greplease import GrepLease
    from shared.models.database.grepnamespace import GrepNamespaceIndex
    from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
    from shared.services.retrieval.lexical.recency import LexicalRecency
    from shared.services.retrieval.lexical.grepindex.lifecycle import GrepLifecycle
    from shared.services.retrieval.lexical.coordination import LexicalCoordination
    from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
    from shared.services.retrieval.lexical.scope import LexicalScope

    engine, endpoint, prefix = turnoverRuntime
    scope = LexicalScope(ownerId="pair-contract", namespace="first")
    native = OpenSearchLexicalIndex(endpoint=endpoint, scope=scope, indexPrefix=prefix)
    sessions = sessionmaker(engine, expire_on_commit=False)
    coordination = LexicalCoordination(sessions)
    lifecycle = GrepLifecycle(sessions)

    def acquirePair() -> tuple[str, str]:
        baseline, _ = coordination.ensureIndex(scope=scope, native=native)
        with lifecycle.acquire(scope=scope, native=native, kind="write") as lease:
            assert not lease.native.indexName.startswith(f"{prefix}-")
            with sessions.begin() as database:
                lifecycle.requireLease(database, lease)
            return baseline, lease.indexUuid

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            first = executor.submit(acquirePair)
            second = executor.submit(acquirePair)
            identities: tuple[str, str] = first.result(timeout=15)
            assert identities == second.result(timeout=15)
            assert identities[0] != identities[1]
        with sessions.begin() as database:
            assert database.scalar(select(func.count()).select_from(GrepLease)) == 0
            LexicalRecency.flushAccess(database)
            baselineUsed = database.scalars(select(LexicalNamespaceIndex.lastUsedAt)).one()
            grepUsed = database.scalars(select(GrepNamespaceIndex.lastUsedAt)).one()
        with lifecycle.acquire(scope=scope, native=native, kind="verify"):
            with sessions.begin() as database:
                assert database.scalar(select(GrepNamespaceIndex.lastUsedAt)) == grepUsed
                LexicalRecency.flushAccess(database)
                assert database.scalars(select(GrepNamespaceIndex.lastUsedAt)).one() > grepUsed
                assert database.scalar(select(LexicalNamespaceIndex.lastUsedAt)) == baselineUsed
        assert coordination.closeEmpty(scope=scope, native=native)
        inventory = native.getLifecycleSnapshot(isExact=False, timeoutSeconds=5)
        assert inventory.isClosed(native.indexName)
        assert inventory.isClosed(native.forGrep(scope).indexName)
        assert acquirePair() == identities
    finally:
        for target in (native.forGrep(scope), native):
            httpx.delete(f"{endpoint}/{target.indexName}", timeout=5, trust_env=False)
            target.close()


@pytest.mark.parametrize("resolveInBackground", [False, True])
def test_lost_bm25_create_response_recovers_the_original_index(
    turnoverRuntime: tuple[Engine, str, str], monkeypatch: pytest.MonkeyPatch, resolveInBackground: bool,
) -> None:
    from shared.services.retrieval.lexical.coordination import LexicalCoordination
    from shared.services.retrieval.lexical.error import LexicalIndexError
    from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
    from shared.services.retrieval.lexical.resolution import LexicalIndexResolution
    from shared.services.retrieval.lexical.scope import LexicalScope

    engine, endpoint, prefix = turnoverRuntime
    scope = LexicalScope(ownerId="turnover-contract", namespace="lost-create")
    native = OpenSearchLexicalIndex(endpoint=endpoint, scope=scope, indexPrefix=prefix)
    sessions = sessionmaker(engine, expire_on_commit=False)
    coordinator = LexicalCoordination(sessions)
    createIndex = OpenSearchLexicalIndex.createIndex

    def loseAcknowledgment(target: OpenSearchLexicalIndex, *, operationId: str, timeoutSeconds: float) -> None:
        createIndex(target, operationId=operationId, timeoutSeconds=timeoutSeconds)
        raise TimeoutError("Lost BM25 create response")

    try:
        with monkeypatch.context() as failure:
            failure.setattr(OpenSearchLexicalIndex, "createIndex", loseAcknowledgment)
            with pytest.raises(LexicalIndexError, match="reconciliation") as error:
                coordinator.ensureIndex(scope=scope, native=native)
            assert error.value.hasUnknownOutcome and error.value.isTimeout
        original: str = native.getIndexUuid()
        if resolveInBackground:
            assert LexicalIndexResolution(sessionFactory=sessions).resolveDue(time.monotonic() + 30) == 1
            assert native.getLifecycleSnapshot(isExact=True, timeoutSeconds=5).isClosed(native.indexName)
        assert coordinator.ensureIndex(scope=scope, native=native)[0] == original
        assert native.getIndexUuid() == original
    finally:
        httpx.delete(f"{endpoint}/{native.indexName}", timeout=5, trust_env=False)
        native.close()


@pytest.mark.parametrize("resolveInBackground", [False, True])
def test_late_bm25_create_binds_after_a_retry_observed_an_absent_index(
    turnoverRuntime: tuple[Engine, str, str], monkeypatch: pytest.MonkeyPatch, resolveInBackground: bool,
) -> None:
    from shared.services.retrieval.lexical.coordination import LexicalCoordination
    from shared.services.retrieval.lexical.error import LexicalIndexError
    from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
    from shared.services.retrieval.lexical.resolution import LexicalIndexResolution
    from shared.services.retrieval.lexical.scope import LexicalScope

    engine, endpoint, prefix = turnoverRuntime
    scope = LexicalScope(ownerId="turnover-contract", namespace="late-create")
    native = OpenSearchLexicalIndex(endpoint=endpoint, scope=scope, indexPrefix=prefix)
    sessions = sessionmaker(engine, expire_on_commit=False)
    coordinator = LexicalCoordination(sessions)
    createIndex = OpenSearchLexicalIndex.createIndex
    requests: list[str] = []

    def delayFirstCreate(target: OpenSearchLexicalIndex, *, operationId: str, timeoutSeconds: float) -> None:
        requests.append(operationId)
        if len(requests) == 2:
            # The original request lands after the retry has reserved the absent name.
            createIndex(target, operationId=requests[0], timeoutSeconds=timeoutSeconds)
        raise TimeoutError("Delayed BM25 create")

    try:
        monkeypatch.setattr(OpenSearchLexicalIndex, "createIndex", delayFirstCreate)
        for attempt in range(2):
            with pytest.raises(LexicalIndexError, match="reconciliation"):
                coordinator.ensureIndex(scope=scope, native=native)
            if resolveInBackground and attempt == 0:
                LexicalIndexResolution(sessionFactory=sessions).resolveDue(time.monotonic() + 30)
        original: str = native.getIndexUuid()
        assert coordinator.ensureIndex(scope=scope, native=native)[0] == original
        assert len(requests) == 2
    finally:
        httpx.delete(f"{endpoint}/{native.indexName}", timeout=5, trust_env=False)
        native.close()


def test_bm25_create_does_not_bind_an_acknowledged_index_from_another_reservation(
    turnoverRuntime: tuple[Engine, str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shared.services.retrieval.lexical.coordination import LexicalCoordination
    from shared.services.retrieval.lexical.error import LexicalIndexError
    from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
    from shared.services.retrieval.lexical.scope import LexicalScope

    engine, endpoint, prefix = turnoverRuntime
    scope = LexicalScope(ownerId="turnover-contract", namespace="foreign-create")
    native = OpenSearchLexicalIndex(endpoint=endpoint, scope=scope, indexPrefix=prefix)
    coordinator = LexicalCoordination(sessionmaker(engine, expire_on_commit=False))
    createIndex = OpenSearchLexicalIndex.createIndex

    def createAnotherIndex(target: OpenSearchLexicalIndex, *, operationId: str, timeoutSeconds: float) -> None:
        createIndex(target, operationId="foreign", timeoutSeconds=timeoutSeconds)

    try:
        monkeypatch.setattr(OpenSearchLexicalIndex, "createIndex", createAnotherIndex)
        with pytest.raises(LexicalIndexError, match="reconciliation"):
            coordinator.ensureIndex(scope=scope, native=native)
        original: str = native.getIndexUuid()
        with pytest.raises(LexicalIndexError, match="creation identity"):
            coordinator.ensureIndex(scope=scope, native=native)
        assert native.getIndexUuid() == original
    finally:
        httpx.delete(f"{endpoint}/{native.indexName}", timeout=5, trust_env=False)
        native.close()


@pytest.mark.parametrize("didCreate", [False, True])
def test_async_bm25_create_timeout_retries_only_an_absent_index(
    turnoverRuntime: tuple[Engine, str, str], monkeypatch: pytest.MonkeyPatch, didCreate: bool,
) -> None:
    from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
    from shared.services.retrieval.lexical.asynccoordination import AsyncLexicalCoordination
    from shared.services.retrieval.lexical.asyncdatabase import AsyncLexicalDatabase
    from shared.services.retrieval.lexical.asyncnative import AsyncOpenSearchLexicalIndex
    from shared.services.retrieval.lexical.asyncruntime import AsyncOpenSearchRuntime
    from shared.services.retrieval.lexical.error import LexicalIndexError
    from shared.services.retrieval.lexical.scope import LexicalScope

    engine, endpoint, prefix = turnoverRuntime
    scope = LexicalScope(ownerId="turnover-contract", namespace="async-create")
    createIndex = AsyncOpenSearchLexicalIndex.createIndex
    reservations: list[str] = []

    async def interruptFirstCreate(target: AsyncOpenSearchLexicalIndex, *, operationId: str, timeoutSeconds: float) -> None:
        reservations.append(operationId)
        if didCreate or len(reservations) > 1:
            await createIndex(target, operationId=operationId, timeoutSeconds=timeoutSeconds)
        if len(reservations) == 1:
            raise TimeoutError("BM25 creation timed out")

    async def admitAfterTimeout() -> None:
        bridge: AsyncEngine = create_async_engine(engine.url.set(drivername="postgresql+asyncpg"))
        coordinator = AsyncLexicalCoordination(AsyncLexicalDatabase(bridge))
        native = AsyncOpenSearchLexicalIndex(endpoint=endpoint, scope=scope, indexPrefix=prefix)
        try:
            with pytest.raises(LexicalIndexError, match="reconciliation"):
                await coordinator.ensureIndex(scope=scope, native=native)
            original: str | None = await native.getIndexUuid() if didCreate else None
            recovered, _ = await coordinator.ensureIndex(scope=scope, native=native)
            assert recovered == await native.getIndexUuid()
            if didCreate:
                assert recovered == original and len(reservations) == 1
            else:
                assert len(reservations) == 2 and reservations[0] == reservations[1]
        finally:
            native.close()
            await bridge.dispose()
            await AsyncOpenSearchRuntime.closeCurrent()
            httpx.delete(f"{endpoint}/{native.indexName}", timeout=5, trust_env=False)

    monkeypatch.setattr(AsyncOpenSearchLexicalIndex, "createIndex", interruptFirstCreate)
    asyncio.run(admitAfterTimeout())


@pytest.mark.parametrize("isAsync", [False, True])
@pytest.mark.parametrize("hasExpired", [False, True])
def test_snapshot_transport_timeout_is_admission_timeout_only_at_deadline(
    turnoverRuntime: tuple[Engine, str, str], monkeypatch: pytest.MonkeyPatch, isAsync: bool, hasExpired: bool,
) -> None:
    from types import SimpleNamespace

    from sqlalchemy.ext.asyncio import create_async_engine
    from shared.services.retrieval.lexical import coordination
    from shared.services.retrieval.lexical.asynccoordination import AsyncLexicalCoordination
    from shared.services.retrieval.lexical.asyncdatabase import AsyncLexicalDatabase
    from shared.services.retrieval.lexical.asyncnative import AsyncOpenSearchLexicalIndex
    from shared.services.retrieval.lexical.asyncruntime import AsyncOpenSearchRuntime
    from shared.services.retrieval.lexical.error import LexicalIndexError
    from shared.services.retrieval.lexical.nativestate import NativeLifecycleSnapshot
    from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
    from shared.services.retrieval.lexical.scope import LexicalScope

    engine, endpoint, prefix = turnoverRuntime
    scope = LexicalScope(ownerId="turnover-contract", namespace="snapshot-timeout")
    elapsed: float = 0
    monkeypatch.setattr(coordination, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + elapsed))

    def expire(*args: object, **options: object) -> httpx.Response:
        nonlocal elapsed
        if hasExpired:
            elapsed += coordination._WAIT_SECONDS
        raise httpx.ReadTimeout("Injected snapshot timeout")

    async def expireAsync(*args: object, **options: object) -> httpx.Response:
        return expire()

    async def admitAsync() -> None:
        bridge = create_async_engine(engine.url.set(drivername="postgresql+asyncpg"))
        target = AsyncOpenSearchLexicalIndex(endpoint=endpoint, scope=scope, indexPrefix=prefix)
        try:
            monkeypatch.setattr(httpx.AsyncClient, "request", expireAsync)
            await AsyncLexicalCoordination(AsyncLexicalDatabase(bridge)).ensureIndex(scope=scope, native=target)
        finally:
            await bridge.dispose()
            await AsyncOpenSearchRuntime.closeCurrent()

    with pytest.raises(LexicalIndexError) as failure:
        if isAsync:
            asyncio.run(admitAsync())
        else:
            # Let the exact lookup miss. Time out the subsequent full-capacity read.
            native = OpenSearchLexicalIndex(endpoint=endpoint, scope=scope, indexPrefix=prefix)
            original = native.getLifecycleSnapshot

            def read(*, isExact: bool, timeoutSeconds: float) -> NativeLifecycleSnapshot:
                if not isExact:
                    monkeypatch.setattr(httpx.Client, "request", expire)
                return original(isExact=isExact, timeoutSeconds=timeoutSeconds)

            try:
                monkeypatch.setattr(native, "getLifecycleSnapshot", read)
                coordinator = coordination.LexicalCoordination(sessionmaker(engine, expire_on_commit=False))
                coordinator.ensureIndex(scope=scope, native=native)
            finally:
                native.close()
    assert failure.value.isAdmissionTimeout == hasExpired
    assert failure.value.isRetryable
    if not hasExpired:
        assert isinstance(failure.value.__cause__, httpx.ReadTimeout)


def test_failed_second_create_resumes_without_replacing_the_baseline(
    turnoverRuntime: tuple[Engine, str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shared.services.retrieval.lexical.coordination import LexicalCoordination
    from shared.services.retrieval.lexical.error import LexicalIndexError
    from shared.services.retrieval.lexical.grepindex.lifecycle import GrepLifecycle
    from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
    from shared.services.retrieval.lexical.scope import LexicalScope

    engine, endpoint, prefix = turnoverRuntime
    scope = LexicalScope(ownerId="pair-contract", namespace="interrupted")
    native = OpenSearchLexicalIndex(endpoint=endpoint, scope=scope, indexPrefix=prefix)
    sessions = sessionmaker(engine, expire_on_commit=False)
    coordination = LexicalCoordination(sessions)
    lifecycle = GrepLifecycle(sessions)
    createIndex = OpenSearchLexicalIndex.createIndex

    def loseAcknowledgment(target: OpenSearchLexicalIndex, *, operationId: str, timeoutSeconds: float) -> None:
        createIndex(target, operationId=operationId, timeoutSeconds=timeoutSeconds)
        raise LexicalIndexError("Lost grep create response", hasUnknownOutcome=True)

    try:
        baseline, _ = coordination.ensureIndex(scope=scope, native=native)
        with monkeypatch.context() as failure:
            failure.setattr(OpenSearchLexicalIndex, "createIndex", loseAcknowledgment)
            with pytest.raises(LexicalIndexError, match="reconciliation"):
                with lifecycle.acquire(scope=scope, native=native, kind="write"):
                    pytest.fail("Unverified creation cannot admit a writer")
        original: str = native.forGrep(scope).getIndexUuid()
        with lifecycle.acquire(scope=scope, native=native, kind="write") as lease:
            assert lease.indexUuid == original and native.getIndexUuid() == baseline
    finally:
        for target in (native.forGrep(scope), native):
            httpx.delete(f"{endpoint}/{target.indexName}", timeout=5, trust_env=False)
            target.close()


def test_grep_lease_blocks_empty_close_and_eviction_and_rejects_identity_drift(
    turnoverRuntime: tuple[Engine, str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shared.core.config import settings
    from shared.models.database.grepnamespace import GrepNamespaceIndex
    from shared.services.retrieval.lexical.coordination import LexicalCoordination
    from shared.services.retrieval.lexical.error import LexicalIndexError
    from shared.services.retrieval.lexical.grepindex.lifecycle import GrepLifecycle
    from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
    from shared.services.retrieval.lexical.scope import LexicalScope

    engine, endpoint, prefix = turnoverRuntime
    scope = LexicalScope(ownerId="pair-contract", namespace="protected")
    other = LexicalScope(ownerId="pair-contract", namespace="waiting")
    native = OpenSearchLexicalIndex(endpoint=endpoint, scope=scope, indexPrefix=prefix)
    sessions = sessionmaker(engine, expire_on_commit=False)
    coordination = LexicalCoordination(sessions)
    lifecycle = GrepLifecycle(sessions)
    monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_OPEN_INDEX_LIMIT", 2)
    monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_IDLE_HIGH_WATERMARK", 2)
    monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_IDLE_LOW_WATERMARK", 1)
    try:
        coordination.ensureIndex(scope=scope, native=native)
        with lifecycle.acquire(scope=scope, native=native, kind="write") as lease:
            assert not coordination.closeEmpty(scope=scope, native=native)
            assert coordination.trimIdle(native) == 0
            with pytest.raises(LexicalIndexError, match="admission timed out"):
                coordination.ensureIndex(scope=other, native=native.forScope(other))
            with sessions.begin() as db:
                lifecycle.requireLease(db, lease)
        with sessions.begin() as db:
            registry = db.get(GrepNamespaceIndex, scope.fingerprint)
            assert registry is not None
            registry.tokenizerVersion = "wrong-tokenizer"
        with pytest.raises(LexicalIndexError, match="reverification"):
            with lifecycle.acquire(scope=scope, native=native, kind="verify"):
                pytest.fail("Tokenization drift must fail admission")
    finally:
        for target in (native.forScope(other), native.forGrep(scope), native):
            httpx.delete(f"{endpoint}/{target.indexName}", timeout=5, trust_env=False)
            target.close()


def test_async_grep_lease_releases_after_cancellation_and_backup_rejects_bad_digests(
    turnoverRuntime: tuple[Engine, str, str],
) -> None:
    from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

    from shared.models.database.greplease import GrepLease
    from shared.services.retrieval.lexical.asyncdatabase import AsyncLexicalDatabase
    from shared.services.retrieval.lexical.asyncruntime import AsyncOpenSearchRuntime
    from shared.services.retrieval.lexical.coordination import LexicalCoordination
    from shared.services.retrieval.lexical.error import LexicalIndexError
    from shared.services.retrieval.lexical.grepindex.backup import GrepBackup
    from shared.services.retrieval.lexical.grepindex.compiler import GrepCompiler
    from shared.services.retrieval.lexical.grepindex.lifecycle import GrepLifecycle
    from shared.services.retrieval.lexical.grepindex.row import GrepRow
    from shared.services.retrieval.lexical.grepindex.writer import GrepWriter
    from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
    from shared.services.retrieval.lexical.scope import LexicalScope

    engine, endpoint, prefix = turnoverRuntime
    scope = LexicalScope(ownerId="pair-contract", namespace="backup")
    native = OpenSearchLexicalIndex(endpoint=endpoint, scope=scope, indexPrefix=prefix)
    sessions = sessionmaker(engine, expire_on_commit=False)

    async def cancelHolder(identity: str) -> None:
        bridge: AsyncEngine = create_async_engine(engine.url.set(drivername="postgresql+asyncpg"))
        lifecycle = GrepLifecycle(AsyncLexicalDatabase(bridge))
        try:
            with pytest.raises(asyncio.CancelledError):
                async with lifecycle.acquireAsync(scope=scope, kind="verify") as active:
                    assert active.indexUuid == identity
                    raise asyncio.CancelledError
        finally:
            await bridge.dispose()
            await AsyncOpenSearchRuntime.closeCurrent()

    try:
        LexicalCoordination(sessions).ensureIndex(scope=scope, native=native)
        with GrepLifecycle(sessions).acquire(scope=scope, native=native, kind="write") as lease:
            build = GrepCompiler.compileBuild(scope=scope, documentId="document", revisionId="revision",
                buildId="test-build", rows=(GrepRow("row", "chunk", "section", 1, "text", "Text"),))
            GrepWriter(lease.native, indexUuid=lease.indexUuid).writeBuild(build)
            frozen: dict[str, object] = {
                "index_name": lease.native.indexName, "namespace_index_id": scope.fingerprint,
                "document_id": build.documentId, "revision_id": build.revisionId, "build_id": build.buildId,
                "source_build_id": "baseline", "source_hash": build.sourceHash,
                "expected_count": 1, "publication_number": 1,
            }

            def search(payload: dict[str, object]) -> object:
                response = httpx.post(f"{endpoint}/{lease.native.indexName}/_search", json=payload, trust_env=False)
                response.raise_for_status()
                return response.json()

            GrepBackup.verify(lease.native.indexName, frozen, search)
            with pytest.raises(LexicalIndexError, match="frozen binding"):
                GrepBackup.verify(lease.native.indexName, {**frozen, "source_hash": "bad"}, search)
        asyncio.run(cancelHolder(lease.indexUuid))
        with sessions.begin() as database:
            assert database.scalar(select(func.count()).select_from(GrepLease)) == 0
    finally:
        for target in (native.forGrep(scope), native):
            httpx.delete(f"{endpoint}/{target.indexName}", timeout=5, trust_env=False)
            target.close()

@pytest.mark.parametrize("isGrep", [False, True])
@pytest.mark.parametrize("background", [False, True])
def test_absence_does_not_release_the_last_creation_slot(
    turnoverRuntime: tuple[Engine, str, str], monkeypatch: pytest.MonkeyPatch, isGrep: bool, background: bool,
) -> None:
    from shared.core.config import settings
    from shared.models.database.grepnamespace import GrepNamespaceIndex
    from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
    from shared.services.retrieval.lexical import coordination
    from shared.services.retrieval.lexical.error import LexicalIndexError
    from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
    from shared.services.retrieval.lexical.scope import LexicalScope

    engine, endpoint, prefix = turnoverRuntime
    sessions = sessionmaker(engine, expire_on_commit=False)
    coordinator = coordination.LexicalCoordination(sessions)
    scope = LexicalScope(ownerId="turnover-contract", namespace="late-slot")
    competitor = LexicalScope(ownerId=scope.ownerId, namespace="other-slot")
    baseline = OpenSearchLexicalIndex(endpoint=endpoint, scope=scope, indexPrefix=prefix)
    target = baseline.forGrep(scope) if isGrep else baseline
    other = baseline.forScope(competitor)
    registry = GrepNamespaceIndex if isGrep else LexicalNamespaceIndex
    monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_OPEN_INDEX_LIMIT", 2 if isGrep else 1)
    tokens: list[str] = []

    def delay(target: OpenSearchLexicalIndex, *, operationId: str, timeoutSeconds: float) -> None:
        tokens.append(operationId)
        raise TimeoutError("create still in flight")

    try:
        if isGrep:
            coordinator.ensureIndex(scope=scope, native=baseline)
        with monkeypatch.context() as fault:
            fault.setattr(OpenSearchLexicalIndex, "createIndex", delay)
            with pytest.raises(LexicalIndexError, match="reconciliation"):
                coordinator.ensureIndex(scope=scope, native=target)
        assert coordinator.resolveUnsettled(scope=scope, native=target) == "pending"
        with monkeypatch.context() as fault:
            fault.setattr(coordination, "_WAIT_SECONDS", 0.4)
            with pytest.raises(LexicalIndexError) as denied:
                coordinator.ensureIndex(scope=competitor, native=other, preserveBaseline=True)
            assert denied.value.isAdmissionTimeout
        if background:
            with sessions.begin() as db:
                row = db.get(registry, scope.fingerprint)
                assert row is not None and row.operationId == tokens[0]
                row.lastUsedAt -= timedelta(minutes=1)
            coordinator.resolveUnsettled(scope=scope, native=target)
        else:
            target.createIndex(operationId=tokens[0], timeoutSeconds=10)
        bound, _ = coordinator.ensureIndex(scope=scope, native=target)
        snapshot = target.getLifecycleSnapshot(isExact=False, timeoutSeconds=10)
        assert snapshot.getIndexUuid(other.indexName) is None
        assert snapshot.getIndexUuid(target.indexName) == bound
        assert snapshot.getMappingMetadata(target.indexName)["creationToken"] == tokens[0]
    finally:
        for index in {target, other, baseline}:
            httpx.delete(f"{endpoint}/{index.indexName}", timeout=5, trust_env=False)
            index.close()


@pytest.mark.parametrize("delivery", ["absent", "ready", "foreign"])
def test_gated_resume_reconciles_the_first_grep_creation(
    turnoverRuntime: tuple[Engine, str, str], monkeypatch: pytest.MonkeyPatch, delivery: str,
) -> None:
    from shared.models.database.grepnamespace import GrepNamespaceIndex
    from shared.models.database.lexicalcontrol import LexicalBackendControl
    from shared.services.retrieval.lexical.coordination import LexicalCoordination
    from shared.services.retrieval.lexical.error import LexicalIndexError
    from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
    from shared.services.retrieval.lexical.scope import LexicalScope
    from shared.services.retrieval.lexical.transition import LexicalTransition

    engine, endpoint, prefix = turnoverRuntime
    sessions = sessionmaker(engine, expire_on_commit=False)
    coordinator = LexicalCoordination(sessions)
    scope = LexicalScope(ownerId="turnover-contract", namespace="first-grep")
    baseline = OpenSearchLexicalIndex(endpoint=endpoint, scope=scope, indexPrefix=prefix)
    grep = baseline.forGrep(scope)
    transition = LexicalTransition(sessionFactory=sessions)
    tokens: list[str] = []

    def delay(target: OpenSearchLexicalIndex, *, operationId: str, timeoutSeconds: float) -> None:
        tokens.append(operationId)
        raise TimeoutError("lost create before restart")

    try:
        _, epoch = coordinator.ensureIndex(scope=scope, native=baseline)
        with monkeypatch.context() as fault:
            fault.setattr(OpenSearchLexicalIndex, "createIndex", delay)
            with pytest.raises(LexicalIndexError, match="reconciliation"):
                coordinator.ensureIndex(scope=scope, native=grep)
        transition.run("gate", targetBackend="opensearch", execute=True, expectedEpoch=epoch)
        if delivery != "absent":
            grep.createIndex(operationId=tokens[0] if delivery == "ready" else str(uuid4()), timeoutSeconds=10)
        if delivery == "foreign":
            # Refuse the foreign token without a separate BM25 lookup per pending grep row.
            lookups: list[str] = []

            def observe(connection: object, cursor: object, statement: str, *args: object) -> None:
                if "FROM lexical_namespace_indexes " in statement and "WHERE lexical_namespace_indexes.id =" in statement:
                    lookups.append(statement)

            event.listen(engine, "before_cursor_execute", observe)
            try:
                with pytest.raises(LexicalIndexError):
                    transition.run("resume", targetBackend="opensearch", execute=True, expectedEpoch=epoch + 1)
                assert not lookups
            finally:
                event.remove(engine, "before_cursor_execute", observe)
        else:
            transition.run("resume", targetBackend="opensearch", execute=True, expectedEpoch=epoch + 1)
        with sessions() as db:
            control = db.get(LexicalBackendControl, 1)
            row = db.get(GrepNamespaceIndex, scope.fingerprint)
            assert row is not None and control is not None and row.backendEpoch == control.epoch
            if delivery == "foreign":
                assert control.mode == "gated" and row.indexUuid is None and row.operationId == tokens[0]
            else:
                assert control.mode == "serving" and row.indexUuid == grep.getIndexUuid()
                assert row.operationId is None and row.state == "open"
                observed = grep.getLifecycleSnapshot(isExact=True, timeoutSeconds=10)
                assert observed.getMappingMetadata(grep.indexName)["creationToken"] == tokens[0]
    finally:
        for index in (grep, baseline):
            httpx.delete(f"{endpoint}/{index.indexName}", timeout=5, trust_env=False)
            index.close()
