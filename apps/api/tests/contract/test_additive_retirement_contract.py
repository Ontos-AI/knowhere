"""A completed attempt deletes the older rows of its unit and keeps each native build exact."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import Session, sessionmaker

from shared.testing.contract_runtime import (
    PostgreSQLProcess,
    clear_application_modules,
    configure_contract_environment,
    get_contract_database_url,
    prepare_contract_storage,
)
from tests.support.paired_publication import PairedIndexes

_PAGES: int = 4


@pytest.fixture
def textBaseline(
    monkeypatch: pytest.MonkeyPatch, postgresql_proc: PostgreSQLProcess,
) -> Iterator[tuple[Engine, PairedIndexes]]:
    """Publish a progressive page-text baseline on a stubbed OpenSearch index."""
    configure_contract_environment(monkeypatch, postgresql_proc)
    monkeypatch.setenv("KNOWHERE_LEXICAL_BACKEND", "opensearch")
    monkeypatch.setenv("KNOWHERE_OPENSEARCH_URL", "http://127.0.0.1:9")
    clear_application_modules()
    asyncio.run(prepare_contract_storage())
    from shared.services.webhook import qstash_publisher

    class QuietPublisher:
        def publish_event(self, eventId: str) -> None:
            return None

        def close(self) -> None:
            return None

    monkeypatch.setattr(qstash_publisher, "QStashWebhookPublisher", QuietPublisher)
    from shared.models.database.job import Job
    from shared.models.database.user import User
    from shared.services.jobs.lifecycle.success_finalizer import SyncJobSuccessFinalizer
    from shared.services.retrieval.lexical import additivepublication
    from shared.services.retrieval.lexical.copy_dispatch import LegacyCopyDispatch
    from shared.services.retrieval.lexical.scope import LexicalScope
    from shared.services.retrieval.lexical.worker import IndexingWorker

    engine: Engine = create_engine(make_url(get_contract_database_url()).set(drivername="postgresql+psycopg2"))
    sessions: sessionmaker[Session] = sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(additivepublication, "get_sync_session_factory", lambda: sessions)
    native: PairedIndexes = PairedIndexes()
    native.install(monkeypatch, sessions, LexicalScope(ownerId="retire-user", namespace="retire-contract"))
    monkeypatch.setattr(LegacyCopyDispatch, "submit", staticmethod(lambda _buildId: False))

    jobId: str = f"retire-{uuid4().hex[:12]}"
    with Session(engine) as session:
        session.add(User(id="retire-user", name="Retire contract", email="retire@example.invalid"))
        session.flush()
        session.add(Job(job_id=jobId, user_id="retire-user", job_type="document_ingestion",
            source_type="file", status="running", webhook_enabled=False,
            job_metadata={"document_id": "doc_retire", "namespace": "retire-contract",
                "source_file_name": "report.pdf", "parse_track": "page_memory",
                "ingestion_mode": "progressive"}))
        session.commit()
        result = SyncJobSuccessFinalizer().finalize(session, job_id=jobId,
            result_s3_key="results/retire.zip", checksum="c" * 64, zip_size=1,
            chunks=[{"chunk_id": f"m0-p{page}", "type": "page", "content": f"page {page} text",
                "path": f"report.pdf/p{page}", "metadata": {"scope_id": f"p{page}-{page}",
                "enrichment_state": "text", "page_nums": [page]}} for page in range(1, _PAGES + 1)],
            stored_count=_PAGES, delivery_mode="url", section_summaries=None)
        assert result.response.should_commit()
        session.commit()
    assert IndexingWorker(sessionFactory=sessions).run(jobId, initialOnly=True) == "completed"
    native.writes.clear()
    try:
        yield engine, native
    finally:
        engine.dispose()


def _publish(
    sessions: sessionmaker[Session], scope: Any, *, scopeId: str, attemptId: str, chunks: list[dict[str, Any]],
) -> None:
    from shared.services.retrieval.lexical.additivepublication import AdditivePublication
    from shared.services.retrieval.lexical.additiveretirement import AdditiveRetirement

    with sessions.begin() as db:
        AdditivePublication.storeBody(db, scope=scope, scopeId=scopeId, attemptId=attemptId, chunks=chunks)
    AdditivePublication.writeIndex(scope=scope, attemptId=attemptId)
    with AdditiveRetirement.retiring(scope=scope, attemptId=attemptId, scopeId=scopeId) as retirement:
        with sessions.begin() as db:
            assert AdditiveRetirement.complete(db, scope=scope, attemptId=attemptId, retirement=retirement)


def _publishChapter(
    sessions: sessionmaker[Session], scope: Any, *, scopeId: str, pages: range, attemptId: str,
    chunks: list[dict[str, Any]],
) -> None:
    """Publish a chapter's rows, recording first the text page rows of the pages it owns."""
    from shared.models.database.job_result import JobResult
    from shared.services.jobs.page_units import with_unit_text_pages

    with sessions.begin() as db:
        result = db.get(JobResult, scope.job_result_id)
        assert result is not None
        result.document_metadata = with_unit_text_pages(
            result.document_metadata, scope_id=scopeId, pages=frozenset(pages))
    _publish(sessions, scope, scopeId=scopeId, attemptId=attemptId, chunks=chunks)


