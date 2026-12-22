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

    from contextlib import contextmanager
    from shared.services.retrieval.lexical import additiveretirement, greprefinement, worker
    from shared.services.retrieval.lexical.grepindex.lifecycle import GrepIndexLease, GrepLifecycle
    from shared.services.retrieval.lexical.grepindex.writer import GrepWriter

    @contextmanager
    def acquireGrep(self: GrepLifecycle, *, scope: LexicalScope, native: OpenSearchLexicalIndex,
                    kind: Any) -> Iterator[GrepIndexLease[OpenSearchLexicalIndex]]:
        yield GrepIndexLease("stub", scope.fingerprint, native, "grep-uuid", "cluster", 1, kind)

    # This fixture replaces both native services. The publication and its row fences stay real.
    monkeypatch.setattr(GrepLifecycle, "acquire", acquireGrep)
    monkeypatch.setattr(GrepLifecycle, "requireLease", staticmethod(lambda db, lease: None))
    monkeypatch.setattr(GrepWriter, "writeBuild", lambda self, build, **options: None)
    for module in (worker, greprefinement, additiveretirement):
        monkeypatch.setattr(module, "verifyBm25Build", lambda index, **options: None)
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


def test_chapters_replace_page_text_then_fine_replaces_its_chapter(
    textBaseline: tuple[Engine, dict[str, Any]],
) -> None:
    from shared.models.database.document import Document, DocumentChunk, DocumentMapUnit
    from shared.models.database.document_enrichment_publication import DocumentEnrichmentPublication
    from shared.models.database.job_result import JobResult
    from shared.models.database.lexicalbuild import LexicalBuild
    from shared.services.retrieval.publication_models import ALL_SCOPES_ID, DocumentPublicationScope

    engine, native = textBaseline
    sessions: sessionmaker[Session] = sessionmaker(engine, expire_on_commit=False)
    with sessions.begin() as db:
        document = db.scalars(select(Document)).one()
        baselineBuild: str = str(document.current_indexing_build_id)
        result = db.get(JobResult, document.current_job_result_id)
        assert result is not None
        firstInputKey = result.indexing_input_key
        scope = DocumentPublicationScope(user_id=document.user_id, namespace=document.namespace,
            document_id=document.document_id, job_result_id=result.id,
            source_file_name=document.source_file_name)
        assert db.get(LexicalBuild, baselineBuild).unitCount == _PAGES  # type: ignore[union-attr]

    coarseAttempt = str(uuid4())
    _publish(sessions, scope, scopeId=ALL_SCOPES_ID, attemptId=coarseAttempt, chunks=[
        {"chunk_id": f"chapter-{first}", "type": "page", "path": f"report.pdf/Chapter {first}",
            "content": f"pages {first} and {first + 1}",
            "metadata": {"scope_id": f"p{first}-{first + 1}", "enrichment_state": "coarse",
                "page_nums": [first, first + 1]}}
        for first in (1, 3)
    ])
    with sessions.begin() as db:
        rows = db.scalars(select(DocumentChunk).where(DocumentChunk.job_result_id == scope.job_result_id)).all()
        # Every page row is gone; the chapters keep their own scope ids.
        assert sorted((row.enrichment_attempt_id, (row.chunk_metadata or {})["scope_id"]) for row in rows) == [
            (coarseAttempt, "p1-2"), (coarseAttempt, "p3-4"),
        ]
        build = db.get(LexicalBuild, baselineBuild)
        result = db.get(JobResult, scope.job_result_id)
        assert build is not None and result is not None
        # The zero-unit baseline still has a frozen input, so a rebuild restores nothing.
        assert build.unitCount == 0
        assert result.indexing_input_key and result.indexing_input_key != firstInputKey
        assert not db.scalars(select(DocumentMapUnit).where(
            DocumentMapUnit.job_result_id == scope.job_result_id)).all()
        coarse = db.get(DocumentEnrichmentPublication, coarseAttempt)
        assert coarse is not None and coarse.state == "published" and coarse.cleanup_after is None
    assert native["deletes"] == [(baselineBuild, [])]
    assert native["writes"][-1] == (baselineBuild, [])

    native["writes"].clear()
    native["deletes"].clear()
    fineAttempt = str(uuid4())
    _publish(sessions, scope, scopeId="p1-2", attemptId=fineAttempt, chunks=[
        {"chunk_id": "fine-1", "type": "page", "path": "report.pdf/Chapter 1/Part", "content": "refined",
            "metadata": {"scope_id": "p1-2", "enrichment_state": "refined", "page_nums": [1, 2]}},
    ])
    with sessions.begin() as db:
        rows = db.scalars(select(DocumentChunk).where(DocumentChunk.job_result_id == scope.job_result_id)).all()
        assert sorted((row.enrichment_attempt_id, (row.chunk_metadata or {})["scope_id"]) for row in rows) == sorted([
            (coarseAttempt, "p3-4"), (fineAttempt, "p1-2"),
        ])
        coarse = db.get(DocumentEnrichmentPublication, coarseAttempt)
        assert coarse is not None and coarse.expected_index_count == 1
    # Only the coarse build lost a unit; it is rewritten with the chapter that remains.
    assert [buildId for buildId, _ in native["deletes"]] == [coarseAttempt]
    assert len(native["deletes"][0][1]) == 1
    assert native["writes"][-1][0] == coarseAttempt and len(native["writes"][-1][1]) == 1


