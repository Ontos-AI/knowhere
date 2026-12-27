"""Owned PostgreSQL checks: empty indexes close once; unknown close outcomes are retried, resolved, and alerted;
admission never judges an index by a node snapshot older than its registry row."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, Literal, cast
from uuid import uuid4

import pytest
from loguru import logger
from sqlalchemy import create_engine
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import Session, sessionmaker

from shared.testing.contract_runtime import (
    PostgreSQLProcess, clear_application_modules, configure_contract_environment,
    get_contract_database_url, prepare_contract_storage,
)

_CloseBehaviour = Literal["normal", "unanswered", "lostResponse"]


@dataclass
class FakeNode:
    """One OpenSearch node: index state, plus how it answers the next close requests."""

    uuids: dict[str, str] = field(default_factory=dict)
    openNames: set[str] = field(default_factory=set)
    startingNames: set[str] = field(default_factory=set)
    mappingMetadata: dict[str, dict[str, str]] = field(default_factory=dict)
    closeBehaviours: list[_CloseBehaviour] = field(default_factory=list)
    closeRequests: list[str] = field(default_factory=list)
    closeTimeouts: list[float] = field(default_factory=list)
    openRequests: list[str] = field(default_factory=list)
    deletedIdentities: list[str] = field(default_factory=list)
    undeletableIdentities: set[str] = field(default_factory=set)

    def snapshot(self) -> Any:
        from shared.services.retrieval.lexical.nativestate import NativeLifecycleSnapshot
        return NativeLifecycleSnapshot.model_validate({
            "cluster_uuid": "cluster", "nodes": {"node": {"ephemeral_id": "incarnation"}},
            "metadata": {"indices": {name: {"state": "open" if name in self.openNames else "close",
                "settings": {"index": {"uuid": uuid}},
                "mappings": {"_doc": {"_meta": self.mappingMetadata.get(name, {})}}} for name, uuid in self.uuids.items()}},
            "routing_table": {"indices": {name: {"shards": {"0": [{"primary": True,
                "state": "INITIALIZING" if name in self.startingNames else "STARTED"}]}}
                for name in self.openNames}},
            "blocks": {"indices": {name: {"4": {"levels": ["read", "write"]}}
                for name in self.uuids if name not in self.openNames}},
        })

    def open(self, name: str) -> None:
        self.openRequests.append(name)
        self.openNames.add(name)

    def delete(self, name: str, identity: str) -> bool:
        assert name in self.openNames, "records can only be deleted from an open index"
        if identity in self.undeletableIdentities:
            return False
        self.deletedIdentities.append(identity)
        return True

    def close(self, name: str, *, timeoutSeconds: float) -> None:
        from shared.services.retrieval.lexical.error import LexicalIndexError
        self.closeRequests.append(name)
        self.closeTimeouts.append(timeoutSeconds)
        behaviour: _CloseBehaviour = self.closeBehaviours.pop(0) if self.closeBehaviours else "normal"
        if behaviour == "unanswered":
            raise LexicalIndexError("Native lexical transport failed", isRetryable=True, hasUnknownOutcome=True)
        self.openNames.discard(name)
        if behaviour == "lostResponse":
            raise LexicalIndexError("Native lexical transport failed", isRetryable=True, hasUnknownOutcome=True)


class FakeIndex:
    def __init__(self, node: FakeNode, indexName: str) -> None:
        self.node: FakeNode = node
        self.indexName: str = indexName

    def getLifecycleSnapshot(self, **arguments: object) -> Any:
        return self.node.snapshot()

    def forScope(self, scope: object) -> FakeIndex:
        return self

    def getClusterUuid(self) -> str:
        return "cluster"

    def getIndexUuid(self) -> str:
        return self.node.uuids[self.indexName]

    def setIndexOpen(self, *, isOpen: bool, timeoutSeconds: float, **arguments: object) -> None:
        if isOpen:
            self.node.open(self.indexName)
            return
        self.node.close(self.indexName, timeoutSeconds=timeoutSeconds)

    def deleteDocument(self, documentId: str) -> bool:
        return self.node.delete(self.indexName, documentId)

    def deleteBuild(self, buildId: str) -> bool:
        return self.node.delete(self.indexName, buildId)

    def close(self) -> None:
        pass


@dataclass(frozen=True)
class ResolutionRuntime:
    engine: Engine
    node: FakeNode
    sent: list[tuple[str, tuple[object, ...], float]]
    records: list[dict[str, Any]]

    def addIndex(self, namespace: str, *, state: str, isNativeOpen: bool, nativeUuid: str = "uuid") -> tuple[Any, FakeIndex]:
        from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
        from shared.services.retrieval.lexical.scope import LexicalScope
        scope = LexicalScope(ownerId="resolution-user", namespace=namespace)
        indexName: str = f"knowhere-test-{scope.fingerprint[:48]}"
        with Session(self.engine) as db, db.begin():
            db.add(LexicalNamespaceIndex(id=scope.fingerprint, ownerId=scope.ownerId, namespace=namespace,
                corpusKind="private", indexName=indexName, indexUuid="uuid", state=state,
                operationId=None if state in ("open", "closed") else str(uuid4())))
        self.node.uuids[indexName] = nativeUuid
        if isNativeOpen:
            self.node.openNames.add(indexName)
        self.sent.clear()
        return scope, FakeIndex(self.node, indexName)

    def addArchivedDocuments(self, scope: Any, count: int) -> list[str]:
        """Archive documents whose index cleanup is already due."""
        from shared.models.database.document import Document
        from shared.models.database.user import User
        from shared.services.retrieval.lexical.coordination import LexicalCoordination
        documentIds: list[str] = [f"doc_{uuid4().hex[:12]}" for _ in range(count)]
        with Session(self.engine) as db, db.begin():
            db.merge(User(id=scope.ownerId, name="Resolution", email="resolution@example.invalid"))
            db.flush()
            dueAt = LexicalCoordination.getDatabaseTime(db)
            db.add_all([Document(document_id=documentId, user_id=scope.ownerId, namespace=scope.namespace,
                status="archived", index_cleanup_after=dueAt) for documentId in documentIds])
        self.sent.clear()
        return documentIds

    def addFailedAttempt(self, scope: Any, documentId: str) -> str:
        """Record a failed enrichment attempt whose index cleanup is already due."""
        from shared.models.database.document_enrichment_publication import DocumentEnrichmentPublication
        from shared.services.retrieval.lexical.coordination import LexicalCoordination
        attemptId: str = str(uuid4())
        with Session(self.engine) as db, db.begin():
            _, revisionId = self._addRevision(db, scope, documentId)
            db.add(DocumentEnrichmentPublication(id=attemptId, document_id=documentId, job_result_id=revisionId,
                user_id=scope.ownerId, namespace=scope.namespace, scope_id="scope", state="failed",
                cleanup_after=LexicalCoordination.getDatabaseTime(db)))
        self.sent.clear()
        return attemptId

    def addRetiredBuild(self, scope: Any, documentId: str) -> str:
        """Record a retired build whose cleanup is due but was never dispatched."""
        from shared.models.database.indexing import IndexingAttempt
        from shared.models.database.lexicalbuild import LexicalBuild
        buildId: str = str(uuid4())
        with Session(self.engine) as db, db.begin():
            jobId, revisionId = self._addRevision(db, scope, documentId)
            attempt: IndexingAttempt = IndexingAttempt(jobId=jobId, revisionId=revisionId, state="succeeded")
            db.add(attempt)
            db.flush()
            db.add(LexicalBuild(id=buildId, attemptId=attempt.id, namespaceIndexId=scope.fingerprint,
                documentId=documentId, revisionId=revisionId, ownerToken=str(uuid4()), state="retired",
                cleanupState="pending"))
        self.sent.clear()
        return buildId

    @staticmethod
    def _addRevision(db: Session, scope: Any, documentId: str) -> tuple[str, str]:
        from shared.models.database.job import Job
        from shared.models.database.job_result import JobResult
        jobId: str = f"job-{uuid4().hex[:20]}"
        db.add(Job(job_id=jobId, user_id=scope.ownerId, job_type="document_ingestion", source_type="file", status="done"))
        db.flush()
        result: JobResult = JobResult(job_id=jobId, document_id=documentId, delivery_mode="url")
        db.add(result)
        db.flush()
        return jobId, result.id

    def state(self, scope: Any) -> str:
        from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
        with Session(self.engine) as db:
            row: LexicalNamespaceIndex | None = db.get(LexicalNamespaceIndex, scope.fingerprint)
            assert row is not None
            return row.state

    def alerts(self) -> list[dict[str, Any]]:
        return [record for record in self.records
            if record["extra"].get("event") == "lexical.index_lifecycle.unresolved"]


@pytest.fixture
def resolutionRuntime(monkeypatch: pytest.MonkeyPatch, postgresql_proc: PostgreSQLProcess) -> Iterator[ResolutionRuntime]:
    configure_contract_environment(monkeypatch, postgresql_proc)
    monkeypatch.setenv("KNOWHERE_LEXICAL_BACKEND", "opensearch")
    clear_application_modules()
    asyncio.run(prepare_contract_storage())
    from shared.core.celery_app import celery_app
    for taskName in ("maintainLexical", "cleanBuild", "cleanArchivedDocument", "cleanFailedAttempt", "resolveIndex"):
        celery_app.tasks.pop(f"shared.services.retrieval.lexical.maintenance.{taskName}", None)
    from shared.services.retrieval.lexical import additivecleanup, cleanup, resolution
    from shared.services.retrieval.lexical.maintenance_signals import LexicalMaintenanceSignals

    engine: Engine = create_engine(make_url(get_contract_database_url()).set(drivername="postgresql+psycopg2"))
    node: FakeNode = FakeNode()
    sent: list[tuple[str, tuple[object, ...], float]] = []
    records: list[dict[str, Any]] = []

    def captureTask(name: str, args: tuple[object, ...] = (), countdown: float = 0, **options: object) -> None:
        sent.append((name, tuple(args), countdown))

    def openNative(*, scope: Any, **arguments: object) -> FakeIndex:
        return FakeIndex(node, f"knowhere-test-{scope.fingerprint[:48]}")

    monkeypatch.setattr(celery_app, "send_task", captureTask)
    monkeypatch.setattr(LexicalMaintenanceSignals, "_dispatchPool",
        SimpleNamespace(trySubmit=lambda operation: operation() or True, close=lambda: None))
    for module in (additivecleanup, cleanup, resolution):
        monkeypatch.setattr(module, "OpenSearchLexicalIndex", openNative)
    sinkId: int = logger.add(lambda message: records.append(dict(message.record)), level="INFO")
    LexicalMaintenanceSignals.install()
    try:
        yield ResolutionRuntime(engine, node, sent, records)
    finally:
        LexicalMaintenanceSignals.uninstall()
        logger.remove(sinkId)
        engine.dispose()


def _coordination(runtime: ResolutionRuntime) -> Any:
    from shared.services.retrieval.lexical.coordination import LexicalCoordination
    return LexicalCoordination(sessionmaker(runtime.engine, expire_on_commit=False))


def test_unanswered_close_is_retried_until_the_index_reads_closed(resolutionRuntime: ResolutionRuntime) -> None:
    from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex

    scope, native = resolutionRuntime.addIndex("retried", state="open", isNativeOpen=True)
    resolutionRuntime.node.closeBehaviours = ["unanswered", "unanswered"]
    assert _coordination(resolutionRuntime).closeEmpty(scope=scope, native=cast(OpenSearchLexicalIndex, native))
    assert resolutionRuntime.state(scope) == "closed"
    assert len(resolutionRuntime.node.closeRequests) == 3
    assert resolutionRuntime.sent == []


def test_lost_close_response_is_settled_by_reading_the_index(resolutionRuntime: ResolutionRuntime) -> None:
    from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex

    scope, native = resolutionRuntime.addIndex("lost-response", state="open", isNativeOpen=True)
    resolutionRuntime.node.closeBehaviours = ["lostResponse"]
    assert _coordination(resolutionRuntime).closeEmpty(scope=scope, native=cast(OpenSearchLexicalIndex, native))
    assert resolutionRuntime.state(scope) == "closed"
    assert len(resolutionRuntime.node.closeRequests) == 1


def test_close_that_never_answers_is_uncertain_and_dispatches_resolution(resolutionRuntime: ResolutionRuntime) -> None:
    from shared.services.retrieval.lexical.error import LexicalIndexError
    from shared.services.retrieval.lexical.maintenance_signals import RESOLUTION_DELAY_SECONDS, RESOLVE_INDEX_TASK
    from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex

    scope, native = resolutionRuntime.addIndex("never-answers", state="open", isNativeOpen=True)
    resolutionRuntime.node.closeBehaviours = ["unanswered"] * 3
    with pytest.raises(LexicalIndexError, match="requires reconciliation"):
        _coordination(resolutionRuntime).closeEmpty(scope=scope, native=cast(OpenSearchLexicalIndex, native))
    assert len(resolutionRuntime.node.closeRequests) == 3
    assert resolutionRuntime.state(scope) == "uncertain"
    assert resolutionRuntime.sent == [(RESOLVE_INDEX_TASK, (scope.fingerprint,), RESOLUTION_DELAY_SECONDS)]
    assert resolutionRuntime.alerts() == []


def test_resolution_records_a_close_that_finished_on_the_node(resolutionRuntime: ResolutionRuntime) -> None:
    from shared.services.retrieval.lexical.resolution import LexicalIndexResolution

    scope, _ = resolutionRuntime.addIndex("finished-late", state="uncertain", isNativeOpen=False)
    assert LexicalIndexResolution().resolveDispatched(scope.fingerprint, 0) == "closed"
    assert resolutionRuntime.state(scope) == "closed"
    assert resolutionRuntime.node.closeRequests == []
    assert resolutionRuntime.sent == []


def test_resolution_closes_an_index_that_is_still_open(resolutionRuntime: ResolutionRuntime) -> None:
    from shared.services.retrieval.lexical.resolution import LexicalIndexResolution

    scope, native = resolutionRuntime.addIndex("still-open", state="uncertain", isNativeOpen=True)
    assert LexicalIndexResolution().resolveDispatched(scope.fingerprint, 0) == "closed"
    assert resolutionRuntime.state(scope) == "closed"
    assert resolutionRuntime.node.closeRequests == [native.indexName]
    assert resolutionRuntime.sent == []


def test_resolution_retries_itself_then_alerts_without_a_second_chain(resolutionRuntime: ResolutionRuntime) -> None:
    from shared.services.retrieval.lexical.maintenance_signals import RESOLVE_INDEX_TASK
    from shared.services.retrieval.lexical.resolution import LexicalIndexResolution

    scope, _ = resolutionRuntime.addIndex("keeps-failing", state="uncertain", isNativeOpen=True)
    resolutionRuntime.node.closeBehaviours = ["unanswered"] * 9
    resolution = LexicalIndexResolution()
    assert resolution.resolveDispatched(scope.fingerprint, 0) == "rescheduled"
    # Only the self-scheduled retry: the failed attempt's own uncertain commit is suppressed.
    assert resolutionRuntime.sent == [(RESOLVE_INDEX_TASK, (scope.fingerprint, 1), 60)]
    assert resolution.resolveDispatched(scope.fingerprint, 1) == "rescheduled"
    assert resolutionRuntime.alerts() == []
    assert resolution.resolveDispatched(scope.fingerprint, 2) == "failed"
    assert len(resolutionRuntime.sent) == 2
    assert resolutionRuntime.state(scope) == "uncertain"
    alerts: list[dict[str, Any]] = resolutionRuntime.alerts()
    assert len(alerts) == 1 and alerts[0]["level"].name == "ERROR"
    assert alerts[0]["extra"]["registry_ids"] == [scope.fingerprint]


def test_identity_mismatch_is_never_closed_automatically(resolutionRuntime: ResolutionRuntime) -> None:
    from shared.services.retrieval.lexical.resolution import LexicalIndexResolution

    scope, _ = resolutionRuntime.addIndex("replaced", state="uncertain", isNativeOpen=True, nativeUuid="other-uuid")
    assert LexicalIndexResolution().resolveDispatched(scope.fingerprint, 2) == "failed"
    assert resolutionRuntime.state(scope) == "uncertain"
    assert resolutionRuntime.node.closeRequests == []
    assert len(resolutionRuntime.alerts()) == 1


def test_live_reservation_is_left_to_its_issuer(resolutionRuntime: ResolutionRuntime) -> None:
    from shared.services.retrieval.lexical.resolution import LexicalIndexResolution

    scope, _ = resolutionRuntime.addIndex("in-flight", state="closing", isNativeOpen=True)
    assert LexicalIndexResolution().resolveDispatched(scope.fingerprint, 2) == "pending"
    assert resolutionRuntime.state(scope) == "closing"
    assert resolutionRuntime.node.closeRequests == []
    assert resolutionRuntime.alerts() == []


def test_sweep_resolves_every_unsettled_index_and_alerts_once(resolutionRuntime: ResolutionRuntime) -> None:
    import time
    from shared.services.retrieval.lexical.resolution import LexicalIndexResolution

    finished, _ = resolutionRuntime.addIndex("sweep-finished", state="uncertain", isNativeOpen=False)
    stillOpen, _ = resolutionRuntime.addIndex("sweep-open", state="uncertain", isNativeOpen=True)
    replaced, _ = resolutionRuntime.addIndex("sweep-replaced", state="uncertain", isNativeOpen=True, nativeUuid="other")
    healthy, _ = resolutionRuntime.addIndex("sweep-healthy", state="open", isNativeOpen=True)
    assert LexicalIndexResolution().resolveDue(time.monotonic() + 60) == 2
    assert [resolutionRuntime.state(scope) for scope in (finished, stillOpen, replaced, healthy)] == [
        "closed", "closed", "uncertain", "open"]
    assert resolutionRuntime.sent == []
    alerts: list[dict[str, Any]] = resolutionRuntime.alerts()
    assert len(alerts) == 1 and alerts[0]["extra"]["registry_ids"] == [replaced.fingerprint]


def test_bulk_archive_closes_the_emptied_index_once(resolutionRuntime: ResolutionRuntime) -> None:
    from shared.services.retrieval.lexical import maintenance

    scope, native = resolutionRuntime.addIndex("bulk-archive", state="open", isNativeOpen=True)
    documentIds: list[str] = resolutionRuntime.addArchivedDocuments(scope, 5)
    for documentId in documentIds[:-1]:
        assert maintenance.cleanArchivedDocument.run(documentId) == "completed"
        assert resolutionRuntime.state(scope) == "open"
    assert maintenance.cleanArchivedDocument.run(documentIds[-1]) == "completed"
    assert resolutionRuntime.state(scope) == "closed"
    assert resolutionRuntime.node.deletedIdentities == documentIds
    assert resolutionRuntime.node.closeRequests == [native.indexName]
    assert resolutionRuntime.node.openRequests == []


def test_document_still_awaiting_cleanup_keeps_the_index_open(resolutionRuntime: ResolutionRuntime) -> None:
    from shared.services.retrieval.lexical import maintenance

    scope, _ = resolutionRuntime.addIndex("deferred-archive", state="open", isNativeOpen=True)
    deferredId, cleanedId = resolutionRuntime.addArchivedDocuments(scope, 2)
    resolutionRuntime.node.undeletableIdentities = {deferredId}
    assert maintenance.cleanArchivedDocument.run(deferredId) == "deferred"
    assert maintenance.cleanArchivedDocument.run(cleanedId) == "completed"
    assert resolutionRuntime.state(scope) == "open"
    assert resolutionRuntime.node.closeRequests == []


def test_pending_cleanup_in_another_namespace_does_not_hold_the_index_open(resolutionRuntime: ResolutionRuntime) -> None:
    from shared.services.retrieval.lexical import maintenance

    scope, native = resolutionRuntime.addIndex("finished-namespace", state="open", isNativeOpen=True)
    other, _ = resolutionRuntime.addIndex("busy-namespace", state="open", isNativeOpen=True)
    resolutionRuntime.addArchivedDocuments(other, 1)
    documentId: str = resolutionRuntime.addArchivedDocuments(scope, 1)[0]
    assert maintenance.cleanArchivedDocument.run(documentId) == "completed"
    assert [resolutionRuntime.state(item) for item in (scope, other)] == ["closed", "open"]
    assert resolutionRuntime.node.closeRequests == [native.indexName]


def test_last_failed_attempt_cleanup_closes_the_emptied_index(resolutionRuntime: ResolutionRuntime) -> None:
    from shared.services.retrieval.lexical import maintenance

    scope, native = resolutionRuntime.addIndex("failed-attempt", state="open", isNativeOpen=True)
    documentId: str = resolutionRuntime.addArchivedDocuments(scope, 1)[0]
    attemptId: str = resolutionRuntime.addFailedAttempt(scope, documentId)
    assert maintenance.cleanArchivedDocument.run(documentId) == "completed"
    assert resolutionRuntime.state(scope) == "open"
    assert maintenance.cleanFailedAttempt.run(attemptId) == "completed"
    assert resolutionRuntime.state(scope) == "closed"
    assert resolutionRuntime.node.deletedIdentities == [documentId, attemptId]
    assert resolutionRuntime.node.closeRequests == [native.indexName]
    assert resolutionRuntime.node.openRequests == []


def _sweepWithoutRegularScan(monkeypatch: pytest.MonkeyPatch, runtime: ResolutionRuntime) -> None:
    """Sweep as if many older namespaces were ahead in the regular empty-index scan."""
    from shared.models.database.lexicalcontrol import LexicalBackendControl
    from shared.services.retrieval.lexical import maintenance
    from shared.services.retrieval.lexical.cleanup import LexicalCleanup

    with Session(runtime.engine) as db, db.begin():
        db.merge(LexicalBackendControl(id=1, backend="opensearch", mode="serving", epoch=1, clusterUuid="cluster"))
    monkeypatch.setattr(LexicalCleanup, "closeEmptyNamespaces", lambda self: 0)
    monkeypatch.setattr(maintenance, "turnOverIndexes", lambda: 0)
    maintenance.sweepLexical()


def test_sweep_closes_the_index_emptied_by_a_build_whose_dispatch_was_lost(
    monkeypatch: pytest.MonkeyPatch, resolutionRuntime: ResolutionRuntime,
) -> None:
    from shared.services.retrieval.lexical import maintenance

    scope, native = resolutionRuntime.addIndex("lost-build-dispatch", state="open", isNativeOpen=True)
    documentId: str = resolutionRuntime.addArchivedDocuments(scope, 1)[0]
    buildId: str = resolutionRuntime.addRetiredBuild(scope, documentId)
    assert maintenance.cleanArchivedDocument.run(documentId) == "completed"
    assert resolutionRuntime.state(scope) == "open"
    _sweepWithoutRegularScan(monkeypatch, resolutionRuntime)
    assert resolutionRuntime.state(scope) == "closed"
    assert resolutionRuntime.node.deletedIdentities == [documentId, buildId]
    assert resolutionRuntime.node.closeRequests == [native.indexName]
    assert resolutionRuntime.node.openRequests == []


def test_sweep_closes_each_index_emptied_by_document_and_attempt_cleanup_once(
    monkeypatch: pytest.MonkeyPatch, resolutionRuntime: ResolutionRuntime,
) -> None:
    first, firstNative = resolutionRuntime.addIndex("sweep-documents", state="open", isNativeOpen=True)
    second, secondNative = resolutionRuntime.addIndex("sweep-attempt", state="open", isNativeOpen=True)
    identities: list[str] = resolutionRuntime.addArchivedDocuments(first, 3)
    documentId: str = resolutionRuntime.addArchivedDocuments(second, 1)[0]
    identities += [documentId, resolutionRuntime.addFailedAttempt(second, documentId)]
    _sweepWithoutRegularScan(monkeypatch, resolutionRuntime)
    assert [resolutionRuntime.state(scope) for scope in (first, second)] == ["closed", "closed"]
    assert sorted(resolutionRuntime.node.deletedIdentities) == sorted(identities)
    assert sorted(resolutionRuntime.node.closeRequests) == sorted([firstNative.indexName, secondNative.indexName])
    assert resolutionRuntime.node.openRequests == []


def test_sweep_keeps_an_index_open_while_a_document_still_awaits_cleanup(
    monkeypatch: pytest.MonkeyPatch, resolutionRuntime: ResolutionRuntime,
) -> None:
    scope, _ = resolutionRuntime.addIndex("sweep-deferred", state="open", isNativeOpen=True)
    deferredId, cleanedId = resolutionRuntime.addArchivedDocuments(scope, 2)
    resolutionRuntime.node.undeletableIdentities = {deferredId}
    _sweepWithoutRegularScan(monkeypatch, resolutionRuntime)
    assert resolutionRuntime.node.deletedIdentities == [cleanedId]
    assert resolutionRuntime.state(scope) == "open"
    assert resolutionRuntime.node.closeRequests == []


def test_empty_close_gives_its_first_request_time_for_a_slow_node(resolutionRuntime: ResolutionRuntime) -> None:
    from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex

    scope, native = resolutionRuntime.addIndex("slow-close", state="open", isNativeOpen=True)
    assert _coordination(resolutionRuntime).closeEmpty(scope=scope, native=cast(OpenSearchLexicalIndex, native))
    assert len(resolutionRuntime.node.closeTimeouts) == 1
    # Production closes normally take up to 1.6 s.
    assert 3.0 < resolutionRuntime.node.closeTimeouts[0] <= 10 / 3


class RacingIndex(FakeIndex):
    """An index that another caller finishes creating right after this caller has read the node."""

    def __init__(self, node: FakeNode, indexName: str, finishCreation: Callable[[], None],
                 *, isInConstantUse: bool = False) -> None:
        super().__init__(node, indexName)
        self.inventoryReads: int = 0
        self._isInConstantUse: bool = isInConstantUse
        self._finishCreation: Callable[[], None] = finishCreation

    def getLifecycleSnapshot(self, *, isExact: bool, **arguments: object) -> Any:
        snapshot: Any = self.node.snapshot()
        if not isExact:
            self.inventoryReads += 1
        if self._isInConstantUse or self.inventoryReads == 1:
            self._finishCreation()
        return snapshot


def _reserveCreation(runtime: ResolutionRuntime, *, isGrep: bool) -> tuple[Any, str, Callable[[], None]]:
    """Record another caller's live creation; the returned function acknowledges it."""
    from shared.models.database.grepnamespace import GrepNamespaceIndex
    from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
    from shared.services.retrieval.lexical.coordination import LexicalCoordination
    from shared.services.retrieval.lexical.grepindex.identity import GrepIdentity
    from shared.services.retrieval.lexical.grepindex.mapping import GrepMapping
    from shared.services.retrieval.lexical.scope import LexicalScope

    scope = LexicalScope(ownerId="admission-user", namespace="admission")
    registry = GrepNamespaceIndex if isGrep else LexicalNamespaceIndex
    indexName: str = (GrepIdentity.buildName("knowhere-test", scope) if isGrep
        else f"knowhere-test-{scope.fingerprint[:48]}")
    identity: dict[str, Any] = dict(id=scope.fingerprint, ownerId=scope.ownerId, namespace=scope.namespace,
        indexName=indexName, state="opening", operationId=str(uuid4()))
    with Session(runtime.engine) as db, db.begin():
        db.add(GrepNamespaceIndex(**identity, clusterUuid="cluster", backendEpoch=1,
            mappingVersion=GrepMapping.VERSION, tokenizerVersion=GrepMapping.TOKENIZER_VERSION,
            compatibilityVersion=GrepMapping.COMPATIBILITY_VERSION) if isGrep
            else LexicalNamespaceIndex(**identity, corpusKind="private"))

    def finishCreation() -> None:
        runtime.node.uuids[indexName] = "uuid"
        runtime.node.openNames.add(indexName)
        runtime.node.startingNames.discard(indexName)
        if isGrep:
            runtime.node.mappingMetadata[indexName] = GrepMapping.buildMetadata()
        with Session(runtime.engine) as db, db.begin():
            row = db.get(registry, scope.fingerprint)
            assert row is not None
            row.state, row.indexUuid, row.operationId = "open", "uuid", None
            row.lastUsedAt = LexicalCoordination.getDatabaseTime(db)

    return scope, indexName, finishCreation


