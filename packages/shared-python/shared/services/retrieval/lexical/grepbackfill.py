"""One operator-owned pass over private legacy publications and their grep receipts.

Only prebuild skips unchanged documents. Both frozen modes read every build back.
Handover may repair changed documents, whereas verify accepts no changes.
"""

from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from math import isfinite
import time
from uuid import UUID

from loguru import logger
from sqlalchemy import delete, func, or_, select, text, update
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, noload, sessionmaker
from sqlalchemy.sql.selectable import Exists

from shared.core.config import settings
from shared.core.database_sync import get_sync_engine
from shared.models.database.document import Document
from shared.models.database.document_enrichment_publication import DocumentEnrichmentPublication
from shared.models.database.grepbuild import GrepBuildReceipt
from shared.models.database.grepcheckpoint import GrepReleaseCheckpoint
from shared.models.database.greplease import GrepLease
from shared.models.database.grepnamespace import GrepNamespaceIndex
from shared.models.database.job_result import JobResult
from shared.models.database.lexicalbuild import LexicalBuild
from shared.models.database.lexicalcontrol import LexicalBackendControl
from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
from shared.services.retrieval.corpus_storage import DEMO_NAMESPACE, DEMO_OWNER, CorpusStorage
from shared.services.retrieval.lexical.additivepublication import AdditivePublication
from shared.services.retrieval.lexical.coordination import LexicalCoordination
from shared.services.retrieval.lexical.enrichments import Enrichments
from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepindex.bm25digest import Bm25Digest
from shared.services.retrieval.lexical.grepindex.bm25verification import verifyBm25Build
from shared.services.retrieval.lexical.grepindex.lifecycle import GrepIndexLease, GrepLifecycle
from shared.services.retrieval.lexical.grepindex.mismatch import BuildMismatch
from shared.services.retrieval.lexical.grepstaging import GrepStaging
from shared.services.retrieval.lexical.grepindex.writer import GrepWriter
from shared.services.retrieval.lexical.grepinput import GrepSource
from shared.services.retrieval.lexical.grepinventory import GrepDocumentState, GrepInventory, GrepInventoryDocument
from shared.services.retrieval.lexical.grepcandidate import GrepCandidate
from shared.services.retrieval.lexical.greppublication import GrepPublication
from shared.services.retrieval.lexical.input import LexicalInput
from shared.services.retrieval.lexical.input_retention import LexicalInputRetention
from shared.services.retrieval.lexical.legacypages import rebuildHistoricalPages
from shared.services.retrieval.lexical.nativestate import NativeLifecycleSnapshot
from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
from shared.services.retrieval.lexical.resolution import LexicalIndexResolution
from shared.services.retrieval.lexical.scope import LexicalScope
from shared.services.retrieval.lexical.storage import LexicalInputStorage
from shared.services.retrieval.lexical.turnover import turnOverIndexes
from shared.services.retrieval.lexical.unit import LexicalUnit
from shared.services.retrieval.publication_models import DocumentPublicationScope

_OPERATOR_LOCK: int = int.from_bytes(b"grep-682", "big")
_OPERATOR_PREFIX: str = "bf:"
_MODES: tuple[str, ...] = ("prebuild", "reconcile", "verify", "handover")
_FROZEN_MODES: tuple[str, ...] = ("verify", "handover")
# The default sync pool has ten slots. Reserve one for the operator and one for the journal.
_MAX_HANDOVER_WORKERS: int = 8
_UPKEEP_SECONDS: float = 60
# One stalled request can cost two attempts: the lost answer, then its late effect.
_DOCUMENT_ATTEMPTS: int = 5
# Multiplied by the attempt, so a request the node still holds can land before the index is settled.
_RETRY_SECONDS: float = 5


