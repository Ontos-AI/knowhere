"""A completed attempt deletes the older rows of its unit and keeps each native build exact."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.orm import Session, sessionmaker

from shared.testing.contract_runtime import (
    PostgreSQLProcess,
    clear_application_modules,
    configure_contract_environment,
    get_contract_database_url,
    prepare_contract_storage,
)

_PAGES: int = 4


@pytest.fixture
def textBaseline(
    monkeypatch: pytest.MonkeyPatch, postgresql_proc: PostgreSQLProcess,
) -> Iterator[tuple[Engine, dict[str, Any]]]:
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
    from shared.models.database.lexicalcontrol import LexicalBackendControl
    from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
    from shared.models.database.user import User
    from shared.services.jobs.lifecycle.success_finalizer import SyncJobSuccessFinalizer
    from shared.services.retrieval.lexical import additivepublication
    from shared.services.retrieval.lexical.coordination import LexicalCoordination
    from shared.services.retrieval.lexical.copy_dispatch import LegacyCopyDispatch
    from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
    from shared.services.retrieval.lexical.scope import LexicalScope
    from shared.services.retrieval.lexical.worker import IndexingWorker

    engine: Engine = create_engine(make_url(get_contract_database_url()).set(drivername="postgresql+psycopg2"))
    sessions: sessionmaker[Session] = sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(additivepublication, "get_sync_session_factory", lambda: sessions)
    native: dict[str, Any] = {"writes": [], "deletes": []}
    lexicalScope = LexicalScope(ownerId="retire-user", namespace="retire-contract")
    with sessions.begin() as db:
        control = db.get(LexicalBackendControl, 1)
        if control is None:
            db.add(LexicalBackendControl(id=1, backend="opensearch", mode="serving", epoch=1))
        else:
            control.backend, control.mode, control.epoch = "opensearch", "serving", 1
        db.add(LexicalNamespaceIndex(id=lexicalScope.fingerprint, ownerId=lexicalScope.ownerId,
            namespace=lexicalScope.namespace, corpusKind="private", indexName="test-retire",
            indexUuid="test-retire-uuid", state="open"))
    monkeypatch.setattr(LexicalCoordination, "ensureIndex", lambda self, **options: ("test-retire-uuid", 1))
    monkeypatch.setattr(OpenSearchLexicalIndex, "getIndexUuid", lambda self: "test-retire-uuid")

    def writeBuild(self: OpenSearchLexicalIndex, *, buildId: str, units: tuple[Any, ...], **options: Any) -> None:
        native["writes"].append((buildId, sorted(unit.unitId for unit in units)))

    def deleteBuildExcept(self: OpenSearchLexicalIndex, buildId: str, unitIds: tuple[str, ...]) -> bool:
        native["deletes"].append((buildId, sorted(unitIds)))
        return True

    monkeypatch.setattr(OpenSearchLexicalIndex, "writeBuild", writeBuild)
    monkeypatch.setattr(OpenSearchLexicalIndex, "deleteBuildExcept", deleteBuildExcept)
    monkeypatch.setattr(OpenSearchLexicalIndex, "writePublishedManifest", lambda self, **options: None)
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
    native["writes"].clear()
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
    textBaseline: tuple[Engine, dict[str, Any]],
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
    assert native["deletes"][-1] == (baselineBuild, [])
    assert native["writes"][-1] == (baselineBuild, [])

    native["writes"].clear()
    native["deletes"].clear()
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
    assert [buildId for buildId, _ in native["deletes"]] == [firstAttempt]
    assert native["writes"][-1] == (firstAttempt, [])


def test_chapter_retires_only_the_page_text_it_owns_and_its_earlier_rows(
    textBaseline: tuple[Engine, dict[str, Any]],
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
    textBaseline: tuple[Engine, dict[str, Any]], monkeypatch: pytest.MonkeyPatch,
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
    textBaseline: tuple[Engine, dict[str, Any]], monkeypatch: pytest.MonkeyPatch,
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
    textBaseline: tuple[Engine, dict[str, Any]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    sessions: sessionmaker[Session] = sessionmaker(textBaseline[0], expire_on_commit=False)
    scope = _loadScope(sessions)

    def buildChapter() -> None:
        _publishChapter(sessions, scope, scopeId="p1-4", pages=range(1, 5), attemptId=str(uuid4()),
            chunks=[_refined("Chapter 1", "p1-4", [1, 2, 3, 4])])

    response = _searchWhile(monkeypatch, scope, sections=["p2", "p4"], change=buildChapter)

    assert [row["content"] for row in response["results"]] == ["refined Chapter 1"]


def test_agent_search_warns_when_nothing_replaced_its_pick(
    textBaseline: tuple[Engine, dict[str, Any]], monkeypatch: pytest.MonkeyPatch,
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