@pytest.mark.parametrize("isGrep", [False, True], ids=["bm25", "grep"])
@pytest.mark.parametrize("isStarting", [False, True], ids=["missing", "primary-starting"])
def test_admission_observes_again_when_the_index_was_created_after_its_snapshot(
    resolutionRuntime: ResolutionRuntime, isGrep: bool, isStarting: bool,
) -> None:
    scope, indexName, finishCreation = _reserveCreation(resolutionRuntime, isGrep=isGrep)
    if isStarting:
        resolutionRuntime.node.uuids[indexName] = "uuid"
        resolutionRuntime.node.openNames.add(indexName)
        resolutionRuntime.node.startingNames.add(indexName)
    native = RacingIndex(resolutionRuntime.node, indexName, finishCreation)
    assert _coordination(resolutionRuntime).ensureIndex(scope=scope, native=native) == ("uuid", 1)
    assert native.inventoryReads == 2


@pytest.mark.parametrize("isGrep", [False, True], ids=["bm25", "grep"])
def test_admission_accepts_a_matching_snapshot_of_an_index_in_constant_use(
    resolutionRuntime: ResolutionRuntime, isGrep: bool,
) -> None:
    scope, indexName, finishCreation = _reserveCreation(resolutionRuntime, isGrep=isGrep)
    # Other callers refresh the row after every node read, so it is always newer.
    native = RacingIndex(resolutionRuntime.node, indexName, finishCreation, isInConstantUse=True)
    assert _coordination(resolutionRuntime).ensureIndex(scope=scope, native=native) == ("uuid", 1)
    assert native.inventoryReads == 1


