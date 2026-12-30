"""Short SQL decisions around native operations; no SQL lock spans an RPC."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
import re
import time
from typing import Literal
from uuid import uuid4

from loguru import logger
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from shared.core.config import settings
from shared.models.database.document import Document
from shared.models.database.document_enrichment_publication import DocumentEnrichmentPublication
from shared.models.database.greplease import GrepLease
from shared.models.database.grepbuild import GrepBuildReceipt
from shared.models.database.grepnamespace import GrepNamespaceIndex
from shared.models.database.lexicalcontrol import LexicalBackendControl
from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
from shared.models.database.lexicalbuild import LexicalBuild
from shared.models.database.lexicallease import LexicalLease
from shared.models.database.job import Job
from shared.services.retrieval.corpus_storage import CorpusStorage
from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepindex.identity import GrepIdentity
from shared.services.retrieval.lexical.grepindex.mapping import GrepMapping
from shared.services.retrieval.lexical.maintenance_signals import LexicalMaintenanceSignals
from shared.services.retrieval.lexical.nativestate import NativeLifecycleSnapshot
from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
from shared.services.retrieval.lexical.recency import LexicalRecency
from shared.services.retrieval.lexical.scope import LexicalScope
from shared.services.retrieval.lexical.servingbackend import requireServingBackend
from shared.services.retrieval.lexical.stage_observer import StageObserver


_WAIT_SECONDS: float = 5.0
_OPERATION_EXPIRY: timedelta = timedelta(seconds=15)
_CHARGED_STATES: frozenset[str] = frozenset({"opening", "open", "closing", "uncertain"})
# A close the node did not answer usually still finishes there. The reservation stays
# ``closing`` while it is retried, so no open can interleave and resending is safe.
_CLOSE_ATTEMPTS: int = 3
_CLOSE_RETRY_PAUSE_SECONDS: float = 0.5
# Closing an empty index runs off the request path. A normal close takes up to about
# 1.6 s, so the first of the shared attempts needs more than a third of ``_WAIT_SECONDS``.
# Stays below ``_OPERATION_EXPIRY``, which would mark a live reservation unresolved.
_EMPTY_CLOSE_SECONDS: float = 10.0
# Resolution runs off the request path, so it can wait for a slow close.
_RESOLUTION_SECONDS: float = 30.0

ResolutionOutcome = Literal["closed", "pending", "settled"]
_Registry = LexicalNamespaceIndex | GrepNamespaceIndex


def _getRegistry(indexName: str) -> type[LexicalNamespaceIndex] | type[GrepNamespaceIndex]:
    return GrepNamespaceIndex if GrepIdentity.isGrepName(indexName) else LexicalNamespaceIndex


@dataclass(frozen=True)
class _Capacity:
    occupied: int
    nodeShards: int
    rollbackShards: int
    grepHeadroom: int

    def canOpen(self, indexName: str, inventory: NativeLifecycleSnapshot) -> bool:
        return (self.occupied < settings.KNOWHERE_OPENSEARCH_OPEN_INDEX_LIMIT
                and self.hasShardHeadroom(indexName, inventory))

    def hasShardHeadroom(self, indexName: str, inventory: NativeLifecycleSnapshot) -> bool:
        return self.fitsNodeBudget(additionalShards=inventory.getShardCount(indexName),
                                   isGrep=GrepIdentity.isGrepName(indexName))

    def fitsNodeBudget(self, *, additionalShards: int = 0, isGrep: bool = True) -> bool:
        if isGrep and additionalShards > self.grepHeadroom:
            return False
        # A BM25 open consumes one reserved primary. Extra shards cannot use another namespace's reserve.
        credit: int = 0 if isGrep else min(1, self.rollbackShards, additionalShards)
        required: int = self.nodeShards + additionalShards + self.rollbackShards - credit
        return required + settings.KNOWHERE_OPENSEARCH_RECOVERY_SHARD_RESERVE <= settings.KNOWHERE_OPENSEARCH_NODE_SHARD_LIMIT


@dataclass(frozen=True)
class _Observation:
    startedAt: datetime
    incarnation: str | None
    epoch: int


@dataclass(frozen=True)
class _Operation:
    scope: LexicalScope
    identity: str
    indexName: str
    indexUuid: str | None
    incarnation: str
    clusterUuid: str
    epoch: int
    action: Literal["create", "open", "close"]


class _CapacityWait:
    """A full charged registry requires a slot, not only a same-scope poll."""


_CAPACITY_WAIT: _CapacityWait = _CapacityWait()

# A fenced writer can have one wait_for bulk request in flight. Let it settle
# before the durable cleanup pass, including after a fast local failure.
NATIVE_WRITE_SETTLEMENT = timedelta(seconds=120)


class LexicalCoordination:
    def __init__(self, sessionFactory: sessionmaker[Session]) -> None:
        self.sessions: sessionmaker[Session] = sessionFactory

    @staticmethod
    def lockControl(db: Session, *, isExclusive: bool = False, requiresServing: bool = True) -> LexicalBackendControl:
        control: LexicalBackendControl | None = db.scalars(
            select(LexicalBackendControl)
            .where(LexicalBackendControl.id == 1)
            .with_for_update(read=not isExclusive)
        ).one_or_none()
        if control is None:
            # Only bootstrap needs an INSERT. Concurrent initializers still
            # converge through the unique row before taking its serving gate.
            db.execute(insert(LexicalBackendControl).values(
                id=1, backend=settings.KNOWHERE_LEXICAL_BACKEND, mode="serving", epoch=1,
            ).on_conflict_do_nothing(index_elements=["id"]))
            control = db.scalars(select(LexicalBackendControl).where(
                LexicalBackendControl.id == 1).with_for_update(read=not isExclusive)).one()
        if requiresServing:
            requireServingBackend(backend=control.backend, mode=control.mode,
                expected=settings.KNOWHERE_LEXICAL_BACKEND)
        return control

    @staticmethod
    def getDatabaseTime(db: Session) -> datetime:
        return db.scalars(select(func.clock_timestamp())).one()

    def ensureIndex(
        self, *, scope: LexicalScope, native: OpenSearchLexicalIndex,
        updateWarmIndexRecency: bool = True,
        preserveBaseline: bool = False,
    ) -> tuple[str, int]:
        started: float = time.monotonic()
        try:
            decision = self._admitIndex(
                scope, native, deadline=started + _WAIT_SECONDS,
                updateWarmIndexRecency=updateWarmIndexRecency, preserveBaseline=preserveBaseline,
            )
        except LexicalIndexError as error:
            if error.isAdmissionTimeout:
                self._recordAdmission(native.indexName, started, hasTimedOut=True)
            raise
        self._recordAdmission(native.indexName, started, hasTimedOut=False)
        if isinstance(decision, tuple):
            return decision
        # Opening or creating the admitted index has its own deadline.
        identity: str = self._execute(native, decision, deadline=time.monotonic() + _WAIT_SECONDS)
        LexicalMaintenanceSignals.requestTurnover()
        return identity, decision.epoch

    @staticmethod
    def _recordAdmission(indexName: str, started: float, *, hasTimedOut: bool) -> None:
        elapsed: float = time.monotonic() - started
        StageObserver.add("index_admission_ms", elapsed * 1000)
        # Warn while a successful admission has less than one close retry pause left.
        if not hasTimedOut and elapsed < _WAIT_SECONDS - _CLOSE_RETRY_PAUSE_SECONDS:
            return
        logger.warning(
            "lexical.index.admission role={} outcome={} elapsed_ms={:.0f} budget_ms={:.0f}",
            "grep" if GrepIdentity.isGrepName(indexName) else "bm25",
            "timeout" if hasTimedOut else "admitted", elapsed * 1000, _WAIT_SECONDS * 1000,
        )

    def _admitIndex(
        self, scope: LexicalScope, native: OpenSearchLexicalIndex, *, deadline: float,
        updateWarmIndexRecency: bool, preserveBaseline: bool,
    ) -> _Operation | tuple[str, int]:
        """Return a ready identity or reserve an open/create operation after any evictions."""
        observation: _Observation = self._beginObservation(deadline)
        with self._admissionRead(deadline) as timeout:
            exact: NativeLifecycleSnapshot = native.getLifecycleSnapshot(isExact=True, timeoutSeconds=timeout)
        observed: tuple[str, int] | None = self.observeIndex(scope=scope, indexName=native.indexName,
            observation=observation, exact=exact, deadline=deadline,
            updateWarmIndexRecency=updateWarmIndexRecency)
        if observed is not None:
            return observed
        while True:
            observation = self._beginObservation(deadline)
            with self._admissionRead(deadline) as timeout:
                inventory: NativeLifecycleSnapshot = native.getLifecycleSnapshot(isExact=False, timeoutSeconds=timeout)
            decision: _Operation | tuple[str, int] | LexicalIndexError | _CapacityWait | None = (
                self._allocate(
                    scope, native.indexName, observation, inventory, deadline=deadline,
                    preserveBaseline=preserveBaseline,
                )
            )
            if isinstance(decision, LexicalIndexError):
                raise decision
            if isinstance(decision, tuple):
                return decision
            if decision is None:
                time.sleep(min(0.05, self._remaining(deadline)))
                continue
            if isinstance(decision, _CapacityWait):
                with StageObserver.measure("capacity_wait_ms"):
                    time.sleep(min(0.05, self._remaining(deadline)))
                continue
            if decision.action != "close":
                return decision
            with StageObserver.measure("capacity_wait_ms", intervalName="lru_intervals_utc"):
                self._execute(native, decision, deadline=deadline)

    def observeIndex(self, *, scope: LexicalScope, indexName: str,
                     observation: _Observation, exact: NativeLifecycleSnapshot,
                     deadline: float, updateWarmIndexRecency: bool = True) -> tuple[str, int] | None:
        with self._transaction(deadline) as db:
            control: LexicalBackendControl = self.lockControl(db)
            self._checkObservation(control, observation, exact)
            registry = _getRegistry(indexName)
            index = select(registry).where(registry.id == scope.fingerprint)
            row: _Registry | None = db.scalar(index.with_for_update() if updateWarmIndexRecency else index)
            if (
                row is not None
                and control.nodeIncarnation == exact.getIncarnation()
                and row.state == "open"
                and row.indexName == indexName
                and row.indexUuid is not None
                and row.indexUuid == exact.getIndexUuid(row.indexName)
                and exact.isReady(row.indexName)
            ):
                if isinstance(row, GrepNamespaceIndex):
                    GrepIdentity.requireCurrent(row, clusterUuid=control.clusterUuid, epoch=control.epoch)
                    GrepIdentity.requireMapping(exact, indexName)
                if updateWarmIndexRecency:
                    row.lastUsedAt = self.getDatabaseTime(db)
                else:
                    LexicalRecency.recordAccess(scope.fingerprint, registry=registry)
                return row.indexUuid, control.epoch
        return None

    def trimIdle(self, native: OpenSearchLexicalIndex) -> int:
        """Drive one bounded high-to-low sweep using the same close reservations."""
        high: int = settings.KNOWHERE_OPENSEARCH_IDLE_HIGH_WATERMARK
        low: int = settings.KNOWHERE_OPENSEARCH_IDLE_LOW_WATERMARK
        closed: int = 0
        while closed < high - low:
            deadline: float = time.monotonic() + _WAIT_SECONDS
            observation: _Observation = self._beginObservation(deadline)
            inventory: NativeLifecycleSnapshot = native.getLifecycleSnapshot(
                isExact=False, timeoutSeconds=self._remaining(deadline)
            )
            with self._transaction(deadline) as db:
                control: LexicalBackendControl = self.lockControl(db, isExclusive=True)
                rows: list[_Registry] = self._reconcile(
                    db, control, observation, inventory
                )
                occupied: int = self._measureCapacity(rows, inventory).occupied
                closing: int = sum(row.state == "closing" for row in rows)
                if (closed == 0 and occupied < high) or occupied - closing <= low:
                    break
                operation: _Operation | None = self._reserveVictim(
                    db, control, inventory, rows
                )
            if operation is None:
                break
            while operation is not None:
                self._execute(native, operation, deadline=deadline)
                closed += 1
                if closed == high - low:
                    return closed
                deadline = time.monotonic() + _WAIT_SECONDS
                operation = self._reserveNextIdle(operation, inventory, low=low, deadline=deadline)
        return closed

    def _reserveNextIdle(
        self, previous: _Operation, inventory: NativeLifecycleSnapshot, *, low: int, deadline: float,
    ) -> _Operation | None:
        """Continue a sweep only while registered open indexes alone exceed the low watermark.

        The initial inventory only filters candidates. Recheck current usage and leases
        under the gate, then verify the reserved target directly before closing it.
        Fall back to a fresh inventory if the registry cannot prove another close is due.
        """
        with self._transaction(deadline) as db:
            control: LexicalBackendControl = self.lockControl(db, isExclusive=True)
            if (
                control.epoch != previous.epoch
                or control.clusterUuid != previous.clusterUuid
                or control.nodeIncarnation != previous.incarnation
            ):
                return None
            rows: list[_Registry] = [
                *db.scalars(select(LexicalNamespaceIndex).where(LexicalNamespaceIndex.state == "open")),
                *db.scalars(select(GrepNamespaceIndex).where(GrepNamespaceIndex.state == "open")),
            ]
            if len(rows) <= low:
                return None
            return self._reserveVictim(db, control, inventory, rows)

    def closeEmpty(self, *, scope: LexicalScope, native: OpenSearchLexicalIndex) -> bool:
        """Close an empty, settled scope through the ordinary lifecycle fence.

        Records still awaiting cleanup keep it open, because deleting them would
        reopen it. The cleanup that finishes last closes it.

        The registry and its native UUID survive. A later admission opens the
        same index; an absent previously established index remains a fault.
        """
        closed: bool = self._closeEmptyIndex(scope, native, LexicalNamespaceIndex)
        if scope.corpusKind == "private":
            closed = self._closeEmptyIndex(scope, native, GrepNamespaceIndex) or closed
        return closed

    def _closeEmptyIndex(self, scope: LexicalScope, native: OpenSearchLexicalIndex,
                         registry: type[LexicalNamespaceIndex] | type[GrepNamespaceIndex]) -> bool:
        deadline: float = time.monotonic() + _EMPTY_CLOSE_SECONDS
        with self._transaction(deadline) as db:
            if db.get(registry, scope.fingerprint) is None or not self._canCloseEmpty(db, scope):
                return False
        observation: _Observation = self._beginObservation(deadline)
        inventory: NativeLifecycleSnapshot = native.getLifecycleSnapshot(
            isExact=False, timeoutSeconds=self._remaining(deadline))
        with self._transaction(deadline) as db:
            control: LexicalBackendControl = self.lockControl(db, isExclusive=True)
            rows: list[_Registry] = self._reconcile(db, control, observation, inventory)
            row: _Registry | None = next((item for item in rows if isinstance(item, registry) and item.id == scope.fingerprint), None)
            if row is None or row.state == "closed":
                return False
            if (row.state != "open" or row.indexUuid is None
                or inventory.getIndexUuid(row.indexName) != row.indexUuid or not inventory.isOpen(row.indexName)):
                raise LexicalIndexError("Empty namespace lifecycle identity is unresolved", isRetryable=True)
            if not self._canCloseEmpty(db, scope):
                return False
            operation: _Operation = self._reserve(db, control, scope, row, "close")
        self._execute(native, operation, deadline=deadline)
        return True

    def resolveUnsettled(
        self, *, scope: LexicalScope, native: OpenSearchLexicalIndex
    ) -> ResolutionOutcome:
        """Drive an index whose last lifecycle outcome is unknown to confirmed ``closed``.

        Closed is the one state reachable from every unknown outcome: an index the
        node already closed is recorded as closed, and an open one is closed again
        under a fresh reservation. A later use reopens it through ordinary admission.
        A delayed request from the lost operation can still land afterwards; reads
        then hit the bounded closed-index recovery and the registry check marks a
        mismatch unresolved again, so the next resolution converges.

        A first create has no UUID to close. Wait out the issuer, then finish
        creation with its token so a delayed PUT cannot claim another slot.
        Identity mismatches raise and stay unresolved.
        """
        deadline: float = time.monotonic() + _RESOLUTION_SECONDS
        observation: _Observation = self._beginObservation(deadline)
        inventory: NativeLifecycleSnapshot = native.getLifecycleSnapshot(
            isExact=False, timeoutSeconds=self._remaining(deadline))
        with self._transaction(deadline) as db:
            control: LexicalBackendControl = self.lockControl(db, isExclusive=True)
            rows: list[_Registry] = self._reconcile(db, control, observation, inventory)
            row: _Registry | None = next((item for item in rows if isinstance(item, _getRegistry(native.indexName))
                                          and item.id == scope.fingerprint), None)
            if row is None:
                return "settled"
            if row.state in ("opening", "closing"):
                return "pending"
            if row.state != "uncertain":
                return "settled"
            if row.indexName != native.indexName:
                raise LexicalIndexError("Native namespace name differs from its registry")
            if isinstance(row, GrepNamespaceIndex):
                GrepIdentity.requireCurrent(row, clusterUuid=control.clusterUuid, epoch=control.epoch)
            if row.indexUuid is None:
                if row.lastUsedAt > observation.startedAt:
                    return "pending"
                self._recoverCreation(row, inventory)
            if scope.fingerprint in self._getLeasedScopes(db):
                return "pending"
            if row.indexUuid is None:
                if self.getDatabaseTime(db) - row.lastUsedAt <= _OPERATION_EXPIRY:
                    return "pending"
                operation = self._reserve(db, control, scope, row, "create")
            else:
                if inventory.getIndexUuid(row.indexName) != row.indexUuid:
                    raise LexicalIndexError("Unresolved index identity differs from its registry")
                if inventory.isClosed(row.indexName):
                    row.state = "closed"
                    row.operationId = None
                    row.lastUsedAt = self.getDatabaseTime(db)
                    return "closed"
                if not inventory.isOpen(row.indexName):
                    raise LexicalIndexError("Unresolved index is neither open nor closed")
                operation = self._reserve(db, control, scope, row, "close")
        self._execute(native, operation, deadline=deadline)
        return "closed" if operation.action == "close" else "settled"

    @staticmethod
    def _hasPublishedDocuments(db: Session, scope: LexicalScope) -> bool:
        storage: CorpusStorage = CorpusStorage.resolve_namespace(scope.namespace)
        return db.scalar(select(storage.Document.document_id).where(
            storage.Document.user_id == scope.ownerId, storage.Document.namespace == scope.namespace,
            storage.Document.status == "active", storage.Document.current_job_result_id.is_not(None),
        ).limit(1)) is not None

    @staticmethod
    def _canCloseEmpty(db: Session, scope: LexicalScope) -> bool:
        storage: CorpusStorage = CorpusStorage.resolve_namespace(scope.namespace)
        scopeFilters = (
            storage.Document.user_id == scope.ownerId,
            storage.Document.namespace == scope.namespace,
            storage.Document.status == "active",
        )
        if LexicalCoordination._hasPublishedDocuments(db, scope):
            return False
        if db.scalar(select(Job.job_id).join(storage.Document,
            storage.Document.accepted_job_id == Job.job_id).where(*scopeFilters,
            Job.status.in_(("pending", "running"))).limit(1)) is not None:
            return False
        if db.scalar(select(LexicalBuild.id).where(LexicalBuild.namespaceIndexId == scope.fingerprint,
            (LexicalBuild.state == "writing") | (LexicalBuild.cleanupState == "pending")).limit(1)) is not None:
            return False
        # Only private corpora schedule these cleanups; a demo scope matches no row.
        if db.scalar(select(Document.document_id).where(Document.user_id == scope.ownerId,
            Document.namespace == scope.namespace, Document.status == "archived",
            Document.index_cleanup_after.is_not(None)).limit(1)) is not None:
            return False
        if db.scalar(select(DocumentEnrichmentPublication.id).where(
            DocumentEnrichmentPublication.user_id == scope.ownerId,
            DocumentEnrichmentPublication.namespace == scope.namespace,
            DocumentEnrichmentPublication.state == "failed",
            DocumentEnrichmentPublication.cleanup_after.is_not(None)).limit(1)) is not None:
            return False
        if db.scalar(select(GrepBuildReceipt.id).where(GrepBuildReceipt.namespaceIndexId == scope.fingerprint,
                GrepBuildReceipt.cleanupAfter.is_not(None)).limit(1)) is not None:
            return False
        if db.scalar(select(GrepLease.id).where(GrepLease.namespaceIndexId == scope.fingerprint,
                GrepLease.expiresAt > func.clock_timestamp()).limit(1)) is not None:
            return False
        return db.scalar(select(LexicalLease.id).where(LexicalLease.namespaceIndexId == scope.fingerprint,
            LexicalLease.state != "released").limit(1)) is None

    def _beginObservation(self, deadline: float) -> _Observation:
        with self._transaction(deadline) as db:
            control: LexicalBackendControl = self.lockControl(db)
            return _Observation(
                self.getDatabaseTime(db), control.nodeIncarnation, control.epoch
            )

    @staticmethod
    def _checkObservation(
        control: LexicalBackendControl,
        observation: _Observation,
        inventory: NativeLifecycleSnapshot,
    ) -> None:
        incarnation: str = inventory.getIncarnation()
        if control.clusterUuid not in (None, inventory.cluster_uuid):
            raise LexicalIndexError("Unexpected native cluster identity")
        if control.epoch != observation.epoch or control.nodeIncarnation not in (
            observation.incarnation,
            incarnation,
        ):
            raise LexicalIndexError(
                "Native lifecycle observation was superseded", isRetryable=True
            )

    def _reconcile(
        self,
        db: Session,
        control: LexicalBackendControl,
        observation: _Observation,
        inventory: NativeLifecycleSnapshot,
    ) -> list[_Registry]:
        self._checkObservation(control, observation, inventory)
        incarnation: str = inventory.getIncarnation()
        hasRestarted: bool = control.nodeIncarnation not in (None, incarnation)
        control.clusterUuid = inventory.cluster_uuid
        control.nodeIncarnation = incarnation
        rows: list[_Registry] = [*db.scalars(select(LexicalNamespaceIndex)), *db.scalars(select(GrepNamespaceIndex))]
        now: datetime = self.getDatabaseTime(db)
        for row in rows:
            # An inventory response is not evidence about a later reservation or acknowledgment.
            if row.lastUsedAt > observation.startedAt:
                continue
            identity: str | None = inventory.getIndexUuid(row.indexName)
            isUnresolved: bool = (
                (
                    row.state in ("opening", "closing")
                    and (hasRestarted or now - row.lastUsedAt > _OPERATION_EXPIRY)
                )
                or (
                    row.state == "open"
                    and (
                        row.indexUuid != identity or not inventory.isOpen(row.indexName)
                    )
                )
                or (
                    row.state == "closed"
                    and (
                        row.indexUuid != identity
                        or not inventory.isClosed(row.indexName)
                    )
                )
                or (row.state == "uncreated" and (identity is not None or row.operationId is not None))
            )
            if isUnresolved:
                self._markUncertain(row)
        return rows

    @staticmethod
    def _measureCapacity(rows: Sequence[_Registry], inventory: NativeLifecycleSnapshot,
                         *, planned: Sequence[str] = (), indexPrefix: str | None = None) -> _Capacity:
        prefix: str = indexPrefix or settings.KNOWHERE_OPENSEARCH_INDEX_PREFIX
        managed: tuple[str, str] = (f"{prefix}-", GrepIdentity.buildPrefix(prefix))
        charged: set[str] = {
            row.indexName for row in rows if row.state in _CHARGED_STATES
            or (row.state == "uncreated" and row.operationId is not None)
        }
        # Project the entire restore before computing rollback credits. Existing
        # reservations and open remote indexes still occupy just one slot each.
        charged.update(planned)
        opened: set[str] = {name for name in inventory.metadata.indices if inventory.isOpen(name)}
        charged.update(name for name in opened if name.startswith(managed))
        occupied: set[str] = opened | charged
        limits: dict[str, int] = {
            **settings.KNOWHERE_OPENSEARCH_PEER_INDEX_LIMITS,
            prefix: settings.KNOWHERE_OPENSEARCH_OPEN_INDEX_LIMIT,
        }
        # Each deployment can return to its whole BM25 allowance independently.
        # Credit one existing primary per namespace. Replicas, temporary builds
        # and unrelated consumers remain fully charged to the node.
        reserved: dict[str, int] = limits.copy()
        grepShards: dict[str, int] = dict.fromkeys(limits, 0)
        nodeShards: int = 0
        for name in occupied:
            count: int = inventory.getShardCount(name)
            nodeShards += count
            owner, _, suffix = name.rpartition("-")
            if owner in reserved and reserved[owner] > 0 and re.fullmatch("[0-9a-f]{48}", suffix):
                reserved[owner] -= 1
            elif GrepIdentity.isGrepName(name):
                deployment: str = name.partition("_grep-")[0]
                if deployment in grepShards:
                    grepShards[deployment] += count
        rollback: int = sum(reserved.values())
        # Peer databases cannot see each other's pending opens. Split the entire
        # grep budget, including already open grep shards, into disjoint ranges.
        # Round the same cumulative boundaries in every deployment.
        budget: int = max(0, settings.KNOWHERE_OPENSEARCH_NODE_SHARD_LIMIT
                          - settings.KNOWHERE_OPENSEARCH_RECOVERY_SHARD_RESERVE
                          - nodeShards - rollback + sum(grepShards.values()))
        total: int = sum(limits.values())
        before: int = sum(slots for name, slots in limits.items() if (slots, name) < (limits[prefix], prefix))
        share: int = budget * (before + limits[prefix]) // total - budget * before // total
        return _Capacity(occupied=len(charged), nodeShards=nodeShards, rollbackShards=rollback,
                         grepHeadroom=share - grepShards[prefix])

    @staticmethod
    def _requireLifecycleMapping(inventory: NativeLifecycleSnapshot, indexName: str,
                                 *, creationToken: str | None) -> None:
        if GrepIdentity.isGrepName(indexName):
            GrepIdentity.requireMapping(inventory, indexName, creationToken=creationToken)
        elif creationToken is not None and inventory.getMappingMetadata(indexName).get("creationToken") != creationToken:
            raise LexicalIndexError("BM25 creation identity requires reverification", isRetryable=True)

    @classmethod
    def _recoverCreation(cls, row: _Registry, inventory: NativeLifecycleSnapshot) -> None:
        """Bind a first UUID only when the index proves it belongs to this reservation."""
        if not row.operationId:
            raise LexicalIndexError("Missing index creation reservation", isRetryable=True)
        identity: str | None = inventory.getIndexUuid(row.indexName)
        if identity is None:
            # An absent observation cannot cancel an in-flight PUT. Keep its slot charged.
            return
        cls._requireLifecycleMapping(inventory, row.indexName, creationToken=row.operationId)
        if not inventory.isReady(row.indexName):
            raise LexicalIndexError("Index creation is not ready", isRetryable=True, isIndexUnsettled=True)
        row.indexUuid = identity
        row.state = "open"
        row.operationId = None

    def _allocate(
        self,
        scope: LexicalScope,
        indexName: str,
        observation: _Observation,
        inventory: NativeLifecycleSnapshot,
        *,
        deadline: float,
        preserveBaseline: bool = False,
    ) -> _Operation | tuple[str, int] | LexicalIndexError | _CapacityWait | None:
        with self._transaction(deadline) as db:
            control: LexicalBackendControl = self.lockControl(db, isExclusive=True)
            rows: list[_Registry] = self._reconcile(
                db, control, observation, inventory
            )
            self._remaining(deadline)
            registry = _getRegistry(indexName)
            row: _Registry | None = db.get(registry, scope.fingerprint)
            if row is not None and row.indexName != indexName:
                return LexicalIndexError(
                    "Native namespace name differs from its registry"
                )
            if isinstance(row, GrepNamespaceIndex):
                GrepIdentity.requireCurrent(row, clusterUuid=control.clusterUuid, epoch=control.epoch)
            # As in _reconcile, the inventory is not evidence against a later
            # acknowledgment: another caller may have finished creating or opening
            # the index after it was read. Observe again only on a mismatch, because
            # constant use also keeps the row newer than every observation.
            isInventoryOlder: bool = row is not None and row.lastUsedAt > observation.startedAt
            if row is not None and row.state == "uncertain" and row.indexUuid is None:
                if isInventoryOlder:
                    return None
                self._recoverCreation(row, inventory)
                if row.indexUuid is None:
                    # Retry the same name under its existing reservation, even at capacity.
                    return self._reserve(db, control, scope, row, "create")
            if row is not None and row.state == "open":
                if (
                    row.indexUuid is not None
                    and row.indexUuid == inventory.getIndexUuid(indexName)
                    and inventory.isReady(indexName)
                ):
                    if isinstance(row, GrepNamespaceIndex):
                        GrepIdentity.requireMapping(inventory, indexName)
                    row.lastUsedAt = self.getDatabaseTime(db)
                    return row.indexUuid, control.epoch
                if isInventoryOlder:
                    return None
                return LexicalIndexError(
                    "Native index primary is unavailable", isRetryable=True
                )
            if row is not None and row.state == "uncertain":
                return LexicalIndexError(
                    "Native index operation requires reconciliation", isRetryable=True, isIndexUnsettled=True
                )
            if row is not None and row.state not in ("closed", "uncreated"):
                return None
            if isInventoryOlder:
                return None
            if isinstance(row, GrepNamespaceIndex) and row.state == "closed":
                GrepIdentity.requireMapping(inventory, indexName)
            if inventory.getIndexUuid(indexName) is not None and (
                row is None or row.state == "uncreated"
            ):
                return LexicalIndexError(
                    "Native index has no matching registry ownership"
                )
            capacity: _Capacity = self._measureCapacity(rows, inventory)
            if not capacity.canOpen(indexName, inventory):
                if any(item.state == "closing" for item in rows):
                    return _CAPACITY_WAIT
                # Under shard pressure closing a BM25 index also increases the
                # rollback reserve by one slot. Only a grep close frees headroom.
                mustPreserve: bool = preserveBaseline or (
                    GrepIdentity.isGrepName(indexName) and not capacity.hasShardHeadroom(indexName, inventory))
                return self._reserveVictim(db, control, inventory, rows, preserveBaseline=mustPreserve,
                                           protectedScope=scope.fingerprint) or _CAPACITY_WAIT
            if row is None:
                if registry is GrepNamespaceIndex:
                    row = GrepNamespaceIndex(
                        id=scope.fingerprint, ownerId=scope.ownerId, namespace=scope.namespace,
                        indexName=indexName, state="uncreated", clusterUuid=inventory.cluster_uuid,
                        backendEpoch=control.epoch, mappingVersion=GrepMapping.VERSION,
                        tokenizerVersion=GrepMapping.TOKENIZER_VERSION,
                        compatibilityVersion=GrepMapping.COMPATIBILITY_VERSION,
                        # Documents published before this index existed are not in it. Reads
                        # must fail until the coverage check or the operator's verify passes.
                        incompleteSince=(self.getDatabaseTime(db) if self._hasPublishedDocuments(db, scope) else None),
                    )
                else:
                    row = LexicalNamespaceIndex(
                        id=scope.fingerprint, ownerId=scope.ownerId, namespace=scope.namespace,
                        corpusKind=scope.corpusKind, indexName=indexName, state="uncreated",
                    )
                db.add(row)
            return self._reserve(
                db, control, scope, row, "open" if row.state == "closed" else "create"
            )

    @staticmethod
    def _getLeasedScopes(db: Session) -> set[str]:
        return set(db.scalars(select(LexicalLease.namespaceIndexId).where(
            LexicalLease.state != "released",
            LexicalLease.expiresAt > func.clock_timestamp(),
        ).union(select(GrepLease.namespaceIndexId).where(GrepLease.expiresAt > func.clock_timestamp()))))

    def _reserveVictim(
        self,
        db: Session,
        control: LexicalBackendControl,
        inventory: NativeLifecycleSnapshot,
        rows: Sequence[_Registry],
        *,
        preserveBaseline: bool = False,
        protectedScope: str | None = None,
    ) -> _Operation | None:
        # The exclusive control gate serializes reservations with lease acquisition.
        protected: set[str] = self._getLeasedScopes(db)
        if protectedScope:
            protected.add(protectedScope)
        candidates: list[_Registry] = sorted(
            (row for row in rows if row.state == "open" and row.id not in protected
             and inventory.isOpen(row.indexName) and (not preserveBaseline or isinstance(row, GrepNamespaceIndex))),
            key=lambda row: (row.lastUsedAt, row.indexName),
        )
        for row in candidates:
            if not row.indexUuid or row.indexUuid != inventory.getIndexUuid(
                row.indexName
            ):
                continue
            corpusKind: str = row.corpusKind if isinstance(row, LexicalNamespaceIndex) else "private"
            if corpusKind not in ("private", "demo"):
                self._markUncertain(row)
                continue
            scope: LexicalScope = LexicalScope(
                ownerId=row.ownerId,
                namespace=row.namespace,
                corpusKind="demo" if corpusKind == "demo" else "private",
            )
            if scope.fingerprint != row.id:
                self._markUncertain(row)
                continue
            return self._reserve(db, control, scope, row, "close")
        return None

    def _reserve(
        self,
        db: Session,
        control: LexicalBackendControl,
        scope: LexicalScope,
        row: _Registry,
        action: Literal["create", "open", "close"],
    ) -> _Operation:
        assert control.nodeIncarnation is not None and control.clusterUuid is not None
        # Retransmissions of a first creation own one physical name until its UUID is bound.
        identity: str = row.operationId if action == "create" and row.operationId else str(uuid4())
        row.state = "closing" if action == "close" else "opening"
        row.operationId = identity
        row.lastUsedAt = self.getDatabaseTime(db)
        return _Operation(
            scope,
            identity,
            row.indexName,
            row.indexUuid,
            control.nodeIncarnation,
            control.clusterUuid,
            control.epoch,
            action,
        )

    def _execute(
        self, native: OpenSearchLexicalIndex, operation: _Operation, *, deadline: float
    ) -> str:
        target: OpenSearchLexicalIndex = (native.forGrep(operation.scope)
            if GrepIdentity.isGrepName(operation.indexName) else native.forScope(operation.scope))
        try:
            if target.indexName != operation.indexName:
                raise LexicalIndexError(
                    "Native lifecycle target differs from its registry"
                )
            before: NativeLifecycleSnapshot = target.getLifecycleSnapshot(
                isExact=True, timeoutSeconds=self._remaining(deadline)
            )
            self._checkNativeIdentity(before, operation)
            if before.getIndexUuid(target.indexName) != operation.indexUuid:
                raise LexicalIndexError("Native lifecycle target identity changed")
            after: NativeLifecycleSnapshot
            if operation.action == "close":
                if not before.isOpen(target.indexName):
                    raise LexicalIndexError("Native lifecycle target state changed")
                after = self._closeWithRetry(target, operation, deadline=deadline)
            else:
                if operation.action == "create":
                    target.createIndex(
                        operationId=operation.identity,
                        timeoutSeconds=self._remaining(deadline),
                    )
                else:
                    if not before.isClosed(target.indexName):
                        raise LexicalIndexError("Native lifecycle target state changed")
                    target.setIndexOpen(
                        isOpen=True,
                        operationId=operation.identity,
                        timeoutSeconds=self._remaining(deadline),
                    )
                after = target.getLifecycleSnapshot(
                    isExact=True, timeoutSeconds=self._remaining(deadline)
                )
                self._checkNativeIdentity(after, operation)
                self._requireLifecycleMapping(after, operation.indexName,
                    creationToken=operation.identity if operation.action == "create" else None)
            identity: str | None = after.getIndexUuid(target.indexName)
            if (
                not identity
                or operation.indexUuid not in (None, identity)
                or not (
                    after.isClosed(target.indexName)
                    if operation.action == "close"
                    else after.isReady(target.indexName)
                )
            ):
                raise LexicalIndexError(
                    "Native lifecycle completion could not be verified"
                )
            self._finish(operation, identity, deadline=deadline)
            return identity
        except Exception as error:
            isTimeout: bool = isinstance(error, TimeoutError) or (
                isinstance(error, LexicalIndexError) and error.isTimeout
            )
            try:
                self._finish(operation, None, deadline=deadline)
            except Exception as settlementError:
                raise LexicalIndexError(
                    "Native lifecycle settlement requires reconciliation",
                    isRetryable=True, hasUnknownOutcome=True, isTimeout=isTimeout,
                ) from settlementError
            raise LexicalIndexError(
                "Native index operation requires reconciliation",
                isRetryable=True,
                hasUnknownOutcome=True,
                isTimeout=isTimeout,
            ) from error
        finally:
            target.close()

    def _closeWithRetry(
        self, target: OpenSearchLexicalIndex, operation: _Operation, *, deadline: float
    ) -> NativeLifecycleSnapshot:
        """Send close until the index reads closed, at most ``_CLOSE_ATTEMPTS`` times.

        Verify an acknowledged close immediately. Only pause before a retry,
        since an unanswered or unconfirmed close can still finish on the node.
        """
        for attempt in range(1, _CLOSE_ATTEMPTS + 1):
            if attempt > 1:
                time.sleep(min(_CLOSE_RETRY_PAUSE_SECONDS, self._remaining(deadline)))
                snapshot: NativeLifecycleSnapshot = self._readCloseState(target, operation, deadline=deadline)
                if snapshot.isClosed(target.indexName):
                    return snapshot
                if not snapshot.isOpen(target.indexName):
                    raise LexicalIndexError("Native lifecycle target state changed")
            try:
                # Share what is left between the remaining attempts, so one slow
                # answer cannot spend the budget a re-read would need.
                target.setIndexOpen(
                    isOpen=False,
                    operationId=operation.identity,
                    timeoutSeconds=self._remaining(deadline) / (_CLOSE_ATTEMPTS - attempt + 1),
                )
            except LexicalIndexError as error:
                if not (error.isRetryable or error.hasUnknownOutcome) or attempt == _CLOSE_ATTEMPTS:
                    raise
                logger.warning(
                    "Native index close unanswered; retrying: registry_id={}, operation_id={}, attempt={}, error={}",
                    operation.scope.fingerprint, operation.identity, attempt, error,
                )
            else:
                closed: NativeLifecycleSnapshot = self._readCloseState(target, operation, deadline=deadline)
                if closed.isClosed(target.indexName):
                    return closed
        raise LexicalIndexError("Native index closure could not be verified")

    def _readCloseState(
        self, target: OpenSearchLexicalIndex, operation: _Operation, *, deadline: float,
    ) -> NativeLifecycleSnapshot:
        snapshot: NativeLifecycleSnapshot = target.getLifecycleSnapshot(
            isExact=True, timeoutSeconds=self._remaining(deadline)
        )
        self._checkNativeIdentity(snapshot, operation)
        if snapshot.getIndexUuid(target.indexName) != operation.indexUuid:
            raise LexicalIndexError("Native lifecycle target identity changed")
        return snapshot

    @staticmethod
    def _checkNativeIdentity(
        inventory: NativeLifecycleSnapshot, operation: _Operation
    ) -> None:
        if (
            inventory.cluster_uuid != operation.clusterUuid
            or inventory.getIncarnation() != operation.incarnation
        ):
            raise LexicalIndexError(
                "Native node restarted during index lifecycle operation"
            )

    def _finish(
        self, operation: _Operation, identity: str | None, *, deadline: float
    ) -> None:
        # A short settlement attempt may still journal uncertainty after a native timeout.
        # If the SQL gate is locked, the pending reservation remains charged.
        with self._transaction(max(deadline, time.monotonic() + 0.1)) as db:
            control: LexicalBackendControl = self.lockControl(db, isExclusive=True)
            registry = _getRegistry(operation.indexName)
            row: _Registry = db.scalars(
                select(registry)
                .where(registry.id == operation.scope.fingerprint)
                .with_for_update()
            ).one()
            expected: str = "closing" if operation.action == "close" else "opening"
            if row.operationId != operation.identity or row.state != expected:
                if identity is not None:
                    raise LexicalIndexError(
                        "Native lifecycle operation lost its reservation"
                    )
                return
            if (
                identity is None
                or control.epoch != operation.epoch
                or control.nodeIncarnation != operation.incarnation
            ):
                # An inventory read during creation cannot prove the index was
                # absent after the timeout. Keep the reservation until a fresh read.
                if operation.action == "create":
                    row.lastUsedAt = self.getDatabaseTime(db)
                self._markUncertain(row)
                if identity is None:
                    return
            else:
                row.state = "closed" if operation.action == "close" else "open"
                row.indexUuid = identity
                row.operationId = None
                row.lastUsedAt = self.getDatabaseTime(db)
                return
        raise LexicalIndexError(
            "Native lifecycle operation crossed a node or epoch change"
        )

    @staticmethod
    def _markUncertain(row: _Registry) -> None:
        # A warning, not an alert: committing this state dispatches automatic
        # resolution, and only a resolution that keeps failing raises the alert.
        logger.warning(
            "Native index lifecycle unresolved: registry_id={}, state={}, operation_id={}",
            row.id,
            row.state,
            row.operationId,
        )
        row.state = "uncertain"

    @contextmanager
    def _transaction(self, deadline: float) -> Iterator[Session]:
        try:
            with self.sessions.begin() as db:
                timeout: str = f"{max(1, int(self._remaining(deadline) * 1000))}ms"
                db.execute(
                    select(
                        func.set_config("lock_timeout", timeout, True),
                        func.set_config("statement_timeout", timeout, True),
                    )
                )
                yield db
        except DBAPIError as error:
            if getattr(error.orig, "pgcode", None) in ("55P03", "57014"):
                raise LexicalIndexError.createAdmissionTimeout() from error
            raise

    @contextmanager
    def _admissionRead(self, deadline: float) -> Iterator[float]:
        # The last poll can exhaust the budget inside the HTTP client. Restrict
        # this classification to observations, since a timed-out write may have succeeded.
        try:
            yield self._remaining(deadline)
        except LexicalIndexError as error:
            if error.isTransportTimeout and time.monotonic() >= deadline:
                raise LexicalIndexError.createAdmissionTimeout() from error
            raise

    @staticmethod
    def _remaining(deadline: float) -> float:
        remaining: float = deadline - time.monotonic()
        if remaining <= 0:
            raise LexicalIndexError.createAdmissionTimeout()
        return remaining