@dataclass(frozen=True)
class _LegacyPublication:
    scope: LexicalScope
    document: DocumentPublicationScope
    indexUuid: str
    baselineId: str
    inputKey: str
    checksum: str
    compiler: str
    counts: dict[str, int]

    @classmethod
    def capture(cls, db: Session, documentId: str, *, lock: bool,
                shadowBuildId: str | None = None) -> "_LegacyPublication | None":
        document: Document | None = db.get(Document, documentId, with_for_update=lock)
        if document is None or document.status != "active":
            return None
        if document.user_id == DEMO_OWNER or CorpusStorage.resolve_namespace(document.namespace).is_demo:
            raise LexicalIndexError("A private grep binding points into the Demo Catalog")
        revision: str | None = document.current_job_result_id
        # The PostgreSQL document pointer must not move until final activation.
        baseline: str | None = shadowBuildId if shadowBuildId is not None else document.current_indexing_build_id
        if not revision and not baseline:
            return None
        if not revision or not baseline:
            raise LexicalIndexError("Incomplete current legacy publication")
        scope: LexicalScope = LexicalScope(ownerId=document.user_id, namespace=document.namespace)
        registry: LexicalNamespaceIndex | None = db.get(LexicalNamespaceIndex, scope.fingerprint)
        build: LexicalBuild | None = db.get(LexicalBuild, baseline, with_for_update=lock)
        if (registry is None or not registry.indexUuid or registry.corpusKind != "private"
                or registry.ownerId != scope.ownerId or registry.namespace != scope.namespace
                or registry.indexName != f"{settings.KNOWHERE_OPENSEARCH_INDEX_PREFIX}-{scope.fingerprint[:48]}"
                or build is None or build.state != "published" or build.revisionId != revision
                or build.documentId != documentId or build.namespaceIndexId != scope.fingerprint):
            raise LexicalIndexError("Missing or ambiguous published BM25 binding")
        result: JobResult | None = db.get(JobResult, revision, options=[noload("*")], with_for_update=lock)
        if (result is None or result.document_id != documentId or result.demo_document_id is not None
                or not result.indexing_input_key or not result.indexing_input_checksum
                or not result.indexing_input_compiler):
            raise LexicalIndexError("Published baseline has no retained input")
        LexicalInputRetention.assertRetained(db, result, lock=lock)
        counts: dict[str, int] = {baseline: build.unitCount}
        publication = DocumentEnrichmentPublication
        attempts = select(publication).where(
            publication.document_id == documentId, publication.job_result_id == revision,
            publication.state == "published",
        ).order_by(publication.id)
        for attempt in db.scalars(attempts.with_for_update() if lock else attempts):
            if (attempt.user_id != scope.ownerId or attempt.namespace != scope.namespace
                    or attempt.index_uuid != registry.indexUuid
                    or attempt.expected_index_count is None or attempt.id in counts):
                raise LexicalIndexError("Ambiguous published enrichment binding")
            counts[attempt.id] = attempt.expected_index_count
        return cls(scope, DocumentPublicationScope(scope.ownerId, scope.namespace, documentId,
                                                   revision, document.source_file_name),
                   registry.indexUuid, baseline, result.indexing_input_key,
                   result.indexing_input_checksum, result.indexing_input_compiler, counts)

    def readInputs(
        self, sessions: sessionmaker[Session], *, allowHistoricalParents: bool = False,
    ) -> dict[str, tuple[LexicalUnit, ...]]:
        retained: LexicalInput = LexicalInputStorage().load(key=self.inputKey, checksum=self.checksum)
        if retained.compilerFingerprint != self.compiler:
            raise LexicalIndexError("Unexpected retained BM25 compiler")
        inputs: dict[str, tuple[LexicalUnit, ...]] = {
            self.baselineId: retained.units,
            **dict(AdditivePublication.preparePublishedInputs(sessions, scope=self.document)),
        }
        if (inputs.keys() != self.counts.keys()
                or any(unit.documentId != self.document.document_id
                       or unit.revisionId != self.document.job_result_id
                       for units in inputs.values() for unit in units)):
            raise LexicalIndexError("BM25 inputs differ from the published inventory", isRetryable=True)
        for key, units in inputs.items():
            if len(units) == self.counts[key]:
                continue
            # Only the online path verifies historical units against the native build.
            # A gated PostgreSQL transition has no such verification.
            if not allowHistoricalParents or key == self.baselineId or len(units) > self.counts[key]:
                raise LexicalIndexError("BM25 inputs differ from the published inventory", isRetryable=True)
        return inputs

    def verifyInputs(
        self, sessions: sessionmaker[Session], native: OpenSearchLexicalIndex,
        inputs: dict[str, tuple[LexicalUnit, ...]], previous: dict[str, GrepBuildReceipt],
    ) -> None:
        mismatched: set[str] = set()
        for key, units in inputs.items():
            if len(units) != self.counts[key]:
                mismatched.add(key)
                continue
            try:
                verifyBm25Build(native, buildId=key, units=units)
            except BuildMismatch:
                if key == self.baselineId:
                    raise
                mismatched.add(key)
        if not mismatched:
            return

        # Read only failed attempts in bounded batches. The receipt must hash
        # exactly the complete build that passed native verification.
        for key, body in Enrichments(self.document).readPublished(
            sessions, attemptIds=frozenset(mismatched), excluding=frozenset(),
        ):
            historical: tuple[LexicalUnit, ...] = rebuildHistoricalPages(body, inputs[key])
            if len(historical) != self.counts[key]:
                raise BuildMismatch("Historical BM25 count differs from the published inventory", isRetryable=True)
            receipt: GrepBuildReceipt | None = previous.get(key)
            if receipt is not None and receipt.bm25Hash != Bm25Digest.hashUnits(historical):
                raise BuildMismatch("Historical BM25 inputs conflict with the verified receipt", isRetryable=True)
            verifyBm25Build(native, buildId=key, units=historical)
            inputs[key] = historical
            mismatched.remove(key)
        if mismatched:
            raise BuildMismatch("Missing historical BM25 inputs", isRetryable=True)


