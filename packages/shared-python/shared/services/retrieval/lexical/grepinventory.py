"""Decide which private documents changed since the grep operator last read them back.

A document's state is two digests of committed PostgreSQL rows: everything its search
builds are compiled from, and its published grep receipts. A recorded check stays valid
while both digests are unchanged. PostgreSQL hashes the text, so a whole inventory
transfers a few short rows for each document.
"""

from dataclasses import dataclass
from hashlib import sha256

from sqlalchemy import (
    ColumnElement, LargeBinary, Select, String, Text, and_, cast, delete, func, literal, literal_column, or_, select, union,
)
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.orm import InstrumentedAttribute, Session

from shared.models.database.document import Document, DocumentChunk, DocumentSection
from shared.models.database.document_enrichment_publication import DocumentEnrichmentPublication
from shared.models.database.grepbuild import GrepBuildReceipt
from shared.models.database.grepdocumentcheck import GrepDocumentCheck
from shared.models.database.grepnamespace import GrepNamespaceIndex
from shared.models.database.job_result import JobResult
from shared.models.database.lexicalbuild import LexicalBuild
from shared.models.database.lexicalcontrol import LexicalBackendControl
from shared.models.database.lexicalinputinventory import LexicalInputInventory
from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
from shared.services.retrieval.corpus_storage import DEMO_NAMESPACE, DEMO_OWNER
from shared.services.retrieval.lexical.coordination import LexicalCoordination
from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.input_budget import LexicalInputBudget
from shared.services.retrieval.lexical.storage import LexicalInputStorage

_NOTHING: bytes = bytes(32)
_Digests = dict[str, bytes]


def _isCurrentPrivateDocument() -> ColumnElement[bool]:
    return and_(
        Document.status == "active", Document.namespace != DEMO_NAMESPACE, Document.user_id != DEMO_OWNER,
        or_(Document.current_job_result_id.is_not(None), Document.current_indexing_build_id.is_not(None)),
    )


def _hashRow(*fields: object) -> ColumnElement[bytes]:
    # Preserve field boundaries and nulls. Only fixed-size digests cross the wire.
    return func.sha256(func.convert_to(cast(func.json_build_array(*fields), Text), literal_column("'UTF8'")))


def _hashRows(row: ColumnElement[bytes], order: InstrumentedAttribute[str]) -> ColumnElement[bytes]:
    return func.sha256(func.string_agg(row, aggregate_order_by(literal(b"", LargeBinary), order)))


