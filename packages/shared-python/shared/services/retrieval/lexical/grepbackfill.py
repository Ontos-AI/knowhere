"""One operator-owned pass over private legacy publications and their grep receipts."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from math import isfinite
import time
from uuid import UUID

from sqlalchemy import delete, func, or_, select, update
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
from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepindex.bm25verification import verifyBm25Build
from shared.services.retrieval.lexical.grepindex.lifecycle import GrepIndexLease, GrepLifecycle
from shared.services.retrieval.lexical.grepindex.mismatch import BuildMismatch
from shared.services.retrieval.lexical.grepindex.row import GrepRow
from shared.services.retrieval.lexical.grepindex.writer import GrepWriter
from shared.services.retrieval.lexical.grepinput import GrepSource
from shared.services.retrieval.lexical.grepcandidate import GrepCandidate
from shared.services.retrieval.lexical.greppublication import GrepPublication
from shared.services.retrieval.lexical.input import LexicalInput
from shared.services.retrieval.lexical.input_retention import LexicalInputRetention
from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
from shared.services.retrieval.lexical.scope import LexicalScope
from shared.services.retrieval.lexical.storage import LexicalInputStorage
from shared.services.retrieval.lexical.unit import LexicalUnit
from shared.services.retrieval.publication_models import DocumentPublicationScope

_OPERATOR_LOCK: int = int.from_bytes(b"grep-682", "big")
_OPERATOR_PREFIX: str = "bf:"
_PAGE_SIZE: int = 128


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
    def capture(cls, db: Session, documentId: str, *, lock: bool) -> "_LegacyPublication | None":
        document: Document | None = db.get(Document, documentId, with_for_update=lock)
        if document is None or document.status != "active":
            return None
        if document.user_id == DEMO_OWNER or CorpusStorage.resolve_namespace(document.namespace).is_demo:
            raise LexicalIndexError("A private grep binding points into the Demo Catalog")
        revision: str | None = document.current_job_result_id
        baseline: str | None = document.current_indexing_build_id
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

    def readInputs(self, sessions: sessionmaker[Session]) -> dict[str, tuple[LexicalUnit, ...]]:
        retained: LexicalInput = LexicalInputStorage().load(key=self.inputKey, checksum=self.checksum)
        if retained.compilerFingerprint != self.compiler:
            raise LexicalIndexError("Unexpected retained BM25 compiler")
        inputs: dict[str, tuple[LexicalUnit, ...]] = {
            self.baselineId: retained.units,
            **dict(AdditivePublication.preparePublishedInputs(sessions, scope=self.document)),
        }
        if ({key: len(units) for key, units in inputs.items()} != self.counts
                or any(unit.documentId != self.document.document_id
                       or unit.revisionId != self.document.job_result_id
                       for units in inputs.values() for unit in units)):
            raise LexicalIndexError("BM25 inputs differ from the published inventory", isRetryable=True)
        return inputs


class GrepBackfill:
    """Only a verified, still-current document advances the durable cursor."""

    def __init__(self, engine: Engine | None = None) -> None:
        self._engine: Engine = engine or get_sync_engine()
        self.sessions: sessionmaker[Session] = sessionmaker(self._engine, expire_on_commit=False)

    @contextmanager
    def _claimOperator(self) -> Iterator[None]:
        # This session lock serializes operator commands only. End the SQL
        # transaction before the first native request, never locking a namespace.
        with self._engine.connect() as connection:
            if not connection.scalar(select(func.pg_try_advisory_lock(_OPERATOR_LOCK))):
                raise LexicalIndexError("Another grep inventory command is running", isRetryable=True)
            connection.commit()
            try:
                yield
            finally:
                connection.scalar(select(func.pg_advisory_unlock(_OPERATOR_LOCK)))
                connection.commit()

    def run(self, *, releaseId: str, mode: str, limit: int | None = None,
            intervalSeconds: float = 0.1) -> GrepReleaseCheckpoint:
        if (not releaseId.strip() or len(releaseId) > 36 or mode not in ("prebuild", "reconcile", "verify")
                or not isfinite(intervalSeconds) or intervalSeconds < 0 or (limit is not None and limit <= 0)
                or (mode == "verify" and limit is not None)):
            raise ValueError("Invalid grep release ID, mode or command bounds")
        with self._claimOperator():
            journal: GrepReleaseCheckpoint = self._beginPass(releaseId, mode)
            for i, documentId in enumerate(self._inventory(journal.cursor)):
                if limit is not None and i >= limit:
                    return journal
                if i and intervalSeconds:
                    time.sleep(intervalSeconds)
                try:
                    changed: bool = self._reconcile(documentId, verifyOnly=mode == "verify")
                except Exception as error:
                    journal.failedDocumentId = documentId
                    journal.errorType = type(error).__name__[:128]
                    self._save(journal)
                    raise
                journal.cursor = documentId
                journal.checkedCount += 1
                journal.writtenCount += int(changed)
                journal.failedDocumentId = journal.errorType = None
                self._save(journal)
            if mode == "verify":
                self._requireSettled()
            journal.state = f"{mode}-complete"
            self._save(journal)
            return journal

    def _beginPass(self, releaseId: str, mode: str) -> GrepReleaseCheckpoint:
        with self.sessions.begin() as db:
            control: LexicalBackendControl | None = db.get(LexicalBackendControl, 1)
            if (settings.KNOWHERE_LEXICAL_BACKEND != "opensearch" or control is None
                    or control.backend != "opensearch" or control.mode != "serving" or not control.clusterUuid):
                raise LexicalIndexError("Backfill requires a registered serving OpenSearch backend")
            if mode != "verify":
                # Only this command can own a backfill lease under the operator lock.
                # Fence late batches and activation before retiring interrupted builds.
                # Preserve cleanupAfter so outstanding native writes can settle.
                db.execute(delete(GrepLease).where(GrepLease.kind == "backfill"))
                db.execute(update(GrepBuildReceipt).where(
                    GrepBuildReceipt.state == "writing",
                    GrepBuildReceipt.ownerToken.like(_OPERATOR_PREFIX + "_" * 32),
                ).values(state="retired"))
            if mode == "reconcile":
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
            # Every final verification starts at the first key. A completed
            # prebuild or a mode change also starts a fresh reconciliation.
            if journal.state != mode or mode == "verify":
                journal.state = mode
                journal.cursor = journal.failedDocumentId = journal.errorType = None
                journal.checkedCount = journal.writtenCount = 0
            journal.updatedAt = LexicalCoordination.getDatabaseTime(db)
            return journal

    def _save(self, journal: GrepReleaseCheckpoint) -> None:
        with self.sessions.begin() as db:
            journal.updatedAt = LexicalCoordination.getDatabaseTime(db)
            db.add(journal)

    def _inventory(self, cursor: str | None) -> Iterator[str]:
        # Include stale bindings even when the old application removed the
        # last document in a namespace or moved it to another owner.
        documents = select(Document.document_id).where(
            Document.status == "active", Document.namespace != DEMO_NAMESPACE, Document.user_id != DEMO_OWNER,
            or_(Document.current_job_result_id.is_not(None), Document.current_indexing_build_id.is_not(None)),
        )
        receipts = select(GrepBuildReceipt.documentId).where(GrepBuildReceipt.state == "published")
        keys = documents.union(receipts).subquery()
        while True:
            query = select(keys.c.document_id).order_by(keys.c.document_id).limit(_PAGE_SIZE)
            if cursor is not None:
                query = query.where(keys.c.document_id > cursor)
            with self.sessions.begin() as db:
                page: tuple[str, ...] = tuple(db.scalars(query))
            if not page:
                return
            yield from page
            cursor = page[-1]

    def _reconcile(self, documentId: str, *, verifyOnly: bool) -> bool:
        with self.sessions.begin() as db:
            source: _LegacyPublication | None = _LegacyPublication.capture(db, documentId, lock=False)
            if source is None:
                if _LegacyPublication.capture(db, documentId, lock=True) is not None:
                    raise LexicalIndexError("Document became active during reconciliation", isRetryable=True)
                return self._retireObsolete(db, documentId, keep=None, verifyOnly=verifyOnly)
        native: OpenSearchLexicalIndex = OpenSearchLexicalIndex(
            scope=source.scope, endpoint=settings.KNOWHERE_OPENSEARCH_URL,
            indexPrefix=settings.KNOWHERE_OPENSEARCH_INDEX_PREFIX,
        )
        try:
            inputs: dict[str, tuple[LexicalUnit, ...]] = source.readInputs(self.sessions)
            snapshot = native.getLifecycleSnapshot(isExact=True, timeoutSeconds=30)
            if snapshot.getIndexUuid(native.indexName) != source.indexUuid:
                raise LexicalIndexError("Published BM25 index is missing or replaced")
            identity, epoch = LexicalCoordination(self.sessions).ensureIndex(
                scope=source.scope, native=native, updateWarmIndexRecency=False,
            )
            if identity != source.indexUuid:
                raise LexicalIndexError("Published BM25 index changed during admission")
            with GrepLifecycle(self.sessions).acquire(
                scope=source.scope, kind="read" if verifyOnly else "backfill", native=native,
            ) as lease:
                if lease.epoch != epoch:
                    raise LexicalIndexError("Backfill lost its backend epoch", isRetryable=True)
                for key, units in inputs.items():
                    verifyBm25Build(native, buildId=key, units=units)
                return self._verifyOrBuild(native, lease, source, inputs, verifyOnly=verifyOnly)
        finally:
            native.close()

    def _verifyOrBuild(
        self, native: OpenSearchLexicalIndex, lease: GrepIndexLease[OpenSearchLexicalIndex],
        source: _LegacyPublication, inputs: dict[str, tuple[LexicalUnit, ...]], *, verifyOnly: bool,
    ) -> bool:
        documentId: str = source.document.document_id
        writer: GrepWriter = GrepWriter(lease.native, indexUuid=lease.indexUuid,
                                       maximumBulkBytes=settings.KNOWHERE_OPENSEARCH_BULK_MAXIMUM_BYTES)
        with self.sessions.begin() as db:
            sources: tuple[GrepSource, ...] = tuple(
                GrepSource(source.scope, documentId, source.document.job_result_id,
                           key, None if key == source.baselineId else key) for key in inputs
            )
            rows: dict[GrepSource, tuple[GrepRow, ...]] = GrepSource.readContributions(db, sources)
            previous: dict[str, GrepBuildReceipt] = self._receipts(db, source)
        candidates: tuple[GrepCandidate, ...] = tuple(
            GrepCandidate.compile(origin, records, inputs[origin.sourceBuildId]) for origin, records in rows.items()
        )
        publication: GrepPublication | None = None
        owner: str = _OPERATOR_PREFIX + UUID(lease.id).hex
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
            if _LegacyPublication.capture(db, documentId, lock=True) != source:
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
        for identity in obsolete:
            registry: GrepNamespaceIndex | None = db.get(GrepNamespaceIndex, identity)
            if (registry is None or registry.ownerId == DEMO_OWNER
                    or CorpusStorage.resolve_namespace(registry.namespace).is_demo):
                raise LexicalIndexError("Cannot retire a grep binding without private provenance")
            scope: LexicalScope = LexicalScope(ownerId=registry.ownerId, namespace=registry.namespace)
            if scope.fingerprint != identity:
                raise LexicalIndexError("Obsolete grep binding has a different owner")
            GrepPublication.retire(db, scope=scope, documentId=documentId)
        return bool(obsolete)

    def _requireSettled(self) -> None:
        with self.sessions.begin() as db:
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
