"""Delete the older rows a published attempt replaces and keep every native build exact.

A unit's newer attempt publishes in one transaction with the deletion of that
unit's older rows. The baseline build's stored facts (frozen input, build unit
count, map units) switch in the same transaction; the native records of every
build that lost rows are rewritten right after commit. The completing
publication keeps ``cleanup_after`` until that rewrite succeeds, so the additive
cleanup retries it.
"""

from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace

from loguru import logger
from sqlalchemy import ColumnElement, and_, case, delete, func, not_, or_, select, update
from sqlalchemy.orm import Session, noload, sessionmaker

from shared.core.config import settings
from shared.models.database.document import Document, DocumentChunk
from shared.models.database.document_enrichment_publication import DocumentEnrichmentPublication
from shared.models.database.job_result import JobResult
from shared.models.database.lexicalbuild import LexicalBuild
from shared.services.jobs.page_units import is_text_page_row, text_page_rows_of, unit_text_pages
from shared.services.redis.distributed_lock import RedisJobLock
from shared.services.redis.redis_sync_service import SyncRedisServiceFactory
from shared.services.retrieval.corpus_storage import CorpusStorage
from shared.services.retrieval.lexical.additivepublication import AdditivePublication
from shared.services.retrieval.lexical.coordination import NATIVE_WRITE_SETTLEMENT, LexicalCoordination
from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.input import LexicalInput
from shared.services.retrieval.lexical.grepcleanup import GrepCleanup
from shared.services.retrieval.lexical.greppublication import GrepPublication
from shared.services.retrieval.lexical.greprefinement import prepareGrepRefinement
from shared.services.retrieval.lexical.grepindex.bm25verification import verifyBm25Build
from shared.services.retrieval.lexical.input_retention import LexicalInputRetention
from shared.services.retrieval.lexical.legacy import LegacyLexicalCopy
from shared.services.retrieval.lexical.scope import LexicalScope
from shared.services.retrieval.lexical.storage import LexicalInputStorage
from shared.services.retrieval.lexical.unit import LexicalUnit
from shared.services.retrieval.lexical.unit_metadata import persist_unit_metadata
from shared.services.retrieval.page_embedding_index import replace_document_page_embeddings
from shared.services.retrieval.publication_models import (
    WHOLE_DOCUMENT_SCOPE_ID,
    DocumentPublicationScope,
)


@dataclass(frozen=True)
class _BaselineInput:
    buildId: str
    key: str
    checksum: str
    byteCount: int
    payload: LexicalInput


@dataclass(frozen=True)
class Retirement:
    """Older rows one attempt replaces, prepared before its completion transaction."""

    attemptId: str
    scopeId: str
    # Pages whose text-baseline page rows the unit replaces (``unit_text_pages``).
    replacedTextPages: frozenset[int]
    rowIds: frozenset[str]
    baseline: _BaselineInput | None
    attemptUnitCounts: tuple[tuple[str, int], ...]
    survivingAttempts: tuple[tuple[str, tuple[LexicalUnit, ...]], ...] = ()
    grep: GrepPublication | None = None

    @property
    def buildIds(self) -> frozenset[str]:
        identities = {identity for identity, _ in self.attemptUnitCounts}
        if self.baseline is not None:
            identities.add(self.baseline.buildId)
        return frozenset(identities)