@pytest.mark.parametrize("isGrep", [False, True], ids=["bm25", "grep"])
def test_admission_rejects_an_index_that_a_current_snapshot_does_not_hold(
    resolutionRuntime: ResolutionRuntime, isGrep: bool,
) -> None:
    from shared.services.retrieval.lexical.error import LexicalIndexError

    scope, indexName, finishCreation = _reserveCreation(resolutionRuntime, isGrep=isGrep)
    finishCreation()
    del resolutionRuntime.node.uuids[indexName]
    resolutionRuntime.node.openNames.discard(indexName)
    native = RacingIndex(resolutionRuntime.node, indexName, lambda: None)
    with pytest.raises(LexicalIndexError, match="requires reconciliation"):
        _coordination(resolutionRuntime).ensureIndex(scope=scope, native=native)
    assert native.inventoryReads == 1


@pytest.mark.parametrize("marker", ["absent", "another", "missing-reservation", "starting"])
def test_bm25_recovery_requires_the_original_reservation_and_a_ready_primary(
    resolutionRuntime: ResolutionRuntime, marker: str,
) -> None:
    from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
    from shared.services.retrieval.lexical.error import LexicalIndexError

    scope, native = resolutionRuntime.addIndex("unconfirmed", state="uncertain", isNativeOpen=True)
    token: str = str(uuid4())
    with Session(resolutionRuntime.engine) as db, db.begin():
        row = db.get(LexicalNamespaceIndex, scope.fingerprint)
        assert row is not None
        row.indexUuid = None
        row.operationId = None if marker == "missing-reservation" else token
    node = resolutionRuntime.node
    if marker != "absent":
        node.mappingMetadata[native.indexName] = {"creationToken": str(uuid4()) if marker == "another" else token}
    if marker == "starting":
        node.startingNames.add(native.indexName)

    coordinator = _coordination(resolutionRuntime)
    with pytest.raises(LexicalIndexError) as error:
        coordinator.ensureIndex(scope=scope, native=native)
    assert error.value.isIndexUnsettled == (marker == "starting")
    with pytest.raises(LexicalIndexError):
        coordinator.resolveUnsettled(scope=scope, native=native)
    assert not node.closeRequests and not node.openRequests
    with Session(resolutionRuntime.engine) as db:
        row = db.get(LexicalNamespaceIndex, scope.fingerprint)
        assert row is not None and row.state == "uncertain" and row.indexUuid is None
        assert row.operationId == (None if marker == "missing-reservation" else token)
    if marker == "starting":
        node.startingNames.clear()
        assert coordinator.ensureIndex(scope=scope, native=native) == ("uuid", 1)


