"""Lease a private grep index without holding an SQL transaction across native I/O.

Public searches take no lease (see ``readpoint``). A lease keeps the index open and
fences the commits of work that changes or verifies it.
"""

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from typing import Generic, Literal, TypeVar
from uuid import uuid4

from loguru import logger
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session, sessionmaker

from shared.core.config import settings
from shared.models.database.greplease import GrepLease
from shared.models.database.grepnamespace import GrepNamespaceIndex
from shared.models.database.lexicalcontrol import LexicalBackendControl
from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
from shared.services.retrieval.corpus_storage import CorpusStorage
from shared.services.retrieval.lexical.asynccoordination import AsyncLexicalCoordination
from shared.services.retrieval.lexical.asyncdatabase import AsyncLexicalDatabase
from shared.services.retrieval.lexical.asyncnative import AsyncOpenSearchLexicalIndex
from shared.services.retrieval.lexical.coordination import LexicalCoordination
from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepindex.identity import GrepIdentity
from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
from shared.services.retrieval.lexical.scope import LexicalScope

_Native = TypeVar("_Native", bound=OpenSearchLexicalIndex | AsyncOpenSearchLexicalIndex, covariant=True)
_Kind = Literal["verify", "write", "cleanup", "backfill", "transition"]
_LEASE_DURATION: timedelta = timedelta(minutes=5)


@dataclass(frozen=True)
class GrepIndexLease(Generic[_Native]):
    id: str
    namespaceIndexId: str
    native: _Native
    indexUuid: str
    clusterUuid: str
    epoch: int
    kind: _Kind
    acquiredAt: datetime