class AdditiveRetirement:
    @staticmethod
    @contextmanager
    def retiring(*, scope: DocumentPublicationScope, attemptId: str, scopeId: str) -> Iterator[Retirement]:
        """Stage concurrently, serialize the switch and the legacy in-place BM25 rewrite.

        A refinement of the same document that commits during the preparation
        invalidates it. The second preparation holds the document lock, so a busy
        document makes this attempt wait and never discards its parsed content.
        """
        sessions: sessionmaker[Session] = _sessions()
        for isExclusive in (False, True):
            with AdditiveRetirement._serialized(scope) if isExclusive else nullcontext():
                with sessions.begin() as db:
                    parent: int = GrepPublication.currentNumber(db, _lexicalScope(scope), scope.document_id)
                retirement: Retirement = AdditiveRetirement._prepare(
                    sessions, scope=scope, attemptId=attemptId, scopeId=scopeId,
                )
                survivors: list[tuple[str, str | None, tuple[LexicalUnit, ...]]] = [
                    (identity, identity, units) for identity, units in retirement.survivingAttempts
                ]
                if retirement.baseline:
                    survivors.append((retirement.baseline.buildId, None, retirement.baseline.payload.units))
                with prepareGrepRefinement(
                    sessions, scope=scope, attemptId=attemptId, retired=retirement.rowIds, survivors=tuple(survivors),
                ) as grep:
                    with nullcontext() if isExclusive else AdditiveRetirement._serialized(scope):
                        with sessions.begin() as db:
                            if not grep.canCommit(db, parent):
                                continue
                        yield replace(retirement, grep=grep)
                        if retirement.buildIds:
                            try:
                                AdditiveRetirement._settle(
                                    sessions, scope=scope, attemptId=attemptId, buildIds=retirement.buildIds,
                                )
                            except Exception as error:
                                # The publication keeps cleanup_after for the existing settlement sweep.
                                logger.warning("Native rewrite after retirement deferred: attempt_id={}, error_type={}",
                                               attemptId, type(error).__name__)
            try:
                GrepCleanup(sessions).runBatch(documentId=scope.document_id)
            except Exception as error:
                logger.warning("Grep retirement deferred: attempt_id={}, error_type={}", attemptId, type(error).__name__)
            return
        raise LexicalIndexError("Refinement parent kept advancing", isRetryable=True)

    @staticmethod
    def settleDue(sessions: sessionmaker[Session], *, scope: DocumentPublicationScope, attemptId: str) -> bool:
        """Rewrite every build of the revision for a published attempt whose inline rewrite failed."""
        with AdditiveRetirement._serialized(scope):
            return AdditiveRetirement._settle(sessions, scope=scope, attemptId=attemptId, buildIds=None)

    @staticmethod
    def olderRows(
        *, scopeId: str, attemptId: str, replacedTextPages: frozenset[int] = frozenset(),
    ) -> ColumnElement[bool]:
        """Served rows of the revision that an attempt of ``scopeId`` replaces.

        A chapter replaces the rows published for it before and the text
        baseline's page rows of ``replacedTextPages``. A page row is its own
        scope: one of a page the chapter does not own stays even when the two
        scope ids are equal.
        """
        chunk = DocumentChunk
        if scopeId == WHOLE_DOCUMENT_SCOPE_ID:
            return chunk.enrichment_attempt_id.is_(None)
        publication = DocumentEnrichmentPublication
        return or_(
            and_(
                chunk.chunk_metadata["scope_id"].as_string() == scopeId,
                not_(is_text_page_row()),
                or_(chunk.enrichment_attempt_id.is_(None), and_(
                    chunk.enrichment_attempt_id != attemptId,
                    select(publication.id).where(
                        publication.id == chunk.enrichment_attempt_id, publication.state == "published",
                    ).exists(),
                )),
            ),
            and_(chunk.enrichment_attempt_id.is_(None), text_page_rows_of(replacedTextPages)),
        )

    @staticmethod
    def complete(
        db: Session, *, scope: DocumentPublicationScope, attemptId: str, retirement: Retirement,
    ) -> bool:
        """Publish the attempt and, in the same transaction, delete the older rows it replaces."""
        if not AdditivePublication._isCurrent(db, scope, lock=True):
            return False
        publication = AdditivePublication._load(db, scope, attemptId, lock=True)
        if publication is None or publication.state != "writing" or publication.expected_index_count is None:
            return False
        grep = retirement.grep
        if (grep is None or grep.bm25IndexUuid != publication.index_uuid
                or grep.candidates[0].source.documentId != scope.document_id
                or grep.candidates[0].source.revisionId != scope.job_result_id
                or grep.candidates[0].source.attemptId != attemptId
                or grep.candidates[0].bm25Count != publication.expected_index_count
                or publication.scope_id != retirement.scopeId):
            raise LexicalIndexError("Refinement is missing paired verification", isRetryable=True)
        publication.state = "published"
        AdditiveRetirement.apply(db, scope=scope, publication=publication, retirement=retirement)
        grep.activate(db, ownerToken=attemptId, replaceDocument=False)
        return True

    @staticmethod
    def apply(
        db: Session, *, scope: DocumentPublicationScope, publication: DocumentEnrichmentPublication,
        retirement: Retirement,
    ) -> None:
        """Delete the older rows inside the transaction that publishes ``publication``."""
        if retirement.attemptId != publication.id:
            raise LexicalIndexError("Retirement was prepared for another attempt")
        older = and_(_revision(scope), AdditiveRetirement.olderRows(
            scopeId=retirement.scopeId, attemptId=retirement.attemptId,
            replacedTextPages=retirement.replacedTextPages))
        if frozenset(db.scalars(select(DocumentChunk.id).where(older))) != retirement.rowIds:
            raise LexicalIndexError("Older rows changed after their retirement was prepared", isRetryable=True)
        if not retirement.rowIds:
            return
        db.execute(delete(DocumentChunk).where(older))
        if retirement.baseline is not None:
            AdditiveRetirement._switchBaseline(db, scope=scope, baseline=retirement.baseline)
        if retirement.attemptUnitCounts:
            counts: dict[str, int] = dict(retirement.attemptUnitCounts)
            attempt = DocumentEnrichmentPublication
            updated: set[str] = set(db.scalars(update(attempt).where(
                attempt.id.in_(counts.keys()), attempt.state == "published",
                attempt.document_id == scope.document_id, attempt.job_result_id == scope.job_result_id,
                attempt.user_id == scope.user_id, attempt.namespace == scope.namespace,
            ).values(expected_index_count=case(counts, value=attempt.id)).returning(attempt.id)))
            if updated != counts.keys():
                raise LexicalIndexError("Retired enrichment changed before publication", isRetryable=True)
        replace_document_page_embeddings(db, scope=scope)
        if retirement.buildIds:
            publication.cleanup_after = LexicalCoordination.getDatabaseTime(db) + NATIVE_WRITE_SETTLEMENT

    @staticmethod
    @contextmanager
    def _serialized(scope: DocumentPublicationScope) -> Iterator[None]:
        fingerprint = _lexicalScope(scope).fingerprint
        lock = RedisJobLock(SyncRedisServiceFactory.get_service(),
            f"additive-retirement:{fingerprint}:{scope.document_id}")
        if not lock.acquire(waitSeconds=settings.KNOWHERE_PG_INDEXING_TIMEOUT_SECONDS):
            raise LexicalIndexError("Timed out waiting to retire older rows", isRetryable=True)
        try:
            yield
        finally:
            lock.release()

    @staticmethod
    def _prepare(
        sessions: sessionmaker[Session], *, scope: DocumentPublicationScope, attemptId: str, scopeId: str,
    ) -> Retirement:
        with sessions.begin() as db:
            replacedTextPages = unit_text_pages(db, job_result_id=scope.job_result_id, scope_id=scopeId)
            older = AdditiveRetirement.olderRows(
                scopeId=scopeId, attemptId=attemptId, replacedTextPages=replacedTextPages)
            rows = db.execute(select(DocumentChunk.id, DocumentChunk.enrichment_attempt_id)
                .where(_revision(scope), older)).all()
            retiresBaseline = any(attempt is None for _, attempt in rows)
            if retiresBaseline:
                buildId, jobId = AdditiveRetirement._publishedBaseline(db, scope)
                payload = AdditiveRetirement._compile(
                    db, scope, and_(DocumentChunk.enrichment_attempt_id.is_(None), not_(older)))
        retired: frozenset[str] = frozenset(identity for identity, _ in rows)
        affected: frozenset[str] = frozenset(attempt for _, attempt in rows if attempt is not None)
        survivingAttempts = AdditivePublication.preparePublishedInputs(
            sessions, scope=scope, attemptIds=affected, excluding=retired,
        )
        baseline: _BaselineInput | None = None
        if retiresBaseline:
            key, checksum, byteCount = LexicalInputStorage().saveWithSize(
                jobId=jobId, revisionId=scope.job_result_id, payload=payload)
            baseline = _BaselineInput(buildId=buildId, key=key, checksum=checksum, byteCount=byteCount,
                payload=payload)
        return Retirement(attemptId=attemptId, scopeId=scopeId, replacedTextPages=replacedTextPages, rowIds=retired,
            baseline=baseline, attemptUnitCounts=tuple((identity, len(units)) for identity, units in survivingAttempts),
            survivingAttempts=survivingAttempts)

    @staticmethod
    def _compile(db: Session, scope: DocumentPublicationScope, rows: ColumnElement[bool]) -> LexicalInput:
        sections, chunks = AdditivePublication._readRows(db, scope, rows)
        return AdditivePublication.compileRows(scope=scope, sections=sections, chunks=chunks)

    @staticmethod
    def _publishedBaseline(db: Session, scope: DocumentPublicationScope) -> tuple[str, str]:
        document = db.scalar(select(Document).where(
            Document.document_id == scope.document_id, Document.current_job_result_id == scope.job_result_id,
            Document.status == "active",
        ))
        build = (db.get(LexicalBuild, document.current_indexing_build_id)
            if document is not None and document.current_indexing_build_id else None)
        result = db.get(JobResult, scope.job_result_id)
        if (build is None or build.state != "published" or build.revisionId != scope.job_result_id
                or result is None or not result.indexing_input_key):
            raise LexicalIndexError("The revision's baseline build is not published", isRetryable=True)
        return build.id, result.job_id

    @staticmethod
    def _switchBaseline(db: Session, *, scope: DocumentPublicationScope, baseline: _BaselineInput) -> None:
        """Bind the baseline build to its new frozen input, as a progressive republish does."""
        document = db.scalar(select(Document).where(Document.document_id == scope.document_id))
        build = db.get(LexicalBuild, baseline.buildId, with_for_update=True)
        if (document is None or document.current_indexing_build_id != baseline.buildId
                or build is None or build.state != "published"):
            raise LexicalIndexError("The baseline build changed after its retirement was prepared", isRetryable=True)
        # A rollback copy of the previous input may still be running.
        db.execute(select(func.pg_advisory_xact_lock(LegacyLexicalCopy.getRevisionLockIdentity(scope.job_result_id))))
        result: JobResult = db.scalars(select(JobResult).options(noload("*")).where(
            JobResult.id == scope.job_result_id).with_for_update(of=JobResult)).one()
        LexicalInputRetention.assertRetained(db, result, key=baseline.key)
        result.indexing_input_key = baseline.key
        result.indexing_input_checksum = baseline.checksum
        result.indexing_input_compiler = baseline.payload.compilerFingerprint
        result.indexing_input_bytes = baseline.byteCount
        persist_unit_metadata(db, storage=CorpusStorage.resolve_namespace(scope.namespace),
            document_id=scope.document_id, revision_id=scope.job_result_id, payload=baseline.payload,
            replace_existing=True)
        build.unitCount = len(baseline.payload.units)
        # Replacing the map units dropped their rollback tokens; copy the new input again.
        if build.legacyCopyState == "completed":
            build.legacyCopyState = "pending"

    @staticmethod
    def _settle(
        sessions: sessionmaker[Session], *, scope: DocumentPublicationScope, attemptId: str,
        buildIds: frozenset[str] | None,
    ) -> bool:
        """Make the native records of ``buildIds`` (all builds when None) equal the stored rows."""
        with sessions.begin() as db:
            publication = db.get(DocumentEnrichmentPublication, attemptId)
            if publication is None or publication.state != "published" or publication.cleanup_after is None:
                return True
            due = publication.cleanup_after
            document = db.scalar(select(Document).where(
                Document.document_id == scope.document_id, Document.current_job_result_id == scope.job_result_id,
                Document.status == "active",
            ))
            result = db.get(JobResult, scope.job_result_id)
            baseline: tuple[str, str | None, str | None] | None = (
                (document.current_indexing_build_id, result.indexing_input_key, result.indexing_input_checksum)
                if document is not None and result is not None and document.current_indexing_build_id else None
            )
            isCurrent = document is not None and result is not None
        # A revision that is no longer current loses its records with its document or build.
        if isCurrent:
            builds: list[tuple[str, tuple[LexicalUnit, ...]]] = []
            if baseline is not None and (buildIds is None or baseline[0] in buildIds):
                baselineId, inputKey, inputChecksum = baseline
                if not inputKey or not inputChecksum:
                    raise LexicalIndexError("The baseline build has no frozen input")
                builds.append((baselineId, LexicalInputStorage().load(key=inputKey, checksum=inputChecksum).units))
            attempts: frozenset[str] | None = buildIds
            if attempts is not None and baseline is not None:
                attempts = attempts - {baseline[0]}
            builds.extend(AdditivePublication.preparePublishedInputs(sessions, scope=scope, attemptIds=attempts))
            AdditiveRetirement._rewrite(sessions, scope=scope, builds=tuple(builds))
        with sessions.begin() as db:
            publication = db.get(DocumentEnrichmentPublication, attemptId, with_for_update=True)
            if publication is not None and publication.cleanup_after == due:
                publication.cleanup_after = None
        return True

    @staticmethod
    def _rewrite(
        sessions: sessionmaker[Session], *, scope: DocumentPublicationScope,
        builds: tuple[tuple[str, tuple[LexicalUnit, ...]], ...],
    ) -> None:
        if not builds:
            return
        lexicalScope, native = AdditivePublication._native(scope)
        try:
            indexUuid, epoch = LexicalCoordination(sessions).ensureIndex(
                scope=lexicalScope, native=native, updateWarmIndexRecency=False,
            )

            def checkServing() -> None:
                with sessions.begin() as db:
                    AdditivePublication.assertServing(db, lexicalScope, epoch=epoch, indexUuid=indexUuid)

            for buildId, units in builds:
                checkServing()
                if not native.deleteBuildExcept(buildId, tuple(unit.unitId for unit in units)):
                    raise LexicalIndexError("Retired native records were not all deleted", isRetryable=True)
                native.writeBuild(buildId=buildId, units=units, beforeBatch=checkServing)
                verifyBm25Build(native, buildId=buildId, units=units)
            if native.getIndexUuid() != indexUuid:
                raise LexicalIndexError("Retired records were rewritten in a replaced native index")
        finally:
            native.close()


def _sessions() -> sessionmaker[Session]:
    from shared.core.database_sync import get_sync_session_factory

    return get_sync_session_factory()


def _revision(scope: DocumentPublicationScope) -> ColumnElement[bool]:
    return and_(DocumentChunk.document_id == scope.document_id, DocumentChunk.job_result_id == scope.job_result_id)


def _lexicalScope(scope: DocumentPublicationScope) -> LexicalScope:
    return LexicalScope(ownerId=scope.user_id, namespace=scope.namespace)