def _chapter(title: str, first: int, last: int) -> dict[str, Any]:
    pages = list(range(first, last + 1))
    return {"chunk_id": title, "type": "page", "path": f"report.pdf/{title}",
        "content": "\n".join(f"page {page} text" for page in pages),
        "metadata": {"scope_id": f"p{first}-{last}", "enrichment_state": "coarse", "page_nums": pages,
            "page_texts": [{"page_num": page, "text": f"page {page} text"} for page in pages]}}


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
    from shared.services.retrieval.publication_models import ALL_SCOPES_ID

    sessions: sessionmaker[Session] = sessionmaker(textBaseline[0], expire_on_commit=False)
    scope = _loadScope(sessions)
    # Both chapters hold page 2, so pages alone would also bring in Chapter 2.
    _publish(sessions, scope, scopeId=ALL_SCOPES_ID, attemptId=str(uuid4()),
        chunks=[_chapter("Chapter 1", 1, 2), _chapter("Chapter 2", 2, 4)])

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
    from shared.services.retrieval.publication_models import ALL_SCOPES_ID

    sessions: sessionmaker[Session] = sessionmaker(textBaseline[0], expire_on_commit=False)
    scope = _loadScope(sessions)

    def buildChapters() -> None:
        _publish(sessions, scope, scopeId=ALL_SCOPES_ID, attemptId=str(uuid4()),
            chunks=[_chapter("Chapter 1", 1, 1), _chapter("Chapter 2", 2, 4)])

    response = _searchWhile(monkeypatch, scope, sections=["p3"], change=buildChapters)

    # The chapter covers three pages; only the page that was picked is shown.
    assert [(row["section_path"], row["content"]) for row in response["results"]] == [("Chapter 2", "page 3 text")]
    evidence = "\n".join(part["text"] for part in response["evidence"])
    assert "report.pdf / Chapter 2]" in evidence and "page 3 text" in evidence


def test_agent_search_shows_one_replacement_of_two_picks_with_both_pages(
    textBaseline: tuple[Engine, dict[str, Any]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shared.services.retrieval.publication_models import ALL_SCOPES_ID

    sessions: sessionmaker[Session] = sessionmaker(textBaseline[0], expire_on_commit=False)
    scope = _loadScope(sessions)

    def buildChapter() -> None:
        _publish(sessions, scope, scopeId=ALL_SCOPES_ID, attemptId=str(uuid4()),
            chunks=[_chapter("Chapter 1", 1, 4)])

    response = _searchWhile(monkeypatch, scope, sections=["p2", "p4"], change=buildChapter)

    assert len(response["results"]) == 1
    content = response["results"][0]["content"]
    assert "page 2 text" in content and "page 4 text" in content
    assert "page 1 text" not in content and "page 3 text" not in content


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
