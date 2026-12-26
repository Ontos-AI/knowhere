"""Worker stages publish searchable native builds for the same revision."""

import asyncio
import os
from unittest.mock import MagicMock

import httpx
import pandas as pd
import pytest
from sqlalchemy import create_engine, select, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session, sessionmaker

from shared.testing.contract_runtime import get_contract_database_url


@pytest.mark.parametrize("track", ["page_memory", "chunk"])
def test_worker_publishes_progressive_stages_to_opensearch(
    worker_contract_environment: None, monkeypatch: pytest.MonkeyPatch, track: str,
) -> None:
    endpoint: str | None = os.environ.get("KNOWHERE_TEST_OPENSEARCH_URL")
    if not endpoint:
        pytest.skip("An isolated OpenSearch node is required")

    from app.services.document_ingestion import chunk_enrichment_service as chunk_service
    from app.services.page_memory import scope_enrichment_service as page_service
    from app.services.page_memory.directory_tree import DirectorySection
    from shared.core.config import settings
    from shared.models.database.document import Document, DocumentScopeEnrichment
    from shared.models.database.document_enrichment_publication import DocumentEnrichmentPublication
    from shared.models.database.grepbuild import GrepBuildReceipt
    from shared.models.database.job import Job
    from shared.models.database.job_result import JobResult
    from shared.models.database.user import User
    from shared.services.jobs.lifecycle.scope_enrichments import mark_chunk_final_queued
    from shared.services.jobs.lifecycle.success_finalizer import SyncJobSuccessFinalizer
    from shared.services.jobs.progressive_ingestion import read_progressive_state, write_progressive_state
    from shared.services.retrieval.agent_tools import REGISTRY, ToolContext
    from shared.services.retrieval.lexical.copy_dispatch import LegacyCopyDispatch
    from shared.services.retrieval.lexical.grepindex.identity import GrepIdentity
    from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
    from shared.services.retrieval.lexical.scope import LexicalScope
    from shared.services.retrieval.lexical.worker import IndexingWorker
    from shared.services.retrieval.publication_scope_content import replace_document_scope_content

    monkeypatch.setattr(settings, "KNOWHERE_LEXICAL_BACKEND", "opensearch")
    monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_URL", endpoint)
    monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_INDEX_PREFIX", "knowhere-progressive-worker")
    monkeypatch.setattr(LegacyCopyDispatch, "submit", staticmethod(lambda identity: False))

    namespace: str = f"progressive-{track}"
    owner_id: str = "progressive-contract-owner"
    document_id: str = "doc_progressive_contract"
    job_id: str = "progressive-contract-job"
    filename: str = "report.pdf" if track == "page_memory" else "report.md"
    scope = LexicalScope(ownerId=owner_id, namespace=namespace)
    native = OpenSearchLexicalIndex(endpoint=endpoint, scope=scope, indexPrefix="knowhere-progressive-worker")
    engine = create_engine(make_url(get_contract_database_url()).set(drivername="postgresql+psycopg2"))

    grep_index: str = GrepIdentity.buildName("knowhere-progressive-worker", scope)

    async def grep(word: str) -> list[str]:
        async_engine = create_async_engine(get_contract_database_url())
        factory = async_sessionmaker(async_engine)
        try:
            async with factory() as db:
                result = await REGISTRY.dispatch("corpus.grep", ToolContext(
                    db=db, db_factory=factory, user_id=owner_id, namespace=namespace,
                ), {"pattern": word})
                assert not result.error, result.error
                return [row["document_id"] for row in result.payload["rows"]]
        finally:
            await async_engine.dispose()

    def assert_searchable(expected: str, previous: str, *, enrichments: int) -> None:
        """Refinement adds its own build beside the first one, and the text it replaces is not found any more."""
        with Session(engine) as db:
            document = db.get(Document, document_id)
            assert document is not None and document.current_job_result_id == revision_id
            assert document.current_indexing_build_id is not None
            attempts = db.execute(select(DocumentEnrichmentPublication.id, DocumentEnrichmentPublication.state).where(
                DocumentEnrichmentPublication.document_id == document_id)).all()
            receipts = db.execute(select(GrepBuildReceipt.attemptId, GrepBuildReceipt.state).where(
                GrepBuildReceipt.documentId == document_id)).all()
        assert [state for _, state in attempts] == ["published"] * enrichments
        # A replaced build stays "retired" for a while, for the searches that began before.
        assert {attempt_id for attempt_id, state in receipts if state == "published"} == {
            None, *(attempt_id for attempt_id, _ in attempts),
        }
        build_ids: tuple[str, ...] = (document.current_indexing_build_id, *(attempt_id for attempt_id, _ in attempts))
        assert native.search(buildIds=build_ids, queryTokens=(expected,), limit=5)
        assert not native.search(buildIds=build_ids, queryTokens=(previous,), limit=5)
        assert asyncio.run(grep(expected)) == [document_id]
        assert asyncio.run(grep(previous)) == []

    try:
        with Session(engine) as db, db.begin():
            db.add(User(id=owner_id, name="Progressive worker", email="progressive-worker@example.invalid"))
            db.flush()
            db.add(Job(job_id=job_id, user_id=owner_id, job_type="document_ingestion",
                source_type="file", status="running", s3_key=f"uploads/{filename}", job_metadata={
                    "document_id": document_id, "namespace": namespace, "source_file_name": filename,
                    "parse_track": track, "ingestion_mode": "progressive", "enrichment_status": "text",
                }))
            db.flush()
            parsed = SyncJobSuccessFinalizer().finalize(db, job_id=job_id, result_s3_key="results/baseline.zip",
                checksum="a" * 64, zip_size=100, stored_count=1, delivery_mode="url", section_summaries=None,
                chunks=[{"chunk_id": "baseline", "type": "page", "content": "quartzbaseline",
                    "path": f"{filename}/p1", "metadata": {
                        "scope_id": "p1-1", "page_nums": [1], "enrichment_state": "text",
                    }} if track == "page_memory" else {"chunk_id": "baseline", "type": "text",
                    "content": "quartzbaseline", "path": f"{filename}/Baseline", "metadata": {}}])
            assert parsed.response.should_commit()
            revision_id: str = db.scalars(select(JobResult.id).where(JobResult.job_id == job_id)).one()

        assert IndexingWorker(sessionFactory=sessionmaker(engine, expire_on_commit=False)).run(job_id) == "completed"
        assert_searchable("quartzbaseline", "orchidrefined", enrichments=0)
        if track == "page_memory":
            _, target = page_service._load_and_validate_structure_target(job_result_id=revision_id)
            assert target is not None
            assert page_service._record_found_directory(
                job_result_id=revision_id, target=target, phase_b_artifacts={},
                build=page_service.DocumentDirectoryBuild(
                    phase_b_refs=[], scopes={"p1-1": (1, 1)},
                    sections=[DirectorySection(
                        path=f"{filename}/Chapter", title="Chapter", level=1, page_start=1, page_end=1,
                    )],
                    section_scopes={f"{filename}/Chapter": "p1-1"}, unlocated_titles=0,
                ),
            )
            # Finding the tree leaves the searchable page rows as they are.
            assert_searchable("quartzbaseline", "orchidrefined", enrichments=0)
            # Reading a page queues its scope; the worker claims only queued scopes.
            with Session(engine) as db, db.begin():
                db.execute(update(DocumentScopeEnrichment).where(
                    DocumentScopeEnrichment.job_result_id == revision_id, DocumentScopeEnrichment.scope_id == "p1-1",
                ).values(state="queued"))
            _, chapter = page_service._claim_and_validate_scope(job_result_id=revision_id, scope_id="p1-1")
            assert chapter is not None
            published: bool | None = page_service.publish_and_mark_refined(
                job_result_id=revision_id, scope_id="p1-1", target=chapter,
                output=page_service.ScopeRefinementOutput(
                    scope_id="p1-1", dataframe=pd.DataFrame(), section_summaries={}, artifact_refs=set(),
                    chunks=[{"chunk_id": "refined", "type": "page", "content": "orchidrefined",
                        "path": f"{filename}/Refined", "metadata": {"page_nums": [1]}}],
                    replaced_text_pages=frozenset({1}),
                ),
                scope_publisher=replace_document_scope_content,
            )
            # None means the claim was lost.
            assert published is not None
        else:
            # Reading the document queues its whole-file refinement.
            with Session(engine) as db, db.begin():
                result = db.get(JobResult, revision_id)
                assert result is not None
                state = read_progressive_state(result.document_metadata)
                assert state is not None
                mark_chunk_final_queued(state)
                result.document_metadata = write_progressive_state(result.document_metadata, state)
            refined = pd.DataFrame([{
                "content": "orchidrefined", "path": f"{filename}/Final", "type": "PTXT", "page_nums": "",
            }])
            monkeypatch.setattr(chunk_service, "_run_full_chunk_parse", lambda **_: (refined, ""))
            outcome = chunk_service.execute_chunk_final_enrichment(
                job_result_id=revision_id, result_storage_factory=MagicMock,
            )
            assert outcome["status"] == "success"
        assert_searchable("orchidrefined", "quartzbaseline", enrichments=1)
    finally:
        # A leftover grep index has no owner in the next run's database, which then refuses it.
        for index_name in (native.indexName, grep_index):
            httpx.delete(f"{endpoint}/{index_name}", timeout=15, trust_env=False)
        native.close()
        engine.dispose()
