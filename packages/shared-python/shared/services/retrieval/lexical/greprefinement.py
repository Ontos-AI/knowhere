"""Prepare the exact post-retirement contributions before a refinement can commit."""

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy.orm import Session, sessionmaker

from shared.core.config import settings
from shared.services.retrieval.lexical.additivepublication import AdditivePublication
from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepindex.bm25verification import verifyBm25Build
from shared.services.retrieval.lexical.grepindex.lifecycle import GrepLifecycle
from shared.services.retrieval.lexical.grepindex.writer import GrepWriter
from shared.services.retrieval.lexical.grepinput import GrepSource
from shared.services.retrieval.lexical.grepcandidate import GrepCandidate
from shared.services.retrieval.lexical.greppublication import GrepPublication
from shared.services.retrieval.lexical.unit import LexicalUnit
from shared.services.retrieval.publication_models import DocumentPublicationScope


@contextmanager
def prepareGrepRefinement(
    sessions: sessionmaker[Session], *, scope: DocumentPublicationScope, attemptId: str,
    retired: frozenset[str], survivors: tuple[tuple[str, str | None, tuple[LexicalUnit, ...]], ...],
) -> Iterator[GrepPublication]:
    """The original writer and crash recovery both pass through this check."""
    units = AdditivePublication._prepareUnits(sessions, scope, attemptId, state="writing")
    lexicalScope, native = AdditivePublication._native(scope)
    try:
        with sessions.begin() as db:
            attempt = AdditivePublication._load(db, scope, attemptId)
            if (attempt is None or attempt.state != "writing" or not attempt.index_uuid
                    or attempt.expected_index_count != len(units)):
                raise LexicalIndexError("Missing BM25 refinement receipt", isRetryable=True)
            indexUuid = attempt.index_uuid
        with GrepLifecycle(sessions).acquire(scope=lexicalScope, native=native, kind="write") as lease:
            def ensureCurrent() -> None:
                with sessions.begin() as db:
                    pending = AdditivePublication._load(db, scope, attemptId)
                    if (pending is None or pending.state != "writing" or pending.index_uuid != indexUuid
                            or not AdditivePublication._isCurrent(db, scope)):
                        raise LexicalIndexError("Grep refinement lost its publication authority")
                    AdditivePublication.assertServing(db, lexicalScope, epoch=lease.epoch, indexUuid=indexUuid)
                    GrepLifecycle.requireLease(db, lease)

            ensureCurrent()
            contributions: dict[GrepSource, tuple[LexicalUnit, ...]] = {
                GrepSource(lexicalScope, scope.document_id, scope.job_result_id, identity, attempt): body
                for identity, attempt, body in ((attemptId, attemptId, units), *survivors)
            }
            with sessions.begin() as db:
                rows = GrepSource.readContributions(db, tuple(contributions), excluding=retired)
            candidates: tuple[GrepCandidate, ...] = tuple(
                GrepCandidate.compile(source, rows[source], body) for source, body in contributions.items()
            )
            publication: GrepPublication = GrepPublication.reserve(sessions, lease=lease, candidates=candidates,
                                                   ownerToken=attemptId, bm25IndexUuid=indexUuid)
            writer = GrepWriter(lease.native, indexUuid=lease.indexUuid,
                                maximumBulkBytes=settings.KNOWHERE_OPENSEARCH_BULK_MAXIMUM_BYTES)
            for candidate in candidates:
                writer.writeBuild(candidate.build, beforeBatch=ensureCurrent)
            verifyBm25Build(native, buildId=attemptId, units=units)
            if native.getIndexUuid() != indexUuid:
                raise LexicalIndexError("Refinement BM25 identity changed", isRetryable=True)
            yield publication
    finally:
        native.close()
