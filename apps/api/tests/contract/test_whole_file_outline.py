"""Whole-file publication and the two public directory readers share one revision."""

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, nullcontext
from uuid import uuid4

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from shared.models.database.document import Document, DocumentChunk, DocumentSection
from shared.models.database.document_enrichment_publication import DocumentEnrichmentPublication
from shared.models.database.grepbuild import GrepBuildReceipt
from shared.models.database.job_result import JobResult
from shared.models.schemas.document_directory import DocumentDirectoryResponse
from shared.testing.contract_runtime import CONTRACT_DEVELOPER_USER_ID
from tests.contract.test_retrieval_classic_map_unit_contract import _publish_document
from tests.support.paired_publication import PairedIndexes


@pytest.mark.parametrize(("filename", "track", "count", "recover"), [
    ("manual.md", "chunk", 53, False),
    ("notes.txt", "chunk", 11, True),
    ("guide.docx", "chunk", 11, False),
    ("talk.mp3", "media", 11, False),
    ("talk.mp4", "media", 11, True),
])
async def test_whole_file_publication_opens_only_published_sections(
    developer_api_client_factory: Callable[[], AbstractAsyncContextManager[AsyncClient]],
    monkeypatch: pytest.MonkeyPatch, filename: str, track: str, count: int, recover: bool,
) -> None:
    namespace: str = f"outline-{uuid4().hex[:8]}"
    async with developer_api_client_factory() as client:
        # The client fixture loads these modules against its isolated database.
        from app.api.v2.routes.retrieval import RetrievalToolInvokeResponse
        from shared.core.database_sync import get_sync_db_context, get_sync_session_factory
        from shared.services.jobs.lifecycle.scope_enrichments import mark_chunk_final_queued
        from shared.services.jobs.progressive_ingestion import read_progressive_state, write_progressive_state
        from shared.services.jobs.progressive_stages import claim_progressive_stage
        from shared.services.jobs.whole_file_enrichment import WholeFileEnrichment
        from shared.services.retrieval import corpus_storage
        from shared.services.retrieval.lexical.additivepublication import AdditivePublication
        from shared.services.retrieval.lexical.additiveretirement import AdditiveRetirement, Retirement
        from shared.services.retrieval.lexical.error import LexicalIndexError
        from shared.services.retrieval.lexical.scope import LexicalScope
        from shared.services.retrieval.publication_models import WHOLE_DOCUMENT_SCOPE_ID, DocumentPublicationScope

        published: dict[str, str] = await _publish_document(
            namespace=namespace, source_file_name=filename,
            chunks=[{"chunk_id": "base", "path": f"{filename}/Root", "type": "text", "content": "Baseline"}],
        )
        pending: dict[str, str] = await _publish_document(
            namespace=namespace, source_file_name="pending.md",
            chunks=[{"chunk_id": "pending", "path": "pending.md/Hidden", "type": "text", "content": "Pending"}],
        )
        monkeypatch.setattr(corpus_storage.settings, "KNOWHERE_LEXICAL_BACKEND", "opensearch")
        scope: DocumentPublicationScope = DocumentPublicationScope(
            user_id=CONTRACT_DEVELOPER_USER_ID, namespace=namespace, source_file_name=filename,
            document_id=published["document_id"], job_result_id=published["job_result_id"],
        )

        async def fetchOutline(**arguments: object) -> RetrievalToolInvokeResponse:
            response: Response = await client.post(
                "/api/v2/retrieval/tools/invoke", headers={"X-Knowhere-Namespace": namespace},
                json={"tool": "corpus.outline", "arguments": {
                    "scope": [{"document_id": scope.document_id}], **arguments,
                }},
            )
            assert response.status_code == 200
            data: RetrievalToolInvokeResponse = RetrievalToolInvokeResponse.model_validate(response.json())
            assert data.error is None
            return data

        async def fetchStructure() -> DocumentDirectoryResponse:
            response: Response = await client.get(
                f"/api/v2/documents/{scope.document_id}/structure", params={"namespace": namespace},
            )
            assert response.status_code == 200
            return DocumentDirectoryResponse.model_validate(response.json())

        previous: str = str(uuid4())
        with get_sync_db_context() as db:
            document: Document | None = db.get(Document, scope.document_id)
            assert document is not None
            document.parse_track = track
            baselineRows: frozenset[str] = frozenset(db.scalars(
                select(DocumentChunk.id).where(DocumentChunk.job_result_id == scope.job_result_id)
            ))
            assert len(baselineRows) == 1
            baseline: JobResult | None = db.get(JobResult, pending["job_result_id"])
            assert baseline is not None
            baseline.document_metadata = {"enrichment_status": "text"}
            result: JobResult | None = db.get(JobResult, scope.job_result_id)
            assert result is not None
            result.document_metadata = {
                "ingestion_mode": "progressive", "parse_track": track, "enrichment_status": "text",
                "progressive": {"stages": {"finalization": {
                    "status": "running", "claim_generation": previous, "attempts": 1,
                }}},
            }
            AdditivePublication.storeBody(
                db, scope=scope, scopeId=WHOLE_DOCUMENT_SCOPE_ID, attemptId=previous,
                chunks=[{"chunk_id": "lost", "path": f"{filename}/Discarded", "type": "text", "content": "Failed"}],
            )
        assert WholeFileEnrichment.settle(scope, previous, succeeded=False)
        with get_sync_db_context() as db:
            result = db.get(JobResult, scope.job_result_id)
            assert result is not None and result.document_metadata is not None
            assert result.document_metadata["enrichment_status"] == "text"
            state = read_progressive_state(result.document_metadata)
            assert state is not None and state.stages["finalization"].get("status") == "failed"
            mark_chunk_final_queued(state)
            result.document_metadata = write_progressive_state(result.document_metadata, state)
            db.flush()
            claim: str | None = claim_progressive_stage(
                db=db, job_result_id=scope.job_result_id, stage_name="finalization",
            )
            assert claim
            AdditivePublication.storeBody(
                db, scope=scope, scopeId=WHOLE_DOCUMENT_SCOPE_ID, attemptId=claim,
                chunks=[
                    {"chunk_id": f"part-{i}", "type": "text", "content": f"Evidence {i}",
                     "path": f"{filename}/Root/Part {i:02d}" if i else f"{filename}/Root"}
                    for i in range(count)
                ],
            )

        # This SQL baseline has rows to retire but no native build to rewrite.
        retirement: Retirement = Retirement(
            attemptId=claim, scopeId=WHOLE_DOCUMENT_SCOPE_ID, replacedTextPages=frozenset(), rowIds=baselineRows,
            baseline=None, attemptUnitCounts=(),
        )
        native: PairedIndexes = PairedIndexes()
        native.install(monkeypatch, get_sync_session_factory(), LexicalScope(ownerId=scope.user_id, namespace=namespace))
        with monkeypatch.context() as unverified:
            # Exercise the transaction's own fences even if preparation were bypassed.
            unverified.setattr(AdditiveRetirement, "retiring", lambda **options: nullcontext(retirement))
            assert not WholeFileEnrichment.settle(scope, claim, succeeded=True)
            assert (await fetchOutline()).refs == []
            assert (await fetchStructure()).directory_version == 0

            AdditivePublication.writeIndex(scope=scope, attemptId=claim)
            with pytest.raises(LexicalIndexError, match="Refinement is missing paired verification"):
                WholeFileEnrichment.settle(scope, claim, succeeded=True)
            assert not WholeFileEnrichment.settle(scope, previous, succeeded=True)
            if filename == "manual.md":
                # A fully indexed attempt still cannot publish after losing its revision.
                with get_sync_db_context() as db:
                    document = db.get(Document, scope.document_id)
                    assert document is not None
                    document.current_job_result_id = None
                assert not WholeFileEnrichment.settle(scope, claim, succeeded=True)
                with get_sync_db_context() as db:
                    document = db.get(Document, scope.document_id)
                    assert document is not None
                    document.current_job_result_id = scope.job_result_id

        def prepareRetirement(
            sessions: sessionmaker[Session], *, scope: DocumentPublicationScope, attemptId: str, scopeId: str,
        ) -> Retirement:
            assert scope.job_result_id == published["job_result_id"] and scopeId == WHOLE_DOCUMENT_SCOPE_ID
            assert attemptId == claim
            return retirement

        monkeypatch.setattr(AdditiveRetirement, "_prepare", prepareRetirement)
        if recover:
            monkeypatch.setattr(type(corpus_storage.settings), "TASK_TIME_LIMIT_SECONDS", 0)
            assert WholeFileEnrichment.recoverInterrupted(scope)
        else:
            assert WholeFileEnrichment.settle(scope, claim, succeeded=True)
        assert not WholeFileEnrichment.settle(scope, claim, succeeded=False)

        with get_sync_db_context() as db:
            publication: DocumentEnrichmentPublication | None = db.get(DocumentEnrichmentPublication, claim)
            assert publication is not None and publication.state == "published"
            receipt: GrepBuildReceipt = db.scalars(select(GrepBuildReceipt).where(
                GrepBuildReceipt.attemptId == claim, GrepBuildReceipt.state == "published",
            )).one()
            assert receipt.verifiedAt is not None and receipt.expectedCount == count
            assert receipt.id in native.grep
            assert receipt.bm25IndexUuid == publication.index_uuid
            result = db.get(JobResult, scope.job_result_id)
            assert result is not None and result.document_metadata is not None
            metadata = result.document_metadata
            assert metadata["progressive"]["stages"]["finalization"]["status"] == "complete"
            assert metadata["progressive"]["enhancement"]["status"] == "complete"
            assert metadata["progressive"]["levels"]["complete"] is True
            assert db.scalar(select(DocumentChunk.id).where(DocumentChunk.id.in_(baselineRows))) is None
            assert metadata["parse_track"] == track
            assert metadata["enrichment_status"] == "complete"
            paths: list[str] = list(db.scalars(
                select(DocumentSection.section_path).where(
                    DocumentSection.document_id == scope.document_id,
                    DocumentSection.job_result_id == scope.job_result_id,
                    DocumentSection.section_path != "Discarded",
                ).order_by(DocumentSection.sort_order, DocumentSection.section_id)
            ))

        complete: RetrievalToolInvokeResponse = await fetchOutline()
        expected: set[str] = {"Root", *(f"Root / Part {i:02d}" for i in range(1, count))}
        assert set(paths) == expected
        assert complete.refs == [{"document_id": scope.document_id, "section_path": path} for path in paths]
        first: RetrievalToolInvokeResponse = await fetchOutline(limit=50)
        assert len(first.refs) == min(count, 50)
        cursor: str | None = first.payload["details"]["nextCursor"]
        if count > 50:
            assert cursor
            last: RetrievalToolInvokeResponse = await fetchOutline(cursor=cursor)
            assert len(last.refs) == count - 50 and last.payload["details"]["nextCursor"] is None
            assert first.refs + last.refs == complete.refs
            assert first.payload["rows"] + last.payload["rows"] == complete.payload["rows"]
        else:
            assert cursor is None and first.refs == complete.refs
        directory: DocumentDirectoryResponse = await fetchStructure()
        assert directory.directory_version == 1
        assert [section.section_path for section in directory.sections] == paths

        mixed: list[dict[str, str]] = [
            {"document_id": pending["document_id"]}, {"document_id": scope.document_id},
        ]
        for options in ({}, {"limit": 50}):
            page: RetrievalToolInvokeResponse = await fetchOutline(scope=mixed, **options)
            assert "pending.md has no section outline yet" in page.text
            assert page.refs == (first.refs if options else complete.refs)
            assert page.payload["rows"] == (first if options else complete).payload["rows"]
            continuation: str | None = page.payload["details"].get("nextCursor")
            if options and count > 50:
                assert continuation
                tail: RetrievalToolInvokeResponse = await fetchOutline(scope=mixed, cursor=continuation)
                assert page.refs + tail.refs == complete.refs
                assert tail.payload["details"]["nextCursor"] is None
            else:
                assert continuation is None