def _servedRows(sessions: sessionmaker[Session], scope: Any) -> list[tuple[str, str]]:
    """Each row of the revision as (attempt id, or "" for the baseline; chunk path)."""
    from shared.models.database.document import DocumentChunk

    with sessions.begin() as db:
        return sorted((row.enrichment_attempt_id or "", str(row.source_chunk_path)) for row in db.scalars(
            select(DocumentChunk).where(DocumentChunk.job_result_id == scope.job_result_id)))


def test_chapters_replace_page_text_then_a_republish_replaces_its_chapter(
    textBaseline: tuple[Engine, PairedIndexes],
) -> None:
    from shared.models.database.document import Document, DocumentMapUnit
    from shared.models.database.document_enrichment_publication import DocumentEnrichmentPublication
    from shared.models.database.job_result import JobResult
    from shared.models.database.lexicalbuild import LexicalBuild

    engine, native = textBaseline
    sessions: sessionmaker[Session] = sessionmaker(engine, expire_on_commit=False)
    scope = _loadScope(sessions)
    with sessions.begin() as db:
        baselineBuild: str = str(db.scalars(select(Document)).one().current_indexing_build_id)
        result = db.get(JobResult, scope.job_result_id)
        assert result is not None
        firstInputKey = result.indexing_input_key
        assert db.get(LexicalBuild, baselineBuild).unitCount == _PAGES  # type: ignore[union-attr]

    firstAttempt, secondAttempt = str(uuid4()), str(uuid4())
    _publishChapter(sessions, scope, scopeId="p1-2", pages=range(1, 3), attemptId=firstAttempt,
        chunks=[_refined("Chapter 1", "p1-2", [1, 2])])
    _publishChapter(sessions, scope, scopeId="p3-4", pages=range(3, 5), attemptId=secondAttempt,
        chunks=[_refined("Chapter 3", "p3-4", [3, 4])])
    # Every page row is gone; only the chapters are served.
    assert _servedRows(sessions, scope) == sorted([
        (firstAttempt, "report.pdf/Chapter 1"), (secondAttempt, "report.pdf/Chapter 3"),
    ])
    with sessions.begin() as db:
        build = db.get(LexicalBuild, baselineBuild)
        result = db.get(JobResult, scope.job_result_id)
        assert build is not None and result is not None
        # The zero-unit baseline still has a frozen input, so a rebuild restores nothing.
        assert build.unitCount == 0
        assert result.indexing_input_key and result.indexing_input_key != firstInputKey
        assert not db.scalars(select(DocumentMapUnit).where(
            DocumentMapUnit.job_result_id == scope.job_result_id)).all()
        first = db.get(DocumentEnrichmentPublication, firstAttempt)
        assert first is not None and first.state == "published" and first.cleanup_after is None
    assert native.deletes[-1] == (baselineBuild, [])
    assert native.writes[-1] == (baselineBuild, [])

    native.writes.clear()
    native.deletes.clear()
    fineAttempt = str(uuid4())
    _publish(sessions, scope, scopeId="p1-2", attemptId=fineAttempt,
        chunks=[_refined("Chapter 1/Part", "p1-2", [1, 2])])
    assert _servedRows(sessions, scope) == sorted([
        (secondAttempt, "report.pdf/Chapter 3"), (fineAttempt, "report.pdf/Chapter 1/Part"),
    ])
    with sessions.begin() as db:
        first = db.get(DocumentEnrichmentPublication, firstAttempt)
        assert first is not None and first.expected_index_count == 0
    # Only the replaced chapter's build lost a unit.
    assert [buildId for buildId, _ in native.deletes] == [firstAttempt]
    assert native.writes[-1] == (firstAttempt, [])


