"""A completed attempt deletes the older rows of its unit and keeps each native build exact."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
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
            assert AdditivePublication.complete(db, scope=scope, attemptId=attemptId, retirement=retirement)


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