def _selectDocuments() -> Select[tuple[str, bytes]]:
    build: type[LexicalBuild] = LexicalBuild
    baseline: type[LexicalNamespaceIndex] = LexicalNamespaceIndex
    retained: type[LexicalInputInventory] = LexicalInputInventory
    return select(Document.document_id, _hashRow(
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
    ).where(_isCurrentPrivateDocument())


def _selectEnrichments() -> Select[tuple[str, bytes]]:
    attempt: type[DocumentEnrichmentPublication] = DocumentEnrichmentPublication
    return select(Document.document_id, _hashRows(_hashRow(
        attempt.id, attempt.document_id, attempt.job_result_id, attempt.user_id, attempt.namespace,
        attempt.scope_id, attempt.index_uuid, attempt.expected_index_count,
    ), attempt.id)).select_from(attempt).join(Document, Document.document_id == attempt.document_id).where(
        _isCurrentPrivateDocument(), attempt.job_result_id == Document.current_job_result_id,
        attempt.state == "published",
    ).group_by(Document.document_id)


def _selectChunks() -> Select[tuple[str, bytes]]:
    chunk: type[DocumentChunk] = DocumentChunk
    attempt: type[DocumentEnrichmentPublication] = DocumentEnrichmentPublication
    return select(Document.document_id, _hashRows(_hashRow(
        chunk.id, chunk.document_id, chunk.job_result_id, chunk.enrichment_attempt_id, chunk.term_search_text,
        *LexicalInputBudget.getNativeCompilerColumns(chunk.__table__, isSection=False),
    ), chunk.id)).select_from(chunk).join(Document, Document.document_id == chunk.document_id).outerjoin(
        attempt, attempt.id == chunk.enrichment_attempt_id,
    ).where(
        _isCurrentPrivateDocument(), chunk.job_result_id == Document.current_job_result_id,
        chunk.user_id == Document.user_id, chunk.namespace == Document.namespace,
        or_(chunk.enrichment_attempt_id.is_(None), attempt.state == "published"),
    ).group_by(Document.document_id)


def _selectSections() -> Select[tuple[str, bytes]]:
    section: type[DocumentSection] = DocumentSection
    return select(Document.document_id, _hashRows(_hashRow(
        section.document_id, section.job_result_id,
        *LexicalInputBudget.getNativeCompilerColumns(section.__table__, isSection=True),
    ), section.section_id)).select_from(section).join(Document, Document.document_id == section.document_id).where(
        _isCurrentPrivateDocument(), section.job_result_id == Document.current_job_result_id,
        section.user_id == Document.user_id, section.namespace == Document.namespace,
    ).group_by(Document.document_id)


def _selectReceipts() -> Select[tuple[str, bytes]]:
    # Keep this side independent of the document join so a move or archive
    # cannot hide a receipt left behind in the previous namespace.
    receipt: type[GrepBuildReceipt] = GrepBuildReceipt
    registry: type[GrepNamespaceIndex] = GrepNamespaceIndex
    return select(receipt.documentId, _hashRows(_hashRow(
        receipt.id, receipt.namespaceIndexId, receipt.documentId, receipt.revisionId, receipt.sourceBuildId,
        receipt.attemptId, receipt.ownerToken, receipt.publicationNumber, receipt.parentNumber, receipt.epoch, receipt.indexUuid,
        receipt.bm25IndexUuid, receipt.sourceHash, receipt.bm25Hash, receipt.expectedCount, receipt.verifiedAt,
        receipt.cleanupAfter, registry.ownerId, registry.namespace, registry.clusterUuid, registry.backendEpoch,
        registry.indexName, registry.indexUuid, registry.mappingVersion, registry.tokenizerVersion,
        registry.compatibilityVersion,
    ), receipt.id)).select_from(receipt).outerjoin(registry, registry.id == receipt.namespaceIndexId).where(
        receipt.state == "published",
    ).group_by(receipt.documentId)


def _readDigests(db: Session, statement: Select[tuple[str, bytes]], documentId: str | None) -> _Digests:
    if documentId is not None:
        # Every statement returns the document first, whichever table that column belongs to.
        statement = statement.where(statement.selected_columns[0] == documentId)
    return {identity: bytes(digest) for identity, digest in db.execute(statement)}


@dataclass(frozen=True)
class GrepDocumentState:
    """Empty for a side that has no committed rows."""

    sourceHash: str
    receiptHash: str


@dataclass(frozen=True)
class GrepInventoryDocument:
    documentId: str
    ownerId: str
    namespace: str


@dataclass(frozen=True)
class GrepInventory:
    """Both sides of the verified union, including empty builds and orphan receipts."""

    backend: tuple[object, ...]
    documents: dict[str, GrepDocumentState]

    @classmethod
    def read(cls, db: Session) -> "GrepInventory":
        control: type[LexicalBackendControl] = LexicalBackendControl
        backend = db.execute(select(control.backend, control.mode, control.epoch, control.clusterUuid,
                                    control.nodeIncarnation).where(control.id == 1)).one()
        return cls(tuple(backend), cls._readStates(db, None))

    @classmethod
    def readDocument(cls, db: Session, documentId: str) -> GrepDocumentState | None:
        return cls._readStates(db, documentId).get(documentId)

    def getCheckedIds(self, db: Session) -> frozenset[str]:
        checks: dict[str, GrepDocumentState] = self._readChecks(db)
        return frozenset(key for key, state in self.documents.items() if state == checks.get(key))

    def hasCompleteChecks(self, db: Session) -> bool:
        return self.documents == self._readChecks(db)

    def hasSameSource(self, other: "GrepInventory") -> bool:
        # A handover may replace or retire receipts, never the active documents or backend.
        def active(inventory: "GrepInventory") -> dict[str, str]:
            return {key: row.sourceHash for key, row in inventory.documents.items() if row.sourceHash}

        return self.backend == other.backend and active(self) == active(other)

    @staticmethod
    def _readStates(db: Session, documentId: str | None) -> dict[str, GrepDocumentState]:
        # A restored or replaced backend starts a new epoch and invalidates every check.
        control: type[LexicalBackendControl] = LexicalBackendControl
        backend = db.execute(select(control.backend, control.epoch, control.clusterUuid).where(control.id == 1)).one()
        documents: _Digests = _readDigests(db, _selectDocuments(), documentId)
        parts: tuple[_Digests, ...] = tuple(
            _readDigests(db, statement, documentId)
            for statement in (_selectEnrichments(), _selectChunks(), _selectSections()))
        receipts: _Digests = _readDigests(db, _selectReceipts(), documentId)
        states: dict[str, GrepDocumentState] = {}
        for identity in documents.keys() | receipts.keys():
            source: str = ""
            if identity in documents:
                source = sha256(b"".join((repr(tuple(backend)).encode(), documents[identity],
                                          *(part.get(identity, _NOTHING) for part in parts)))).hexdigest()
            states[identity] = GrepDocumentState(source, receipts[identity].hex() if identity in receipts else "")
        return states

    @staticmethod
    def listAll(db: Session) -> tuple[GrepInventoryDocument, ...]:
        """Every document with a publication, receipt or check, ordered by library."""
        keys = union(
            select(Document.document_id).where(_isCurrentPrivateDocument()),
            # Include stale bindings even when the old application removed the
            # last document in a namespace or moved it to another owner.
            select(GrepBuildReceipt.documentId).where(GrepBuildReceipt.state == "published"),
            select(GrepDocumentCheck.documentId),
        ).subquery()
        identity: ColumnElement[str] = cast(keys.c[0], String)
        return tuple(GrepInventoryDocument(row[0], row[1] or "", row[2] or "") for row in db.execute(
            select(identity, Document.user_id, Document.namespace).select_from(keys)
            .outerjoin(Document, Document.document_id == identity)
            .order_by(Document.user_id, Document.namespace, identity)))

    @classmethod
    def listChanged(cls, db: Session) -> tuple[GrepInventoryDocument, ...]:
        """Documents without a current check. Read in one snapshot."""
        states: dict[str, GrepDocumentState] = cls._readStates(db, None)
        checks: dict[str, GrepDocumentState] = cls._readChecks(db)
        return tuple(document for document in cls.listAll(db)
                     if states.get(document.documentId) != checks.get(document.documentId))

    @staticmethod
    def _readChecks(db: Session) -> dict[str, GrepDocumentState]:
        check: type[GrepDocumentCheck] = GrepDocumentCheck
        registry: type[GrepNamespaceIndex] = GrepNamespaceIndex
        # The hourly coverage check found rows missing after these documents were read.
        hasLostRows: ColumnElement[bool] = and_(
            registry.incompleteSince.is_not(None), registry.checkedAt.is_not(None), check.checkedAt <= registry.checkedAt,
        )
        lost = select(registry.id).join(Document, and_(
            Document.user_id == registry.ownerId, Document.namespace == registry.namespace,
        )).where(Document.document_id == check.documentId, hasLostRows).correlate(check).exists()
        return {identity: GrepDocumentState(source, receipt) for identity, source, receipt in db.execute(
            select(check.documentId, check.sourceHash, check.receiptHash).where(~lost))}

    @classmethod
    def recordCheck(cls, db: Session, documentId: str, *, before: GrepDocumentState | None) -> None:
        """Record the state that was read back; its source must not have moved since ``before``."""
        db.flush()
        state: GrepDocumentState | None = cls.readDocument(db, documentId)
        if state is None or before is None or state.sourceHash != before.sourceHash:
            raise LexicalIndexError("Private document changed while it was checked", isRetryable=True)
        db.merge(GrepDocumentCheck(documentId=documentId, sourceHash=state.sourceHash, receiptHash=state.receiptHash,
                                   checkedAt=LexicalCoordination.getDatabaseTime(db)))

    @staticmethod
    def forget(db: Session, documentId: str) -> None:
        db.execute(delete(GrepDocumentCheck).where(GrepDocumentCheck.documentId == documentId))