def test_chapter_retires_only_the_page_text_it_owns_and_its_earlier_rows(
    textBaseline: tuple[Engine, PairedIndexes],
) -> None:
    sessions: sessionmaker[Session] = sessionmaker(textBaseline[0], expire_on_commit=False)
    scope = _loadScope(sessions)

    # The chapter's scope id equals that of page 3's row, but page 3 belongs to
    # an earlier chapter: it owns page 2 alone.
    _publishChapter(sessions, scope, scopeId="p3-3", pages=range(2, 3), attemptId=str(uuid4()),
        chunks=[_refined("Chapter/First", "p3-3", [2, 3])])
    laterAttempt = str(uuid4())
    _publishChapter(sessions, scope, scopeId="p3-3", pages=range(2, 3), attemptId=laterAttempt,
        chunks=[_refined("Chapter/Second", "p3-3", [2, 3])])

    assert _servedRows(sessions, scope) == sorted([
        ("", "report.pdf/p1"), ("", "report.pdf/p3"), ("", "report.pdf/p4"),
        (laterAttempt, "report.pdf/Chapter/Second"),
    ])


def _refined(section: str, scopeId: str, pages: list[int]) -> dict[str, Any]:
    return {"chunk_id": section, "type": "page", "path": f"report.pdf/{section}", "content": f"refined {section}",
        "metadata": {"scope_id": scopeId, "enrichment_state": "refined", "page_nums": pages}}


def _loadScope(sessions: sessionmaker[Session]) -> Any:
    from shared.models.database.document import Document
    from shared.services.retrieval.publication_models import DocumentPublicationScope

    with sessions.begin() as db:
        document = db.scalars(select(Document)).one()
        return DocumentPublicationScope(user_id=document.user_id, namespace=document.namespace,
            document_id=document.document_id, job_result_id=str(document.current_job_result_id),
            source_file_name=document.source_file_name)


def test_refinement_rewrites_only_affected_attempts_with_their_own_counts(
    textBaseline: tuple[Engine, PairedIndexes],
) -> None:
    from shared.models.database.document import DocumentChunk
    from shared.models.database.document_enrichment_publication import DocumentEnrichmentPublication
    from shared.services.retrieval.publication_models import DocumentPublicationScope

    engine, native = textBaseline
    sessions: sessionmaker[Session] = sessionmaker(engine, expire_on_commit=False)
    scope: DocumentPublicationScope = _loadScope(sessions)
    first, second, unrelated, fine = (str(uuid4()) for _ in range(4))
    _publish(sessions, scope, scopeId="first", attemptId=first,
             chunks=[_refined("First", "first", [1, 2]), _refined("Keep", "first", [3, 4])])
    _publish(sessions, scope, scopeId="second", attemptId=second, chunks=[_refined("Second", "second", [1, 2])])
    # Earlier releases published every chapter in one attempt, and those rows keep
    # their own chapter scopes. Both attempts cover the same chapter. Only the first
    # also owns a second chapter that must survive the refinement.
    chapters: dict[str, str] = {
        "report.pdf/First": "p1-2", "report.pdf/Keep": "p3-4", "report.pdf/Second": "p1-2",
    }
    with sessions.begin() as db:
        for row in db.scalars(select(DocumentChunk).where(DocumentChunk.enrichment_attempt_id.in_((first, second)))):
            row.chunk_metadata = {**(row.chunk_metadata or {}), "scope_id": chapters[str(row.source_chunk_path)]}
    _publish(sessions, scope, scopeId="other", attemptId=unrelated, chunks=[_refined("Other", "other", [4])])
    native.deletes.clear()
    _publish(sessions, scope, scopeId="p1-2", attemptId=fine, chunks=[_refined("Fine", "p1-2", [1, 2])])
    assert {identity: len(units) for identity, units in native.deletes} == {first: 1, second: 0}
    publication = DocumentEnrichmentPublication
    with sessions.begin() as db:
        counts: dict[str, int | None] = dict(db.execute(select(publication.id, publication.expected_index_count)
            .where(publication.job_result_id == scope.job_result_id)).tuples().all())
        assert counts == {first: 1, second: 0, unrelated: 1, fine: 1}