class GrepBackfill:
    """Only a verified, still-current document advances the durable cursor."""

    def __init__(self, engine: Engine | None = None) -> None:
        self._engine: Engine = engine or get_sync_engine()
        self.sessions: sessionmaker[Session] = sessionmaker(self._engine, expire_on_commit=False)

    @contextmanager
    def _claimOperator(self) -> Iterator[None]:
        # This session lock serializes operator commands only. End the SQL
        # transaction before the first native request, never locking a namespace.
        url = self._engine.url
        hosts: tuple[str, ...] = (url.host or "", *url.normalized_query.get("host", ()))
        if any(host.strip().lower().split(".")[0].split(":")[0].endswith("-pooler")
               for group in hosts for host in group.split(",")):
            raise LexicalIndexError("Grep backfill requires a direct PostgreSQL connection")
        with self._engine.connect() as connection:
            if not connection.scalar(select(func.pg_try_advisory_lock(_OPERATOR_LOCK))):
                raise LexicalIndexError("Another grep inventory command is running", isRetryable=True)
            connection.commit()
            try:
                yield
            finally:
                released: bool | None = connection.scalar(select(func.pg_advisory_unlock(_OPERATOR_LOCK)))
                connection.commit()
                if not released:
                    raise LexicalIndexError("Grep backfill lost its operator lock")

    def run(self, *, releaseId: str, mode: str, limit: int | None = None,
            intervalSeconds: float = 0.1, handoverWorkers: int = 1) -> GrepReleaseCheckpoint:
        if (not releaseId.strip() or len(releaseId) > 36 or mode not in _MODES
                or not isfinite(intervalSeconds) or intervalSeconds < 0 or (limit is not None and limit <= 0)
                or (mode in _FROZEN_MODES and limit is not None)):
            raise ValueError("Invalid grep release ID, mode or command bounds")
        if not 1 <= handoverWorkers <= _MAX_HANDOVER_WORKERS or (
            handoverWorkers > 1 and (mode != "handover" or intervalSeconds != 0)
        ):
            raise ValueError("Parallel checks require handover, zero delay and at most eight workers")
        with self._claimOperator(), ThreadPoolExecutor(max_workers=handoverWorkers) as workers:
            journal: GrepReleaseCheckpoint = self._beginPass(releaseId, mode)
            with self.sessions.begin() as db:
                db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
                frozen: GrepInventory | None = GrepInventory.read(db) if mode in _FROZEN_MODES else None
                checked: frozenset[str] = (
                    frozen.getCheckedIds(db) if frozen is not None and mode == "handover" else frozenset()
                )
                documents: tuple[GrepInventoryDocument, ...] = self._listDocuments(db, journal)
                openLibraries: frozenset[tuple[str, str]] = (
                    self._listOpenLibraries(db) if handoverWorkers > 1 else frozenset()
                )
                if openLibraries and all(document.documentId in checked for document in documents):
                    # Read open pairs before opening idle ones can evict them. Preserve
                    # the original order whenever the pass might publish a repair.
                    documents = tuple(sorted(
                        documents, key=lambda item: (item.ownerId, item.namespace) not in openLibraries,
                    ))
            if mode == "handover":
                self._requireNativeIndexes()
            library: tuple[str, str] | None = None
            pending: dict[str, Future[bool]] = {}
            for i, document in enumerate(documents):
                if limit is not None and i >= limit:
                    return journal
                if i and intervalSeconds:
                    time.sleep(intervalSeconds)
                startsLibrary: bool = (document.ownerId, document.namespace) != library
                if startsLibrary:
                    library = document.ownerId, document.namespace
                    self._maintainIndexes()
                try:
                    # Let the first document reopen a cold pair on its own. The
                    # scheduling hint never replaces per-document admission.
                    needsOpen: bool = startsLibrary and library not in openLibraries
                    canCheckAhead: bool = handoverWorkers > 1 and not needsOpen and document.documentId in checked
                    if canCheckAhead and not any(task.done() and task.exception() for task in pending.values()):
                        # Pending checks are a contiguous prefix of this library. Refill
                        # freed slots without crossing a repair or a namespace boundary.
                        for candidate in documents[i + len(pending):i + handoverWorkers]:
                            if (candidate.documentId not in checked
                                    or (candidate.ownerId, candidate.namespace) != library):
                                break
                            pending[candidate.documentId] = workers.submit(
                                self._processDocument, candidate.documentId, frozen=frozen, verifyOnly=True,
                            )
                    # Only this thread advances the cursor. The executor drains before
                    # the operator lock is released, including on a failed check.
                    check: Future[bool] | None = pending.pop(document.documentId, None)
                    changed: bool = check.result() if check is not None else self._processDocument(
                        document.documentId, frozen=frozen, verifyOnly=mode == "verify" or document.documentId in checked,
                    )
                except Exception as error:
                    journal.failedDocumentId = document.documentId
                    journal.errorType = type(error).__name__[:128]
                    self._save(journal)
                    raise
                journal.cursor = document.documentId
                journal.checkedCount += 1
                journal.writtenCount += int(changed)
                journal.failedDocumentId = journal.errorType = None
                self._save(journal)
            if frozen is not None:
                self._completeFrozen(journal, frozen)
            else:
                journal.state = f"{mode}-complete"
                self._save(journal)
            return journal

    def _processDocument(self, documentId: str, *, frozen: GrepInventory | None, verifyOnly: bool) -> bool:
        """Repeat a document after an admission timeout or an unresolved index operation.

        A changed source or a content difference stops the pass, although those
        errors are retryable too: under a freeze they mean the result is invalid.
        """
        attempt: int = 1
        while True:
            try:
                return self._reconcile(documentId, frozen=frozen, verifyOnly=verifyOnly)
            except LexicalIndexError as error:
                canRepeat: bool = error.hasUnknownOutcome or error.isIndexUnsettled or error.isAdmissionTimeout
                if attempt == _DOCUMENT_ATTEMPTS or not canRepeat:
                    raise
                logger.warning("Grep backfill repeats a document: document_id={} attempt={} error={}",
                               documentId, attempt, str(error)[:200])
            time.sleep(_RETRY_SECONDS * attempt)
            attempt += 1
            if not verifyOnly:
                with self.sessions.begin() as db:
                    self._fenceInterruptedBuilds(db)
            self._maintainIndexes()

    @staticmethod
    def _fenceInterruptedBuilds(db: Session) -> None:
        # Only this command can own a backfill lease under the operator lock.
        # Fence late batches and activation before retiring interrupted builds.
        # Preserve cleanupAfter so outstanding native writes can settle.
        db.execute(delete(GrepLease).where(GrepLease.kind == "backfill"))
        db.execute(update(GrepBuildReceipt).where(
            GrepBuildReceipt.state == "writing",
            GrepBuildReceipt.ownerToken.like(_OPERATOR_PREFIX + "_" * 32),
        ).values(state="retired"))

    def _completeFrozen(self, journal: GrepReleaseCheckpoint, frozen: GrepInventory) -> None:
        self._requireNativeIndexes()
        with self._requireSettled() as db:
            current: GrepInventory = GrepInventory.read(db)
            if journal.state == "handover":
                if not frozen.hasSameSource(current) or not current.hasCompleteChecks(db):
                    raise LexicalIndexError("Private documents changed during the handover", isRetryable=True)
            elif current != frozen:
                raise LexicalIndexError("Private grep inventory changed during verification", isRetryable=True)
            journal.state = f"{journal.state}-complete"
            self._storeCheckpoint(db, journal)
            # Every committed row was read back, so reads can resume at once.
            db.execute(update(GrepNamespaceIndex).where(
                GrepNamespaceIndex.incompleteSince.is_not(None)).values(incompleteSince=None))

    @staticmethod
    def _listDocuments(db: Session, journal: GrepReleaseCheckpoint) -> tuple[GrepInventoryDocument, ...]:
        """One library after another, so a pass opens each pair of indexes once."""
        if journal.state == "prebuild":
            return GrepInventory.listChanged(db)
        documents: tuple[GrepInventoryDocument, ...] = GrepInventory.listAll(db)
        # A cursor that left the inventory restarts the pass, which repeats work but skips nothing.
        position: int = next((i + 1 for i, document in enumerate(documents)
                              if document.documentId == journal.cursor), 0)
        return documents[position:]

    @staticmethod
    def _listOpenLibraries(db: Session) -> frozenset[tuple[str, str]]:
        baseline = LexicalNamespaceIndex
        grep = GrepNamespaceIndex
        pairs = select(baseline.ownerId, baseline.namespace).join(grep, grep.id == baseline.id).where(
            baseline.state == "open", grep.state == "open",
        )
        return frozenset((owner, namespace) for owner, namespace in db.execute(pairs))

    def _maintainIndexes(self) -> None:
        """The workers can be stopped, so settle and close idle indexes before opening the next pair."""
        LexicalIndexResolution(sessionFactory=self.sessions).resolveDue(time.monotonic() + _UPKEEP_SECONDS)
        turnOverIndexes(sessionFactory=self.sessions)

    def _requireNativeIndexes(self) -> None:
        """A recorded check describes one physical index, so that index must still exist."""
        native: OpenSearchLexicalIndex = OpenSearchLexicalIndex(
            scope=LexicalScope(ownerId="lifecycle", namespace="inventory"),
            endpoint=settings.KNOWHERE_OPENSEARCH_URL, indexPrefix=settings.KNOWHERE_OPENSEARCH_INDEX_PREFIX,
        )
        try:
            snapshot: NativeLifecycleSnapshot = native.getLifecycleSnapshot(isExact=False, timeoutSeconds=30)
        finally:
            native.close()
        with self.sessions.begin() as db:
            published = select(GrepBuildReceipt.id).where(
                GrepBuildReceipt.namespaceIndexId == GrepNamespaceIndex.id, GrepBuildReceipt.state == "published",
            ).exists()
            names = select(GrepNamespaceIndex.indexName, GrepNamespaceIndex.indexUuid).where(published).union_all(
                select(LexicalNamespaceIndex.indexName, LexicalNamespaceIndex.indexUuid).join(
                    GrepNamespaceIndex, GrepNamespaceIndex.id == LexicalNamespaceIndex.id).where(published))
            if any(identity is None or snapshot.getIndexUuid(name) != identity for name, identity in db.execute(names)):
                raise LexicalIndexError("A registered search index is missing or replaced")

    def _beginPass(self, releaseId: str, mode: str) -> GrepReleaseCheckpoint:
        with self.sessions.begin() as db:
            control: LexicalBackendControl | None = db.get(LexicalBackendControl, 1)
            if (settings.KNOWHERE_LEXICAL_BACKEND != "opensearch" or control is None
                    or control.backend != "opensearch" or control.mode != "serving" or not control.clusterUuid):
                raise LexicalIndexError("Backfill requires a registered serving OpenSearch backend")
            if mode != "verify":
                self._fenceInterruptedBuilds(db)
            if mode in ("reconcile", "handover"):
                # After rollback the previous workers cannot settle grep writes.
                # Use the same settlement deadline as cleanup, and fence activation
                # without touching native data or any still-leased writer.
                now: datetime = LexicalCoordination.getDatabaseTime(db)
                activeWriter: Exists = select(GrepLease.id).where(
                    GrepLease.namespaceIndexId == GrepBuildReceipt.namespaceIndexId,
                    GrepLease.kind == "write", GrepLease.expiresAt > now,
                ).exists()
                db.execute(update(GrepBuildReceipt).where(
                    GrepBuildReceipt.state == "writing", GrepBuildReceipt.cleanupAfter <= now,
                    ~activeWriter,
                ).values(state="retired"))
            journal: GrepReleaseCheckpoint | None = db.get(GrepReleaseCheckpoint, releaseId)
            if journal is None:
                journal = GrepReleaseCheckpoint(id=releaseId)
                db.add(journal)
            # Every full verification starts at the first document. A completed
            # pass or a mode change also starts counting again.
            if journal.state != mode or mode in _FROZEN_MODES:
                journal.state = mode
                journal.cursor = journal.failedDocumentId = journal.errorType = None
                journal.checkedCount = journal.writtenCount = 0
            journal.updatedAt = LexicalCoordination.getDatabaseTime(db)
            return journal

    def _save(self, journal: GrepReleaseCheckpoint) -> None:
        with self.sessions.begin() as db:
            self._storeCheckpoint(db, journal)

    @staticmethod
    def _storeCheckpoint(db: Session, journal: GrepReleaseCheckpoint) -> None:
        journal.updatedAt = LexicalCoordination.getDatabaseTime(db)
        db.add(journal)

    def reconcileGated(
        self, *, documentId: str, buildId: str, native: OpenSearchLexicalIndex, operator: LexicalCoordination,
    ) -> None:
        """Use the verified BM25 shadow without publishing its document pointer."""
        with self.sessions.begin() as db:
            control = operator.lockControl(db)
            if control.mode != "gated" or control.backend != "postgresql":
                raise LexicalIndexError("Grep backfill requires the gated PostgreSQL source")
            source = _LegacyPublication.capture(db, documentId, lock=False, shadowBuildId=buildId)
            if source is None or source.scope.corpusKind != "private":
                raise LexicalIndexError("Missing private transition source")
        inputs = source.readInputs(self.sessions)
        with GrepLifecycle(self.sessions).acquire(
            scope=source.scope, native=native, kind="transition", operator=operator,
        ) as lease:
            self._verifyOrBuild(native, lease, source, inputs, None, verifyOnly=False)

    def _reconcile(self, documentId: str, *, frozen: GrepInventory | None, verifyOnly: bool) -> bool:
        with self.sessions.begin() as db:
            # Read before any input, so a later edit cannot be recorded as checked.
            before: GrepDocumentState | None = GrepInventory.readDocument(db, documentId)
            if frozen is not None and before != frozen.documents.get(documentId):
                raise LexicalIndexError("Private document changed during the frozen pass")
            source: _LegacyPublication | None = _LegacyPublication.capture(db, documentId, lock=False)
            if source is None:
                if _LegacyPublication.capture(db, documentId, lock=True) is not None:
                    raise LexicalIndexError("Document became active during reconciliation", isRetryable=True)
                isRetired: bool = self._retireObsolete(db, documentId, keep=None, verifyOnly=verifyOnly)
                GrepInventory.forget(db, documentId)
                return isRetired
        native: OpenSearchLexicalIndex = OpenSearchLexicalIndex(
            scope=source.scope, endpoint=settings.KNOWHERE_OPENSEARCH_URL,
            indexPrefix=settings.KNOWHERE_OPENSEARCH_INDEX_PREFIX,
        )
        try:
            inputs: dict[str, tuple[LexicalUnit, ...]] = source.readInputs(self.sessions, allowHistoricalParents=True)
            snapshot = native.getLifecycleSnapshot(isExact=True, timeoutSeconds=30)
            if snapshot.getIndexUuid(native.indexName) != source.indexUuid:
                raise LexicalIndexError("Published BM25 index is missing or replaced")
            identity, epoch = LexicalCoordination(self.sessions).ensureIndex(
                scope=source.scope, native=native, updateWarmIndexRecency=False,
            )
            if identity != source.indexUuid:
                raise LexicalIndexError("Published BM25 index changed during admission")
            with GrepLifecycle(self.sessions).acquire(
                scope=source.scope, kind="verify" if verifyOnly else "backfill", native=native,
            ) as lease:
                if lease.epoch != epoch:
                    raise LexicalIndexError("Backfill lost its backend epoch", isRetryable=True)
                return self._verifyOrBuild(native, lease, source, inputs, before, verifyOnly=verifyOnly)
        finally:
            native.close()

    def _verifyOrBuild(
        self, native: OpenSearchLexicalIndex, lease: GrepIndexLease[OpenSearchLexicalIndex],
        source: _LegacyPublication, inputs: dict[str, tuple[LexicalUnit, ...]],
        before: GrepDocumentState | None, *, verifyOnly: bool,
    ) -> bool:
        documentId: str = source.document.document_id
        writer: GrepWriter = GrepWriter(lease.native, indexUuid=lease.indexUuid,
                                       maximumBulkBytes=settings.KNOWHERE_OPENSEARCH_BULK_MAXIMUM_BYTES)
        with self.sessions.begin() as db:
            sources: tuple[GrepSource, ...] = tuple(
                GrepSource(source.scope, documentId, source.document.job_result_id,
                           key, None if key == source.baselineId else key) for key in inputs
            )
            versions = GrepSource.capture(db, sources)
            previous: dict[str, GrepBuildReceipt] = self._receipts(db, source)
        if lease.kind != "transition":
            source.verifyInputs(self.sessions, native, inputs, previous)
        staging: GrepStaging = GrepStaging(versions, {origin: inputs[origin.sourceBuildId] for origin in sources})
        publication: GrepPublication | None = None
        owner: str = _OPERATOR_PREFIX + UUID(lease.id).hex
        with staging.prepare(self.sessions.begin) as candidates:
            if not self._canReuse(lease, source, writer, candidates, previous):
                if verifyOnly:
                    raise LexicalIndexError("Published grep selection requires reconciliation")
                publication = GrepPublication.reserve(
                    self.sessions, lease=lease, candidates=candidates, ownerToken=owner, bm25IndexUuid=source.indexUuid,
                )

                def requireOwnership() -> None:
                    with self.sessions.begin() as db:
                        GrepLifecycle.requireLease(db, lease)

                for candidate in candidates:
                    writer.writeBuild(candidate.build, beforeBatch=requireOwnership)
        if native.getIndexUuid() != source.indexUuid:
            raise LexicalIndexError("Published BM25 index changed before activation", isRetryable=True)
        with self.sessions.begin() as db:
            shadow = source.baselineId if lease.kind == "transition" else None
            if _LegacyPublication.capture(db, documentId, lock=True, shadowBuildId=shadow) != source:
                raise LexicalIndexError("Legacy publication changed during backfill", isRetryable=True)
            GrepLifecycle.requireLease(db, lease)
            current: dict[str, GrepBuildReceipt] = self._receipts(db, source)
            if {key: row.id for key, row in previous.items()} != {key: row.id for key, row in current.items()}:
                raise LexicalIndexError("Another publication changed the grep selection", isRetryable=True)
            if publication is not None:
                publication.activate(db, ownerToken=owner, replaceDocument=True)
            else:
                GrepSource.requireUnchanged(db, {entry.source: entry.versions for entry in candidates})
            retired: bool = self._retireObsolete(db, documentId, keep=source.scope.fingerprint, verifyOnly=verifyOnly)
            if lease.kind != "transition":
                GrepInventory.recordCheck(db, documentId, before=before)
            return publication is not None or retired

    @staticmethod
    def _receipts(db: Session, source: _LegacyPublication) -> dict[str, GrepBuildReceipt]:
        receipts: tuple[GrepBuildReceipt, ...] = tuple(db.scalars(select(GrepBuildReceipt).where(
            GrepBuildReceipt.namespaceIndexId == source.scope.fingerprint,
            GrepBuildReceipt.documentId == source.document.document_id, GrepBuildReceipt.state == "published",
        )))
        result: dict[str, GrepBuildReceipt] = {item.sourceBuildId: item for item in receipts}
        if len(result) != len(receipts):
            raise LexicalIndexError("Ambiguous existing grep receipts")
        return result

    @staticmethod
    def _canReuse(
        lease: GrepIndexLease[OpenSearchLexicalIndex], source: _LegacyPublication,
        writer: GrepWriter, candidates: tuple[GrepCandidate, ...], previous: dict[str, GrepBuildReceipt],
    ) -> bool:
        if previous.keys() != source.counts.keys():
            return False
        for candidate in candidates:
            receipt: GrepBuildReceipt = previous[candidate.source.sourceBuildId]
            if (receipt.revisionId != source.document.job_result_id or receipt.verifiedAt is None
                    or receipt.attemptId != candidate.source.attemptId or receipt.bm25IndexUuid != source.indexUuid
                    or receipt.indexUuid != lease.indexUuid or receipt.epoch != lease.epoch
                    or receipt.sourceHash != candidate.build.sourceHash or receipt.bm25Hash != candidate.bm25Hash
                    or receipt.expectedCount != len(candidate.versions)):
                return False
            try:
                writer.verifyBuild(candidate.build.withBuildId(receipt.id))
            except BuildMismatch:
                return False
        return True

    @staticmethod
    def _retireObsolete(db: Session, documentId: str, *, keep: str | None, verifyOnly: bool) -> bool:
        obsolete: set[str] = set(db.scalars(select(GrepBuildReceipt.namespaceIndexId).where(
            GrepBuildReceipt.documentId == documentId, GrepBuildReceipt.state == "published",
        )))
        if keep is not None:
            obsolete.discard(keep)
        if verifyOnly and obsolete:
            raise LexicalIndexError("Obsolete grep binding remains published")
        if not obsolete:
            return False
        registries = db.scalars(select(GrepNamespaceIndex).where(GrepNamespaceIndex.id.in_(obsolete))).all()
        if len(registries) != len(obsolete):
            raise LexicalIndexError("Cannot retire a grep binding without private provenance")
        for registry in registries:
            if registry.ownerId == DEMO_OWNER or CorpusStorage.resolve_namespace(registry.namespace).is_demo:
                raise LexicalIndexError("Cannot retire a grep binding without private provenance")
            scope = LexicalScope(ownerId=registry.ownerId, namespace=registry.namespace)
            if scope.fingerprint != registry.id:
                raise LexicalIndexError("Obsolete grep binding has a different owner")
        db.execute(update(GrepBuildReceipt).where(
            GrepBuildReceipt.namespaceIndexId.in_(obsolete), GrepBuildReceipt.documentId == documentId,
            GrepBuildReceipt.state == "published",
        ).values(state="retired", cleanupAfter=LexicalCoordination.getDatabaseTime(db)))
        return True

    @contextmanager
    def _requireSettled(self) -> Iterator[Session]:
        # The operator must keep writers frozen through handover. Check settlement,
        # the entire inventory and completion in one snapshot after all native I/O.
        with self.sessions.begin() as db:
            db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
            unresolved = select(LexicalBuild.id).outerjoin(
                LexicalNamespaceIndex, LexicalNamespaceIndex.id == LexicalBuild.namespaceIndexId,
            ).outerjoin(Document, Document.document_id == LexicalBuild.documentId).where(
                or_(LexicalNamespaceIndex.corpusKind == "private", LexicalNamespaceIndex.id.is_(None)),
                or_(LexicalBuild.state == "writing",
                    (LexicalBuild.state == "published") & or_(
                        Document.document_id.is_(None), Document.status != "active",
                        Document.current_indexing_build_id.is_distinct_from(LexicalBuild.id),
                        Document.current_job_result_id.is_distinct_from(LexicalBuild.revisionId),
                    )),
            )
            if (db.scalar(unresolved.limit(1)) is not None
                    or db.scalar(select(DocumentEnrichmentPublication.id).where(
                        DocumentEnrichmentPublication.state == "writing",
                        DocumentEnrichmentPublication.namespace != DEMO_NAMESPACE,
                    ).limit(1)) is not None
                    or db.scalar(select(GrepBuildReceipt.id).where(GrepBuildReceipt.state == "writing").limit(1)) is not None):
                raise LexicalIndexError("Unresolved writers or stale published BM25 bindings remain")
            yield db