def test_bm25_resolution_ignores_an_inventory_read_before_the_create_timeout(
    resolutionRuntime: ResolutionRuntime,
) -> None:
    import time
    from shared.services.retrieval.lexical.scope import LexicalScope

    scope = LexicalScope(ownerId="admission-user", namespace="timeout")
    indexName: str = f"knowhere-test-{scope.fingerprint[:48]}"
    coordinator = _coordination(resolutionRuntime)
    deadline: float = time.monotonic() + 5
    operation = coordinator._allocate(scope, indexName, coordinator._beginObservation(deadline),
        resolutionRuntime.node.snapshot(), deadline=deadline)
    assert operation.action == "create"

    def loseResponse() -> None:
        coordinator._finish(operation, None, deadline=time.monotonic() + 5)

    native = RacingIndex(resolutionRuntime.node, indexName, loseResponse)
    assert coordinator.resolveUnsettled(scope=scope, native=native) == "pending"
    assert resolutionRuntime.state(scope) == "uncertain"


def test_admission_rejects_a_grep_index_with_another_mapping(resolutionRuntime: ResolutionRuntime) -> None:
    from shared.services.retrieval.lexical.error import LexicalIndexError

    scope, indexName, finishCreation = _reserveCreation(resolutionRuntime, isGrep=True)

    def finishWithAnotherMapping() -> None:
        finishCreation()
        resolutionRuntime.node.mappingMetadata[indexName] = {"version": "another"}

    native = RacingIndex(resolutionRuntime.node, indexName, finishWithAnotherMapping)
    with pytest.raises(LexicalIndexError, match="requires reverification"):
        _coordination(resolutionRuntime).ensureIndex(scope=scope, native=native)
    assert native.inventoryReads == 2
