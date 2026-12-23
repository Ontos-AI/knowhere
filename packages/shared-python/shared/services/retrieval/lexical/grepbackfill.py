"""One operator-owned pass over private legacy publications and their grep receipts."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from math import isfinite
import time
from uuid import UUID

from sqlalchemy import ColumnElement, Select, Text, and_, cast, delete, func, literal_column, or_, select, text, update
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, noload, sessionmaker
from sqlalchemy.sql.selectable import Exists

from shared.core.config import settings
from shared.core.database_sync import get_sync_engine
from shared.models.database.document import Document, DocumentChunk, DocumentSection
from shared.models.database.document_enrichment_publication import DocumentEnrichmentPublication
from shared.models.database.grepbuild import GrepBuildReceipt
from shared.models.database.grepcheckpoint import GrepReleaseCheckpoint
from shared.models.database.greplease import GrepLease
from shared.models.database.grepnamespace import GrepNamespaceIndex
from shared.models.database.job_result import JobResult
from shared.models.database.lexicalbuild import LexicalBuild
from shared.models.database.lexicalcontrol import LexicalBackendControl
from shared.models.database.lexicalinputinventory import LexicalInputInventory
from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
from shared.services.retrieval.corpus_storage import DEMO_NAMESPACE, DEMO_OWNER, CorpusStorage
from shared.services.retrieval.lexical.additivepublication import AdditivePublication
from shared.services.retrieval.lexical.coordination import LexicalCoordination
from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepindex.bm25verification import verifyBm25Build
from shared.services.retrieval.lexical.grepindex.lifecycle import GrepIndexLease, GrepLifecycle
from shared.services.retrieval.lexical.grepindex.mismatch import BuildMismatch
from shared.services.retrieval.lexical.grepstaging import GrepStaging
from shared.services.retrieval.lexical.grepindex.writer import GrepWriter
from shared.services.retrieval.lexical.grepinput import GrepSource
from shared.services.retrieval.lexical.grepcandidate import GrepCandidate
from shared.services.retrieval.lexical.greppublication import GrepPublication
from shared.services.retrieval.lexical.input import LexicalInput
from shared.services.retrieval.lexical.input_budget import LexicalInputBudget
from shared.services.retrieval.lexical.input_retention import LexicalInputRetention
from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
from shared.services.retrieval.lexical.scope import LexicalScope
from shared.services.retrieval.lexical.storage import LexicalInputStorage
from shared.services.retrieval.lexical.unit import LexicalUnit
from shared.services.retrieval.publication_models import DocumentPublicationScope

_OPERATOR_LOCK: int = int.from_bytes(b"grep-682", "big")
_OPERATOR_PREFIX: str = "bf:"
_PAGE_SIZE: int = 128
_DIGEST_BATCH_SIZE: int = 4096


def _isCurrentPrivateDocument() -> ColumnElement[bool]:
    return and_(
        Document.status == "active", Document.namespace != DEMO_NAMESPACE, Document.user_id != DEMO_OWNER,
        or_(Document.current_job_result_id.is_not(None), Document.current_indexing_build_id.is_not(None)),
    )


def _hashRow(*fields: object) -> ColumnElement[bytes]:
    # Preserve field boundaries and nulls. Only fixed-size digests cross the wire.
    return func.sha256(func.convert_to(cast(func.json_build_array(*fields), Text), literal_column("'UTF8'")))


def _selectDocumentDigests() -> Select[tuple[bytes]]:
    build: type[LexicalBuild] = LexicalBuild
    baseline: type[LexicalNamespaceIndex] = LexicalNamespaceIndex
    retained: type[LexicalInputInventory] = LexicalInputInventory
    return select(_hashRow(
        Document.document_id, Document.user_id, Document.namespace, Document.source_file_name,
        Document.current_job_result_id, Document.current_indexing_build_id,
        JobResult.document_id, JobResult.demo_document_id, JobResult.indexing_input_key,
        JobResult.indexing_input_checksum, JobResult.indexing_input_compiler, JobResult.indexing_input_gc_state,
        retained.state, build.id, build.namespaceIndexId, build.documentId, build.revisionId, build.state,
        build.unitCount, build.attemptId, build.ownerToken, build.activationGeneration,
        baseline.ownerId, baseline.namespace, baseline.corpusKind, baseline.indexName, baseline.indexUuid,
    )).select_from(Document).outerjoin(JobResult, JobResult.id == Document.current_job_result_id).outerjoin(
        retained, and_(retained.bucket == LexicalInputStorage().bucket, retained.objectKey == JobResult.indexing_input_key),
    ).outerjoin(build, build.id == Document.current_indexing_build_id).outerjoin(
        baseline, baseline.id == build.namespaceIndexId,
    ).where(_isCurrentPrivateDocument()).order_by(Document.document_id)


def _selectEnrichmentDigests() -> Select[tuple[bytes]]:
    attempt: type[DocumentEnrichmentPublication] = DocumentEnrichmentPublication
    return select(_hashRow(
        attempt.id, attempt.document_id, attempt.job_result_id, attempt.user_id, attempt.namespace,
        attempt.scope_id, attempt.index_uuid, attempt.expected_index_count,
    )).select_from(attempt).join(Document, Document.document_id == attempt.document_id).where(
        _isCurrentPrivateDocument(), attempt.job_result_id == Document.current_job_result_id,
        attempt.state == "published",
    ).order_by(attempt.id)


def _selectChunkDigests() -> Select[tuple[bytes]]:
    chunk: type[DocumentChunk] = DocumentChunk
    attempt: type[DocumentEnrichmentPublication] = DocumentEnrichmentPublication
    return select(_hashRow(
        chunk.id, chunk.document_id, chunk.job_result_id, chunk.enrichment_attempt_id, chunk.term_search_text,
        *LexicalInputBudget.getNativeCompilerColumns(chunk.__table__, isSection=False),
    )).select_from(chunk).join(Document, Document.document_id == chunk.document_id).outerjoin(
        attempt, attempt.id == chunk.enrichment_attempt_id,
    ).where(
        _isCurrentPrivateDocument(), chunk.job_result_id == Document.current_job_result_id,
        chunk.user_id == Document.user_id, chunk.namespace == Document.namespace,
        or_(chunk.enrichment_attempt_id.is_(None), attempt.state == "published"),
    ).order_by(chunk.id)


def _selectSectionDigests() -> Select[tuple[bytes]]:
    section: type[DocumentSection] = DocumentSection
    return select(_hashRow(
        section.document_id, section.job_result_id,
        *LexicalInputBudget.getNativeCompilerColumns(section.__table__, isSection=True),
    )).select_from(section).join(Document, Document.document_id == section.document_id).where(
        _isCurrentPrivateDocument(), section.job_result_id == Document.current_job_result_id,
        section.user_id == Document.user_id, section.namespace == Document.namespace,
    ).order_by(section.section_id)


def _selectReceiptDigests() -> Select[tuple[bytes]]:
    # Keep this side independent of the document join so a move or archive
    # cannot hide a receipt left behind in the previous namespace.
    receipt: type[GrepBuildReceipt] = GrepBuildReceipt
    registry: type[GrepNamespaceIndex] = GrepNamespaceIndex
    return select(_hashRow(
        receipt.id, receipt.namespaceIndexId, receipt.documentId, receipt.revisionId, receipt.sourceBuildId,
        receipt.attemptId, receipt.ownerToken, receipt.publicationNumber, receipt.parentNumber, receipt.epoch, receipt.indexUuid,
        receipt.bm25IndexUuid, receipt.sourceHash, receipt.bm25Hash, receipt.expectedCount, receipt.verifiedAt,
        receipt.cleanupAfter, registry.ownerId, registry.namespace, registry.clusterUuid, registry.backendEpoch,
        registry.indexName, registry.indexUuid, registry.mappingVersion, registry.tokenizerVersion,
        registry.compatibilityVersion,
    )).select_from(receipt).outerjoin(registry, registry.id == receipt.namespaceIndexId).where(
        receipt.state == "published",
    ).order_by(receipt.id)


def _fingerprintInventory(db: Session) -> bytes:
    """Compare both sides of the verified union, including empty builds and orphan receipts."""
    control: type[LexicalBackendControl] = LexicalBackendControl
    backend: Select[tuple[bytes]] = select(_hashRow(
        control.backend, control.mode, control.epoch, control.clusterUuid, control.nodeIncarnation,
    )).where(control.id == 1)
    inventory = sha256()
    for statement in (backend, _selectDocumentDigests(), _selectEnrichmentDigests(),
                      _selectChunkDigests(), _selectSectionDigests(), _selectReceiptDigests()):
        group = sha256()
        for digest in db.scalars(statement.execution_options(yield_per=_DIGEST_BATCH_SIZE)):
            group.update(digest)
        inventory.update(group.digest())
    return inventory.digest()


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
            frozen: bytes | None = None
            if mode == "verify":
                with self.sessions.begin() as db:
                    db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
                    frozen = _fingerprintInventory(db)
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
            if frozen is not None:
                with self._requireSettled() as db:
                    if _fingerprintInventory(db) != frozen:
                        raise LexicalIndexError("Private grep inventory changed during verification", isRetryable=True)
                    journal.state = "verify-complete"
                    self._storeCheckpoint(db, journal)
                    # Every committed row was read back, so reads can resume at once.
                    db.execute(update(GrepNamespaceIndex).where(
                        GrepNamespaceIndex.incompleteSince.is_not(None)).values(incompleteSince=None))
            else:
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
            self._storeCheckpoint(db, journal)

    @staticmethod
    def _storeCheckpoint(db: Session, journal: GrepReleaseCheckpoint) -> None:
        journal.updatedAt = LexicalCoordination.getDatabaseTime(db)
        db.add(journal)

    def _inventory(self, cursor: str | None) -> Iterator[str]:
        # Include stale bindings even when the old application removed the
        # last document in a namespace or moved it to another owner.
        documents = select(Document.document_id).where(_isCurrentPrivateDocument())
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
                scope=source.scope, kind="verify" if verifyOnly else "backfill", native=native,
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
            versions = GrepSource.capture(db, sources)
            previous: dict[str, GrepBuildReceipt] = self._receipts(db, source)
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