class GrepLifecycle:
    def __init__(self, database: sessionmaker[Session] | AsyncLexicalDatabase) -> None:
        self._database: AsyncLexicalDatabase | None = database if isinstance(database, AsyncLexicalDatabase) else None
        self._sessions: sessionmaker[Session] = database.sessions if isinstance(database, AsyncLexicalDatabase) else database

    @staticmethod
    def _lockControl(db: Session, kind: _Kind) -> LexicalBackendControl:
        if kind != "transition":
            return LexicalCoordination.lockControl(db)
        control = LexicalCoordination.lockControl(db, requiresServing=False)
        if control.mode != "gated" or control.backend != "postgresql":
            raise LexicalIndexError("Grep transition lost its PostgreSQL publication barrier")
        return control

    def _checkScope(self, scope: LexicalScope, kind: _Kind) -> None:
        if kind == "transition":
            raise LexicalIndexError("Gated backfill requires the transition coordinator")
        if scope.corpusKind != "private" or not CorpusStorage.resolve_namespace(scope.namespace).usesAdditivePublication():
            raise LexicalIndexError("Grep indexes require a private OpenSearch namespace")
        with self._sessions.begin() as db:
            control: LexicalBackendControl = LexicalCoordination.lockControl(db)
            baseline: LexicalNamespaceIndex | None = db.get(LexicalNamespaceIndex, scope.fingerprint)
            if (control.backend != "opensearch" or baseline is None or not baseline.indexUuid
                    or baseline.ownerId != scope.ownerId or baseline.namespace != scope.namespace
                    or baseline.corpusKind != "private"):
                raise LexicalIndexError("Grep has no matching BM25 registry", isRetryable=True)
            if kind in ("verify", "cleanup"):
                row: GrepNamespaceIndex | None = db.get(GrepNamespaceIndex, scope.fingerprint)
                if row is None or not row.indexUuid:
                    raise LexicalIndexError("No verified grep index is available", isRetryable=True)

    @contextmanager
    def acquire(self, *, scope: LexicalScope, native: OpenSearchLexicalIndex,
                kind: _Kind,
                operator: LexicalCoordination | None = None) -> Iterator[GrepIndexLease[OpenSearchLexicalIndex]]:
        if operator is None:
            self._checkScope(scope, kind)
        elif kind != "transition" or scope.corpusKind != "private":
            raise LexicalIndexError("Operator admission requires a private grep transition")
        target: OpenSearchLexicalIndex = native.forGrep(scope)
        try:
            coordinator = operator or LexicalCoordination(self._sessions)
            identity, epoch = coordinator.ensureIndex(
                scope=scope, native=target, preserveBaseline=kind in ("backfill", "transition"),
                updateWarmIndexRecency=kind != "verify")
            lease: GrepIndexLease[OpenSearchLexicalIndex] = self._reserve(scope, kind, target, identity, epoch)
            try:
                yield lease
            finally:
                try:
                    self._release(lease.id)
                except Exception as error:
                    self._reportReleaseFailure(lease, error)
        finally:
            target.close()

    @asynccontextmanager
    async def acquireAsync(self, *, scope: LexicalScope, kind: _Kind,
                           native: AsyncOpenSearchLexicalIndex | None = None) -> AsyncIterator[GrepIndexLease[AsyncOpenSearchLexicalIndex]]:
        database: AsyncLexicalDatabase | None = self._database
        if database is None:
            raise TypeError("Async grep admission requires AsyncLexicalDatabase")
        await database.run(partial(self._checkScope, scope, kind))
        baseline: AsyncOpenSearchLexicalIndex = native or AsyncOpenSearchLexicalIndex(
            endpoint=settings.KNOWHERE_OPENSEARCH_URL, scope=scope,
            indexPrefix=settings.KNOWHERE_OPENSEARCH_INDEX_PREFIX,
            maximumBulkBytes=settings.KNOWHERE_OPENSEARCH_BULK_MAXIMUM_BYTES)
        target: AsyncOpenSearchLexicalIndex = baseline.forGrep(scope)
        try:
            identity, epoch = await AsyncLexicalCoordination(database).ensureIndex(
                scope=scope, native=target, updateWarmIndexRecency=kind != "verify")
            lease: GrepIndexLease[AsyncOpenSearchLexicalIndex] = await database.run(
                partial(self._reserve, scope, kind, target, identity, epoch))
            try:
                yield lease
            finally:
                try:
                    await database.run(partial(self._release, lease.id))
                except Exception as error:
                    self._reportReleaseFailure(lease, error)
        finally:
            target.close()
            if native is None:
                baseline.close()

    def _reserve(self, scope: LexicalScope, kind: _Kind, target: _Native,
                 identity: str, epoch: int) -> GrepIndexLease[_Native]:
        with self._sessions.begin() as db:
            control: LexicalBackendControl = self._lockControl(db, kind)
            row: GrepNamespaceIndex | None = db.get(GrepNamespaceIndex, scope.fingerprint)
            if (row is None or row.state != "open" or row.indexName != target.indexName
                    or row.ownerId != scope.ownerId or row.namespace != scope.namespace
                    or row.indexUuid != identity or control.epoch != epoch):
                raise LexicalIndexError("Grep admission lost its physical identity", isRetryable=True)
            GrepIdentity.requireCurrent(row, clusterUuid=control.clusterUuid, epoch=epoch)
            now: datetime = LexicalCoordination.getDatabaseTime(db)
            db.execute(delete(GrepLease).where(GrepLease.namespaceIndexId == row.id, GrepLease.expiresAt <= now))
            leaseId: str = str(uuid4())
            db.add(GrepLease(id=leaseId, namespaceIndexId=row.id, kind=kind,
                             backendEpoch=epoch, expiresAt=now + _LEASE_DURATION))
            return GrepIndexLease(leaseId, row.id, target, identity, row.clusterUuid, epoch, kind, now)

    def _release(self, leaseId: str) -> None:
        with self._sessions.begin() as db:
            db.execute(delete(GrepLease).where(GrepLease.id == leaseId))

    @staticmethod
    def _reportReleaseFailure(lease: GrepIndexLease[_Native], error: Exception) -> None:
        # The caller may already have committed. Expiration bounds protection
        # even when the database is unavailable during release.
        logger.warning("Grep lease release deferred to expiry: registry_id={}, kind={}, error_type={}",
                       lease.namespaceIndexId, lease.kind, type(error).__name__)

    @staticmethod
    def requireLease(db: Session, lease: GrepIndexLease[_Native]) -> None:
        """Fence a commit against expired ownership, replacement, and backend changes."""
        control: LexicalBackendControl = GrepLifecycle._lockControl(db, lease.kind)
        row: GrepNamespaceIndex | None = db.scalar(
            select(GrepNamespaceIndex).join(GrepLease).where(
                GrepLease.id == lease.id, GrepLease.backendEpoch == lease.epoch,
                GrepLease.kind == lease.kind, GrepLease.expiresAt > func.clock_timestamp(),
                GrepNamespaceIndex.id == lease.namespaceIndexId, GrepNamespaceIndex.state == "open",
                GrepNamespaceIndex.indexUuid == lease.indexUuid,
                GrepNamespaceIndex.indexName == lease.native.indexName,
            ).with_for_update(read=True, of=GrepLease))
        if row is None or control.clusterUuid != lease.clusterUuid or control.epoch != lease.epoch:
            raise LexicalIndexError("Grep lease expired or lost ownership", isRetryable=True)
        GrepIdentity.requireCurrent(row, clusterUuid=control.clusterUuid, epoch=control.epoch)