def test_refinement_finishes_although_others_commit_during_every_concurrent_preparation(
    textBaseline: tuple[Engine, PairedIndexes], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager

    from shared.services.retrieval.lexical.additiveretirement import AdditiveRetirement
    from shared.services.retrieval.lexical.greppublication import GrepPublication

    engine, _ = textBaseline
    sessions: sessionmaker[Session] = sessionmaker(engine, expire_on_commit=False)
    scope: Any = _loadScope(sessions)
    mine: str = str(uuid4())
    serialized = AdditiveRetirement._serialized
    reserve = GrepPublication.reserve.__func__
    isLocked: bool = False
    rivals: list[str] = []

    @contextmanager
    def track(scope: Any) -> Iterator[None]:
        nonlocal isLocked
        with serialized(scope):
            isLocked = True
            try:
                yield
            finally:
                isLocked = False

    def reserveThenLose(cls: type[GrepPublication], *args: Any, ownerToken: str, **options: Any) -> GrepPublication:
        publication: GrepPublication = reserve(cls, *args, ownerToken=ownerToken, **options)
        # Another chapter can commit whenever this one prepares without the document lock.
        if ownerToken == mine and not isLocked:
            rivals.append(str(uuid4()))
            target: str = f"rival-{len(rivals)}"
            _publish(sessions, scope, scopeId=target, attemptId=rivals[-1], chunks=[_refined(target, target, [4])])
        return publication

    monkeypatch.setattr(AdditiveRetirement, "_serialized", staticmethod(track))
    monkeypatch.setattr(GrepPublication, "reserve", classmethod(reserveThenLose))
    _publishChapter(sessions, scope, scopeId="p1-2", pages=range(1, 3), attemptId=mine,
                    chunks=[_refined("Mine", "p1-2", [1, 2])])
    assert rivals
    assert {attempt for attempt, _ in _servedRows(sessions, scope)} == {"", mine, *rivals}


def test_history_reads_only_selected_attempts_and_preserves_each_tree(
    textBaseline: tuple[Engine, PairedIndexes], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shared.core.config import settings
    from shared.models.database.document import DocumentChunk, DocumentSection
    from shared.models.database.document_enrichment_publication import DocumentEnrichmentPublication
    from shared.services.retrieval.lexical import enrichments
    from shared.services.retrieval.lexical.additivepublication import AdditivePublication
    from shared.services.retrieval.lexical.error import LexicalIndexError
    from shared.services.retrieval.lexical.unit import LexicalUnit
    from shared.services.retrieval.publication_models import DocumentPublicationScope

    engine, _ = textBaseline
    sessions: sessionmaker[Session] = sessionmaker(engine, expire_on_commit=False)
    scope: DocumentPublicationScope = _loadScope(sessions)
    keys: dict[str, str] = dict(document_id=scope.document_id, job_result_id=scope.job_result_id,
                                user_id=scope.user_id, namespace=scope.namespace)
    identities: tuple[str, ...] = tuple(f"history-{i:03}" for i in range(100))
    with sessions.begin() as db:
        db.add(DocumentSection(**keys, section_id="history", section_path="History", section_title="History"))
        db.flush()
        for title in ("First", "Second"):
            db.add(DocumentSection(**keys, section_id=title, parent_section_id="history",
                                   section_path=f"History / {title}", section_title=title))
        for identity in (*identities, "failed", "writing"):
            db.add(DocumentEnrichmentPublication(**keys, id=identity, scope_id="shared",
                                                 state="published" if identity in identities else identity))
        db.flush()
        for i, identity in enumerate((*identities[:-1], "failed", "writing")):
            # Deliberately share section and path identities across attempts.
            title: str = "First" if i % 2 else "Second"
            db.add(DocumentChunk(**keys, id=identity, enrichment_attempt_id=identity, chunk_id=identity,
                                 source_chunk_path=f"History/{title}", section_id=title, content=f"marker{i}"))

    statements: list[str] = []

    def countReads(connection: object, cursor: object, statement: str, *args: object) -> None:
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", countReads)
    try:
        history: dict[str, tuple[LexicalUnit, ...]] = dict(
            AdditivePublication.preparePublishedInputs(sessions, scope=scope)
        )
        assert len(statements) == 3  # Inventory, all selected bodies and their ancestors.
        statements.clear()
        assert not AdditivePublication.preparePublishedInputs(sessions, scope=scope, attemptIds=frozenset())
        assert not statements
    finally:
        event.remove(engine, "before_cursor_execute", countReads)
    assert tuple(history) == identities
    assert history[identities[-1]] == ()
    for identity in (identities[0], identities[1], identities[-2]):
        assert history[identity] == AdditivePublication._prepareUnits(sessions, scope, identity, state="published")
    selected: frozenset[str] = frozenset(identities[:3])
    remaining = AdditivePublication.preparePublishedInputs(
        sessions, scope=scope, attemptIds=selected, excluding=frozenset({identities[1]}),
    )
    assert dict(remaining) == {identity: () if identity == identities[1] else history[identity] for identity in selected}
    with pytest.raises(LexicalIndexError, match="no longer published"):
        AdditivePublication.preparePublishedInputs(sessions, scope=scope, attemptIds=frozenset({"failed"}))
    for target, name, limit in (
        (settings, "KNOWHERE_OPENSEARCH_BULK_MAXIMUM_BYTES", 128),
        (enrichments, "_MAXIMUM_ROWS", 10),
    ):
        with monkeypatch.context() as patch:
            patch.setattr(target, name, limit)
            statements.clear()
            event.listen(engine, "before_cursor_execute", countReads)
            try:
                assert dict(AdditivePublication.preparePublishedInputs(sessions, scope=scope)) == history
                assert 3 < len(statements) < len(identities)
            finally:
                event.remove(engine, "before_cursor_execute", countReads)


@pytest.mark.parametrize("isWholeFile", [False, True], ids=["scope", "whole-file"])
def test_interrupted_recovery_rejects_wrong_identity_and_allows_retry(
    textBaseline: tuple[Engine, PairedIndexes], monkeypatch: pytest.MonkeyPatch, isWholeFile: bool,
) -> None:
    from shared.core.config import settings
    from shared.models.database.document import Document, DocumentChunk, DocumentScopeEnrichment
    from shared.models.database.document_enrichment_publication import DocumentEnrichmentPublication
    from shared.models.database.grepbuild import GrepBuildReceipt
    from shared.models.database.job_result import JobResult
    from shared.models.schemas.progressive_ingestion import ProgressiveIngestionState
    from shared.services.jobs.lifecycle import scope_enrichments
    from shared.services.jobs.page_units import with_unit_text_pages
    from shared.services.jobs.progressive_ingestion import read_progressive_state, write_progressive_state
    from shared.services.jobs.progressive_stages import claim_progressive_stage
    from shared.services.jobs.whole_file_enrichment import WholeFileEnrichment
    from shared.services.retrieval.lexical.additivepublication import AdditivePublication
    from shared.services.retrieval.lexical.additivevisibility import AdditiveVisibility
    from shared.services.retrieval.lexical.error import LexicalIndexError
    from shared.services.retrieval.lexical.grepindex.writer import GrepWriter
    from shared.services.retrieval.publication_models import WHOLE_DOCUMENT_SCOPE_ID, DocumentPublicationScope
    from shared.utils.utc_now import utc_now_naive

    engine, native = textBaseline
    sessions: sessionmaker[Session] = sessionmaker(engine, expire_on_commit=False)
    scope: DocumentPublicationScope = _loadScope(sessions)
    scopeId: str = WHOLE_DOCUMENT_SCOPE_ID if isWholeFile else "p1-1"
    with sessions.begin() as db:
        baseline: GrepBuildReceipt = db.scalars(select(GrepBuildReceipt)).one()
        if isWholeFile:
            monkeypatch.setattr(type(settings), "TASK_TIME_LIMIT_SECONDS", 0)
            db.scalars(select(Document)).one().parse_track = "chunk"
            db.scalars(select(JobResult)).one().document_metadata = {"enrichment_status": "text", "progressive": {}}
        else:
            scope_enrichments.write_page_scopes(
                db, document_id=scope.document_id, job_result_id=scope.job_result_id, scopes={scopeId: (1, 1)},
            )
            result = db.scalars(select(JobResult)).one()
            result.document_metadata = with_unit_text_pages(
                result.document_metadata, scope_id=scopeId, pages=frozenset({1}),
            )

    def startAttempt(expectedState: str) -> str:
        with sessions.begin() as db:
            if isWholeFile:
                result: JobResult = db.scalars(select(JobResult)).one()
                state: ProgressiveIngestionState | None = read_progressive_state(result.document_metadata)
                assert state is not None and state.stages.get("finalization", {}).get("status", "pending") == expectedState
                scope_enrichments.mark_chunk_final_queued(state)
                result.document_metadata = write_progressive_state(result.document_metadata, state)
                db.flush()
                token: str | None = claim_progressive_stage(db=db, job_result_id=scope.job_result_id, stage_name="finalization")
                assert token
            else:
                claimed: DocumentScopeEnrichment = db.scalars(select(DocumentScopeEnrichment).where(
                    DocumentScopeEnrichment.scope_id == scopeId,
                )).one()
                assert claimed.state == expectedState
                claimed.state = "queued"
                db.flush()
                token = str(uuid4())
                assert scope_enrichments.claim_scope_enrichment(
                    db, job_result_id=scope.job_result_id, scope_id=scopeId, claim_generation=token, now=utc_now_naive(),
                ) == scope.document_id
            AdditivePublication.storeBody(db, scope=scope, scopeId=scopeId, attemptId=token, chunks=[
                {"chunk_id": "new", "type": "text", "path": "report.pdf/Updated", "content": "New body"},
            ])
        AdditivePublication.writeIndex(scope=scope, attemptId=token)
        return token

    def recover(token: str) -> None:
        if isWholeFile:
            assert WholeFileEnrichment.recoverInterrupted(scope)
        else:
            scope_enrichments._recover_interrupted_scope(scope.job_result_id, scopeId, token)

    def loseAcknowledgement(*args: object, **options: object) -> None:
        raise LexicalIndexError("Grep acknowledgement lost", isRetryable=True, hasUnknownOutcome=True)

    first: str = startAttempt("pending" if isWholeFile else "coarse")
    with monkeypatch.context() as interrupted:
        interrupted.setattr(GrepWriter, "writeBuild", loseAcknowledgement)
        with pytest.raises(LexicalIndexError, match="Grep acknowledgement lost"):
            recover(first)
    with sessions.begin() as db:
        assert db.scalar(select(DocumentEnrichmentPublication.state).where(
            DocumentEnrichmentPublication.id == first,
        )) == "writing"

    # A complete count still cannot authorize retirement of the original rows.
    native.units[first] = (native.units[first][0].model_copy(update={"unitId": "wrong-unit"}),)
    assert AdditivePublication.hasCompleteIndex(scope=scope, attemptId=first)
    recover(first)
    with sessions.begin() as db:
        failed: DocumentEnrichmentPublication | None = db.get(DocumentEnrichmentPublication, first)
        assert failed is not None and failed.state == "failed" and failed.cleanup_after is not None
        assert first not in native.units
        assert db.scalars(select(GrepBuildReceipt.id).where(GrepBuildReceipt.state == "published")).one() == baseline.id
        assert list(db.scalars(select(DocumentChunk.enrichment_attempt_id).where(
            AdditiveVisibility.allowsChunk(),
        ))) == [None] * _PAGES

    retry: str = startAttempt("failed")
    assert retry != first
    # A delayed failure from the earlier attempt cannot settle the new owner.
    if isWholeFile:
        assert not WholeFileEnrichment.settle(scope, first, succeeded=False)
    else:
        scope_enrichments.mark_scope_enrichment_failed(
            job_result_id=scope.job_result_id, scope_id=scopeId, claim_generation=first,
        )
    recover(retry)
    with sessions.begin() as db:
        assert db.scalar(select(DocumentEnrichmentPublication.state).where(
            DocumentEnrichmentPublication.id == retry,
        )) == "published"
        receipts: list[GrepBuildReceipt] = list(db.scalars(select(GrepBuildReceipt).where(
            GrepBuildReceipt.state == "published",
        )))
        assert {row.attemptId: row.expectedCount for row in receipts} == {None: 0 if isWholeFile else _PAGES - 1, retry: 1}
        assert all(row.verifiedAt is not None and row.ownerToken == retry for row in receipts)


def _searchWhile(
    monkeypatch: pytest.MonkeyPatch, scope: Any, *, sections: list[str], change: Callable[[], None],
) -> dict[str, Any]:
    """Run one agent search that reads and picks ``sections``; ``change`` runs before it returns."""
    from shared.core.database import get_db_context
    from shared.services.ai.retrieval_ledger import cleanup_retrieval_ledger, init_retrieval_ledger
    from shared.services.retrieval.agent_explore.dispatch import dispatch_tool_call
    from shared.services.retrieval.agent_explore.evidence_pool import EvidencePool
    from shared.services.retrieval.agent_explore.types import EpisodeResult
    from shared.services.retrieval.execution.route_types import RetrievalRouteContext
    from shared.services.retrieval.execution.routes import _run_agent_explore_route

    class ReadThenPickHarness:
        async def run_episode(self, **options: Any) -> EpisodeResult:
            pool = EvidencePool()
            pool.begin_round()
            result = await dispatch_tool_call("corpus.read",
                {"refs": [{"document_id": scope.document_id, "section_path": path} for path in sections]},
                db_factory=options["db_factory"], user_id=options["user_id"], namespace=options["namespace"],
                query=options["query"])
            assert result.error is None, result.error
            candidates = pool.issue("corpus.read", result)
            pool.begin_round()
            assert len(pool.apply_pick([candidate.handle for candidate in candidates]).added) == len(sections)
            await asyncio.to_thread(change)
            return EpisodeResult(pool=list(pool.entries))

    monkeypatch.setattr("shared.services.retrieval.agent_explore.harness.resolve_harness",
        lambda **options: ReadThenPickHarness())

    async def search() -> dict[str, Any]:
        from shared.core.database import engine as asyncEngine

        init_retrieval_ledger()
        try:
            async with get_db_context() as db:
                outcome = await _run_agent_explore_route(RetrievalRouteContext(
                    db=db, user_id=scope.user_id, namespace=scope.namespace, query="page text", top_k=3,
                    exclude_document_ids=[], exclude_sections=[], allowed_chunk_types=None, chunk_types=None,
                    signal_paths=None, filter_mode="delete", rerank=False, threshold=0.0,
                    internal_recall_k=None, effective_recall_k=3, use_agentic=True, include_images=False,
                ))
            return outcome.response
        finally:
            cleanup_retrieval_ledger()
            await asyncEngine.dispose()

    return asyncio.run(search())


def _publishedIds(sessions: sessionmaker[Session], scope: Any, *, scopeId: str) -> set[str]:
    from shared.models.database.document import DocumentChunk

    with sessions.begin() as db:
        return {row.chunk_id for row in db.scalars(select(DocumentChunk).where(
            DocumentChunk.job_result_id == scope.job_result_id)) if (row.chunk_metadata or {})["scope_id"] == scopeId}


def test_agent_search_returns_the_rows_that_replaced_its_picks(
    textBaseline: tuple[Engine, PairedIndexes], monkeypatch: pytest.MonkeyPatch,
) -> None:
    sessions: sessionmaker[Session] = sessionmaker(textBaseline[0], expire_on_commit=False)
    scope = _loadScope(sessions)
    # Both chapters hold page 2, so pages alone would also bring in Chapter 2.
    _publishChapter(sessions, scope, scopeId="p1-2", pages=range(1, 3), attemptId=str(uuid4()),
        chunks=[_refined("Chapter 1", "p1-2", [1, 2])])
    _publishChapter(sessions, scope, scopeId="p2-4", pages=range(3, 5), attemptId=str(uuid4()),
        chunks=[_refined("Chapter 2", "p2-4", [2, 3, 4])])

    def refine() -> None:
        _publish(sessions, scope, scopeId="p1-2", attemptId=str(uuid4()), chunks=[
            _refined("Chapter 1/Intro", "p1-2", [1]), _refined("Chapter 1/Method", "p1-2", [1, 2])])

    response = _searchWhile(monkeypatch, scope, sections=["Chapter 1"], change=refine)

    assert [row["content"] for row in response["results"]] == ["refined Chapter 1/Intro", "refined Chapter 1/Method"]
    served = _publishedIds(sessions, scope, scopeId="p1-2")
    assert {ref["chunk_id"] for ref in response["referenced_chunks"]} == served
    evidence = "\n".join(part["text"] for part in response["evidence"])
    assert "report.pdf / Chapter 1]" in evidence
    assert "refined Chapter 1/Intro" in evidence and "refined Chapter 1/Method" in evidence
    pool = response["decision_trace"][-1]["result"]["evidence_pool"]
    assert {chunkId for entry in pool for chunkId in entry["chunk_ids"]} == served


def test_agent_search_follows_page_text_into_its_new_chapter_once(
    textBaseline: tuple[Engine, PairedIndexes], monkeypatch: pytest.MonkeyPatch,
) -> None:
    sessions: sessionmaker[Session] = sessionmaker(textBaseline[0], expire_on_commit=False)
    scope = _loadScope(sessions)

    def buildChapters() -> None:
        _publishChapter(sessions, scope, scopeId="p1-1", pages=range(1, 2), attemptId=str(uuid4()),
            chunks=[_refined("Chapter 1", "p1-1", [1])])
        _publishChapter(sessions, scope, scopeId="p2-4", pages=range(2, 5), attemptId=str(uuid4()),
            chunks=[_refined("Chapter 2", "p2-4", [2, 3, 4])])

    response = _searchWhile(monkeypatch, scope, sections=["p3"], change=buildChapters)

    # The refined chapter that now holds the picked page is shown whole.
    assert [(row["section_path"], row["content"]) for row in response["results"]] == [
        ("Chapter 2", "refined Chapter 2")]
    evidence = "\n".join(part["text"] for part in response["evidence"])
    assert "report.pdf / Chapter 2]" in evidence and "refined Chapter 2" in evidence


def test_agent_search_shows_one_replacement_of_two_picks_once(
    textBaseline: tuple[Engine, PairedIndexes], monkeypatch: pytest.MonkeyPatch,
) -> None:
    sessions: sessionmaker[Session] = sessionmaker(textBaseline[0], expire_on_commit=False)
    scope = _loadScope(sessions)

    def buildChapter() -> None:
        _publishChapter(sessions, scope, scopeId="p1-4", pages=range(1, 5), attemptId=str(uuid4()),
            chunks=[_refined("Chapter 1", "p1-4", [1, 2, 3, 4])])

    response = _searchWhile(monkeypatch, scope, sections=["p2", "p4"], change=buildChapter)

    assert [row["content"] for row in response["results"]] == ["refined Chapter 1"]


def test_agent_search_warns_when_nothing_replaced_its_pick(
    textBaseline: tuple[Engine, PairedIndexes], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from loguru import logger
    from shared.models.database.document import Document

    sessions: sessionmaker[Session] = sessionmaker(textBaseline[0], expire_on_commit=False)
    scope = _loadScope(sessions)

    def archive() -> None:
        with sessions.begin() as db:
            db.scalars(select(Document)).one().status = "archived"

    warnings: list[str] = []
    sink = logger.add(lambda message: warnings.append(message.record["message"]), level="WARNING")
    try:
        response = _searchWhile(monkeypatch, scope, sections=["p3"], change=archive)
    finally:
        logger.remove(sink)

    assert response["results"] == []
    assert [message for message in warnings if "lost picked chunks" in message] == [
        f"retrieval agent_explore lost picked chunks: lost=1 picked=1 documents=['{scope.document_id}']"]
