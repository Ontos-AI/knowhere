"""Verify the paired publication boundary through the real worker and public grep tool."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session, sessionmaker

from shared.testing.contract_runtime import PostgreSQLProcess, get_contract_database_url
from tests.contract.test_opensearch_publication_contract import (
    _getNativeEndpoint,
    _prepareParsedJob,
    _stageReplacement,
)

if TYPE_CHECKING:
    from shared.services.retrieval.agent_tools import ToolResult
    from shared.services.retrieval.publication_models import DocumentPublicationScope

_CHAPTERS: list[dict[str, object]] = [
    {"chunk_id": f"coarse-{i}", "type": "page", "content": term, "path": f"report.pdf/Chapter {i}",
     "metadata": {"scope_id": f"p{i}-{i}", "page_nums": [i]}}
    for i, term in enumerate(("before", "survivor"), 1)
]
# A document whose chapters are not refined yet keeps one row per page.
_PAGES: list[dict[str, object]] = [
    {"chunk_id": f"page-{page}", "type": "page", "content": f"zebra {page}", "path": f"report.pdf/p{page}",
     "metadata": {"page_nums": [page], "enrichment_state": "text"}}
    for page in range(1, 6)
]


@dataclass(frozen=True)
class PublishedDocument:
    sessions: sessionmaker[Session]
    namespace: str
    revision: str

    @property
    def scope(self) -> DocumentPublicationScope:
        from shared.services.retrieval.publication_models import DocumentPublicationScope

        return DocumentPublicationScope(user_id="native-contract-user", namespace=self.namespace,
            document_id="doc_native_contract", job_result_id=self.revision, source_file_name="report.pdf")

    async def grep(self, arguments: dict[str, object]) -> ToolResult:
        from shared.services.retrieval.agent_tools import REGISTRY, ToolContext
        engine = create_async_engine(get_contract_database_url())
        factory = async_sessionmaker(engine)
        try:
            async with factory() as session:
                context = ToolContext(db=session, db_factory=factory, user_id="native-contract-user",
                                      namespace=self.namespace)
                return await REGISTRY.dispatch("corpus.grep", context, arguments)
        finally:
            await engine.dispose()

    async def find(self, term: str, *, whole: bool = True, snippets: bool = False) -> list[str]:
        result = await self.grep({"patterns": [term], "whole_word": whole, "document_counts": not snippets})
        assert not result.error, result.error
        if snippets:
            return [item["document_id"] for item in result.refs]
        return [item["document_id"] for item in result.payload["details"]["document_counts"][0]["documents"]]


@pytest.fixture
def published(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, postgresql_proc: PostgreSQLProcess,
) -> Iterator[PublishedDocument]:
    endpoint = _getNativeEndpoint()
    engine, jobId, namespace = _prepareParsedJob(
        monkeypatch, postgresql_proc, preparedChunks=getattr(request, "param", _CHAPTERS),
    )
    from shared.models.database.document import Document
    from shared.services.retrieval.lexical.copy_dispatch import LegacyCopyDispatch
    from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
    from shared.services.retrieval.lexical.scope import LexicalScope
    from shared.services.retrieval.lexical.worker import IndexingWorker

    monkeypatch.setattr(LegacyCopyDispatch, "submit", staticmethod(lambda identity: False))
    sessions = sessionmaker(engine, expire_on_commit=False)
    scope = LexicalScope(ownerId="native-contract-user", namespace=namespace)
    native = OpenSearchLexicalIndex(endpoint=endpoint, scope=scope, indexPrefix="knowhere-slice-test")
    try:
        assert IndexingWorker(sessionFactory=sessions).run(jobId) == "completed"
        with sessions.begin() as db:
            revision = db.scalar(select(Document.current_job_result_id))
            assert revision
        yield PublishedDocument(sessions, namespace, revision)
    finally:
        for name in (native.indexName, native.forGrep(scope).indexName):
            httpx.delete(f"{endpoint}/{name}", timeout=15, trust_env=False).raise_for_status()
        native.close()
        engine.dispose()


def _startRefinement(published: PublishedDocument, target: str, *, content: str, path: str, pages: list[int]) -> str:
    """Store a chapter's new rows beside the ones they will replace, as the worker does first."""
    from shared.services.retrieval.lexical.additivepublication import AdditivePublication

    attempt: str = str(uuid4())
    with published.sessions.begin() as db:
        AdditivePublication.storeBody(db, scope=published.scope, scopeId=target, attemptId=attempt, chunks=[
            {"chunk_id": f"refined-{target}", "type": "page", "content": content, "path": path,
             "metadata": {"scope_id": target, "page_nums": pages}},
        ])
    return attempt


def _finishRefinement(published: PublishedDocument, target: str, attempt: str) -> None:
    from shared.models.database.document import DocumentScopeEnrichment
    from shared.services.retrieval.lexical.additivepublication import AdditivePublication
    from shared.services.retrieval.lexical.additiveretirement import AdditiveRetirement

    AdditivePublication.writeIndex(scope=published.scope, attemptId=attempt)
    with AdditiveRetirement.retiring(scope=published.scope, attemptId=attempt, scopeId=target) as retirement:
        with published.sessions.begin() as db:
            assert AdditiveRetirement.complete(db, scope=published.scope, attemptId=attempt, retirement=retirement)
            db.execute(update(DocumentScopeEnrichment).where(
                DocumentScopeEnrichment.job_result_id == published.revision, DocumentScopeEnrichment.scope_id == target,
            ).values(state="refined"))


def _refine(published: PublishedDocument, page: int) -> None:
    """Replace one coarse page, as the worker does when it refines a chapter."""
    target: str = f"p{page}-{page}"
    _finishRefinement(published, target, _startRefinement(
        published, target, content=f"revised{page}", path=f"report.pdf/Chapter {page}", pages=[page],
    ))


def _replace(published: PublishedDocument) -> None:
    from sqlalchemy.engine import Engine

    from shared.services.retrieval.lexical.worker import IndexingWorker

    engine = published.sessions.kw["bind"]
    assert isinstance(engine, Engine)
    job: str = _stageReplacement(engine, published.namespace)
    assert IndexingWorker(sessionFactory=published.sessions).run(job) == "completed"


def _archive(published: PublishedDocument) -> None:
    """Archive the document and collect its rows at once."""
    from shared.models.database.document import Document
    from shared.services.retrieval.lexical.archival import IndexingArchival
    from shared.services.retrieval.lexical.grepcleanup import GrepCleanup

    with published.sessions.begin() as db:
        IndexingArchival().finalize(db, userId="native-contract-user", documentId="doc_native_contract",
                                    namespace=published.namespace, generation=100)
        document = db.get(Document, "doc_native_contract")
        assert document is not None
        document.status = "archived"
    assert GrepCleanup(published.sessions).runBatch().succeeded == 1


def test_async_publication_indexes_2000_parsed_pages(
    monkeypatch: pytest.MonkeyPatch, postgresql_proc: PostgreSQLProcess,
) -> None:
    endpoint: str = _getNativeEndpoint()
    text: str = "Annual report 数据 2026 " * 48
    pages: list[dict[str, object]] = [
        {"chunk_id": f"page-{i}", "type": "page", "content": f"{text} checkpoint{i}",
         "path": f"report.pdf/Chapter {(i - 1) // 20}/Page {i}", "metadata": {"page_nums": [i]}}
        for i in range(1, 2001)
    ]
    engine, jobId, namespace = _prepareParsedJob(monkeypatch, postgresql_proc, preparedChunks=pages)
    from shared.core.config import settings
    from shared.models.database.grepbuild import GrepBuildReceipt
    from shared.models.database.indexing import IndexingAttempt
    from shared.services.retrieval.lexical.asyncdatabase import AsyncLexicalDatabase
    from shared.services.retrieval.lexical.asyncworker import AsyncIndexingWorker
    from shared.services.retrieval.lexical.copy_dispatch import LegacyCopyDispatch
    from shared.services.retrieval.lexical.deadline import IndexingDeadline
    from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
    from shared.services.retrieval.lexical.scope import LexicalScope

    monkeypatch.setattr(LegacyCopyDispatch, "submit", staticmethod(lambda identity: False))
    monkeypatch.setattr(settings, "KNOWHERE_INDEXING_TIMEOUT_SECONDS", 60)
    scope: LexicalScope = LexicalScope(ownerId="native-contract-user", namespace=namespace)
    native: OpenSearchLexicalIndex = OpenSearchLexicalIndex(
        endpoint=endpoint, scope=scope, indexPrefix="knowhere-slice-test",
    )

    async def publish(attemptId: str) -> str:
        database = create_async_engine(get_contract_database_url())
        try:
            worker: AsyncIndexingWorker = AsyncIndexingWorker(
                AsyncLexicalDatabase(database), IndexingDeadline(settings.KNOWHERE_INDEXING_TIMEOUT_SECONDS),
            )
            return await worker.run(jobId, attemptId=attemptId)
        finally:
            await database.dispose()

    try:
        with Session(engine) as db:
            attempt: str = db.scalars(select(IndexingAttempt.id)).one()
        result: str = asyncio.run(publish(attempt))
        with Session(engine) as db:
            assert result == "completed", db.scalar(select(IndexingAttempt.errorMessage))
            receipt: GrepBuildReceipt = db.scalars(select(GrepBuildReceipt)).one()
            assert receipt.state == "published" and receipt.expectedCount == 2000
            revision: str = receipt.revisionId
        document: PublishedDocument = PublishedDocument(sessionmaker(engine), namespace, revision)
        for page in (1, 1000, 2000):
            assert asyncio.run(document.find(f"checkpoint{page}")) == ["doc_native_contract"]
    finally:
        for name in (native.indexName, native.forGrep(scope).indexName):
            httpx.delete(f"{endpoint}/{name}?ignore_unavailable=true", timeout=15, trust_env=False).raise_for_status()
        native.close()
        engine.dispose()


def test_retiring_one_page_switches_only_its_grep_text(
    published: PublishedDocument, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shared.models.database.grepbuild import GrepBuildReceipt
    from shared.services.retrieval.lexical import greprefinement
    from shared.services.retrieval.lexical.error import LexicalIndexError
    from shared.services.retrieval.lexical.additivepublication import AdditivePublication
    from shared.services.retrieval.lexical.additiveretirement import AdditiveRetirement
    from shared.services.retrieval.publication_models import DocumentPublicationScope

    scope = DocumentPublicationScope(user_id="native-contract-user", namespace=published.namespace,
        document_id="doc_native_contract", job_result_id=published.revision, source_file_name="report.pdf")
    attempt = str(uuid4())
    with published.sessions.begin() as db:
        AdditivePublication.storeBody(db, scope=scope, scopeId="p1-1", attemptId=attempt, chunks=[
            {"chunk_id": "fine", "type": "page", "content": "updated", "path": "report.pdf/Chapter 1",
             "metadata": {"scope_id": "p1-1", "page_nums": [1]}},
        ])
    AdditivePublication.writeIndex(scope=scope, attemptId=attempt)
    assert asyncio.run(published.find("before")) == [scope.document_id]
    assert not asyncio.run(published.find("updated"))

    def failVerification(*args: object, **kwargs: object) -> None:
        raise LexicalIndexError("Interrupted BM25 verification", isRetryable=True)

    # Grep is fully written, but the second verification never acknowledges.
    with monkeypatch.context() as interrupted:
        interrupted.setattr(greprefinement, "verifyBm25Build", failVerification)
        with pytest.raises(LexicalIndexError, match="Interrupted BM25 verification"):
            with AdditiveRetirement.retiring(scope=scope, attemptId=attempt, scopeId="p1-1"):
                pytest.fail("An unverified refinement cannot reach the switch")
    for snippets in (False, True):
        assert asyncio.run(published.find("before", snippets=snippets)) == [scope.document_id]
        assert not asyncio.run(published.find("updated", snippets=snippets))

    with AdditiveRetirement.retiring(scope=scope, attemptId=attempt, scopeId="p1-1") as retirement:
        assert not asyncio.run(published.find("updated"))
        with published.sessions.begin() as db:
            assert AdditiveRetirement.complete(db, scope=scope, attemptId=attempt, retirement=retirement)
        with published.sessions.begin() as db:
            replaced = db.scalars(select(GrepBuildReceipt).where(GrepBuildReceipt.state == "retired",
                                                                 GrepBuildReceipt.verifiedAt.is_not(None))).one()
            live = db.scalars(select(GrepBuildReceipt).where(GrepBuildReceipt.state == "published")).all()
            # A read that begins between two instants would find neither build.
            assert replaced.cleanupAfter in {row.verifiedAt for row in live}
    assert not asyncio.run(published.find("before"))
    assert asyncio.run(published.find("updated")) == [scope.document_id]
    assert not asyncio.run(published.find("before", snippets=True))
    assert asyncio.run(published.find("updated", snippets=True)) == [scope.document_id]
    assert asyncio.run(published.find("vivor", whole=False)) == [scope.document_id]


def test_disjoint_refinement_finishes_while_first_grep_write_is_paused(
    published: PublishedDocument, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from collections.abc import Callable
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from shared.services.retrieval.lexical.grepindex.build import GrepBuild
    from shared.services.retrieval.lexical.grepindex.writer import GrepWriter
    from shared.services.retrieval.publication_models import DocumentPublicationScope

    scope = DocumentPublicationScope(user_id="native-contract-user", namespace=published.namespace,
        document_id="doc_native_contract", job_result_id=published.revision, source_file_name="report.pdf")
    paused: Event = Event()
    resume: Event = Event()
    write = GrepWriter.writeBuild

    def pause(writer: GrepWriter, build: GrepBuild, *, beforeBatch: Callable[[], None] | None = None) -> None:
        if not paused.is_set():
            paused.set()
            assert resume.wait(40)
        write(writer, build, beforeBatch=beforeBatch)

    monkeypatch.setattr(GrepWriter, "writeBuild", pause)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(_refine, published, 1)
        try:
            assert paused.wait(20)
            for snippets in (False, True):
                assert not asyncio.run(published.find("revised1", snippets=snippets))
                assert asyncio.run(published.find("before", snippets=snippets)) == ["doc_native_contract"]
            pool.submit(_refine, published, 2).result(timeout=20)
            assert asyncio.run(published.find("revised2")) == [scope.document_id]
            assert asyncio.run(published.find("before")) == [scope.document_id]
        finally:
            resume.set()
        first.result(timeout=20)
    assert not asyncio.run(published.find("before"))
    assert not asyncio.run(published.find("survivor"))
    for page in (1, 2):
        assert asyncio.run(published.find(f"revised{page}")) == [scope.document_id]


def test_change_between_native_writes_cannot_mix_source_versions(
    published: PublishedDocument, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sqlalchemy import update
    from sqlalchemy.engine import Engine

    from shared.models.database.document import DocumentChunk
    from shared.services.retrieval.lexical.input import LexicalInput
    from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
    from shared.services.retrieval.lexical.worker import IndexingWorker, _Claim

    engine = published.sessions.kw["bind"]
    assert isinstance(engine, Engine)
    replacement: str = _stageReplacement(engine, published.namespace)
    write = IndexingWorker._writeBuild
    modified: list[str] = []

    def changeOrder(worker: IndexingWorker, native: OpenSearchLexicalIndex, claim: _Claim, payload: LexicalInput) -> None:
        write(worker, native, claim, payload)
        with published.sessions.begin() as db:
            modified.extend(db.scalars(update(DocumentChunk).where(
                DocumentChunk.job_result_id == claim.context.revisionId,
            ).values(sort_order=DocumentChunk.sort_order + 1).returning(DocumentChunk.id)))

    monkeypatch.setattr(IndexingWorker, "_writeBuild", changeOrder)
    assert IndexingWorker(sessionFactory=published.sessions).run(replacement) == "failed"
    assert modified
    assert asyncio.run(published.find("before")) == ["doc_native_contract"]
    assert not asyncio.run(published.find("更新", whole=False))


def test_lost_grep_acknowledgement_never_replaces_the_current_pair(
    published: PublishedDocument, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shared.services.retrieval.lexical.error import LexicalIndexError
    from shared.services.retrieval.lexical.grepindex.writer import GrepWriter
    from shared.services.retrieval.lexical.worker import IndexingWorker
    from sqlalchemy.engine import Engine

    engine = published.sessions.kw["bind"]
    assert isinstance(engine, Engine)
    replacement = _stageReplacement(engine, published.namespace)
    verify = GrepWriter.verifyBuild

    def interrupt(writer: GrepWriter, build: object) -> None:
        from shared.services.retrieval.lexical.grepindex.build import GrepBuild
        assert isinstance(build, GrepBuild)
        verify(writer, build)
        raise LexicalIndexError("Lost grep acknowledgement", isRetryable=True, hasUnknownOutcome=True)

    monkeypatch.setattr(GrepWriter, "verifyBuild", interrupt)
    assert IndexingWorker(sessionFactory=published.sessions).run(replacement) == "failed"
    assert asyncio.run(published.find("before")) == ["doc_native_contract"]
    assert not asyncio.run(published.find("更新", whole=False))


def test_replaced_build_is_collected_after_the_searches_that_can_need_it(published: PublishedDocument) -> None:
    from datetime import timedelta

    from shared.models.database.grepbuild import GrepBuildReceipt
    from shared.services.retrieval.lexical.grepcleanup import GrepCleanup
    from shared.services.retrieval.lexical.manifest_publication import (
        MANIFEST_READ_TIMEOUT_SECONDS, MANIFEST_RETIREMENT_SECONDS,
    )
    from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
    from shared.services.retrieval.lexical.scope import LexicalScope

    scope = LexicalScope(ownerId="native-contract-user", namespace=published.namespace)
    native = OpenSearchLexicalIndex(endpoint=_getNativeEndpoint(), scope=scope, indexPrefix="knowhere-slice-test")
    target = native.forGrep(scope)
    cleanup = GrepCleanup(published.sessions)

    def age(seconds: int) -> None:
        with published.sessions.begin() as db:
            receipt = db.get(GrepBuildReceipt, original)
            assert receipt is not None and receipt.state == "retired" and receipt.cleanupAfter is not None
            receipt.cleanupAfter -= timedelta(seconds=seconds)

    try:
        with published.sessions.begin() as db:
            original: str = db.scalars(select(GrepBuildReceipt.id)).one()
        _replace(published)
        for wait in (0, MANIFEST_READ_TIMEOUT_SECONDS):
            age(wait)
            assert cleanup.runBatch().succeeded == 0
            assert target.countBuild(original) == 2
        age(MANIFEST_RETIREMENT_SECONDS)
        assert cleanup.runBatch().succeeded == 1
        assert target.countBuild(original) == 0
        assert cleanup.runBatch().succeeded == 0
        assert not asyncio.run(published.find("before"))
        assert asyncio.run(published.find("更新", whole=False)) == ["doc_native_contract"]
    finally:
        target.close()
        native.close()


@pytest.mark.parametrize("snippets", [False, True])
@pytest.mark.parametrize(("change", "term", "expected"), [
    # The term only the old version has, the term both have, and the term only the new one has.
    ("refine", "before", 0), ("refine", "survivor", 1), ("refine", "revised1", 1),
    ("replace", "before", 0), ("archive", "before", 0), ("archive", "survivor", 0),
])
def test_a_search_never_mixes_or_loses_versions_when_the_document_changes_meanwhile(
    published: PublishedDocument, monkeypatch: pytest.MonkeyPatch, change: str, term: str, expected: int, snippets: bool,
) -> None:
    from shared.services.retrieval.lexical.grepindex.response import SearchResponse
    from shared.services.retrieval.lexical.grepindex.snapshot import GrepSnapshot

    changes = {"refine": lambda: _refine(published, 1), "replace": lambda: _replace(published),
               "archive": lambda: _archive(published)}
    search = GrepSnapshot._search
    remaining = [changes[change]]

    async def interrupt(snapshot: GrepSnapshot, request: dict[str, object]) -> SearchResponse:
        response: SearchResponse = await search(snapshot, request)
        if remaining:
            await asyncio.to_thread(remaining.pop())
        return response

    monkeypatch.setattr(GrepSnapshot, "_search", interrupt)
    found: list[str] = asyncio.run(published.find(term, snippets=snippets))
    assert not remaining
    # Text that is new since the search began may appear now or in the next search.
    if term != "revised1":
        assert found == ["doc_native_contract"] * expected
    assert asyncio.run(published.find(term, snippets=snippets)) == ["doc_native_contract"] * expected


def test_new_upload_into_a_namespace_without_grep_history_never_hides_older_documents(
    published: PublishedDocument,
) -> None:
    from shared.models.database.document import Document
    from shared.models.database.grepbuild import GrepBuildReceipt
    from shared.models.database.greplease import GrepLease
    from shared.models.database.grepnamespace import GrepNamespaceIndex
    from shared.models.database.job import Job
    from shared.services.jobs.lifecycle.success_finalizer import SyncJobSuccessFinalizer
    from shared.services.retrieval.lexical.error import LexicalIndexError
    from shared.services.retrieval.lexical.grepbackfill import GrepBackfill
    from shared.services.retrieval.lexical.worker import IndexingWorker

    # The previous release published this document without a grep index.
    with published.sessions.begin() as db:
        name: str = db.scalars(select(GrepNamespaceIndex.indexName)).one()
        for model in (GrepLease, GrepBuildReceipt, GrepNamespaceIndex):
            db.execute(delete(model))
    httpx.delete(f"{_getNativeEndpoint()}/{name}", timeout=15, trust_env=False).raise_for_status()

    with published.sessions() as session:
        session.add(Job(
            job_id="second-job", user_id="native-contract-user", job_type="document_ingestion",
            source_type="file", status="running", job_metadata={
                "document_id": "doc_second", "namespace": published.namespace, "source_file_name": "second.pdf",
            },
        ))
        session.commit()
        SyncJobSuccessFinalizer().finalize(
            session, job_id="second-job", result_s3_key="results/second.zip", checksum="second", zip_size=1,
            chunks=[{"chunk_id": "second", "type": "text", "content": "before again", "path": "second.pdf/Only",
                     "metadata": {}}],
            stored_count=1, delivery_mode="url", section_summaries=None,
        )
        session.commit()
    assert IndexingWorker(sessionFactory=published.sessions).run("second-job") == "completed"
    with published.sessions.begin() as db:
        assert len(db.scalars(select(Document.current_job_result_id)).all()) == 2
    for snippets in (False, True):
        with pytest.raises(LexicalIndexError, match="missing committed rows"):
            asyncio.run(published.find("before", snippets=snippets))

    engine = published.sessions.kw["bind"]
    for mode in ("prebuild", "verify"):
        GrepBackfill(engine).run(releaseId="late", mode=mode, intervalSeconds=0)
    assert sorted(asyncio.run(published.find("before"))) == ["doc_native_contract", "doc_second"]


def test_longest_accepted_chinese_text_publishes_to_both_indexes(
    monkeypatch: pytest.MonkeyPatch, postgresql_proc: PostgreSQLProcess,
) -> None:
    endpoint: str = _getNativeEndpoint()
    # BM25 accepts this chunk. Grep stores its text twice, which is more than one bulk batch.
    text: str = "工程验收计划更新说明，" * 60_000 + "尾部标记。"
    engine, jobId, namespace = _prepareParsedJob(monkeypatch, postgresql_proc, preparedChunks=[
        {"chunk_id": "long", "type": "text", "content": text, "path": "report.pdf/Long", "metadata": {}},
        {"chunk_id": "short", "type": "text", "content": "short text", "path": "report.pdf/Short", "metadata": {}},
    ])
    from shared.core.config import settings
    from shared.models.database.indexing import IndexingAttempt
    from shared.services.retrieval.lexical.copy_dispatch import LegacyCopyDispatch
    from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
    from shared.services.retrieval.lexical.scope import LexicalScope
    from shared.services.retrieval.lexical.worker import IndexingWorker

    monkeypatch.setattr(LegacyCopyDispatch, "submit", staticmethod(lambda identity: False))
    monkeypatch.setattr(settings, "KNOWHERE_INDEXING_MAXIMUM_UNIT_CHARACTERS", 2_097_152)
    monkeypatch.setattr(settings, "KNOWHERE_INDEXING_TIMEOUT_SECONDS", 60)
    sessions = sessionmaker(engine, expire_on_commit=False)
    scope: LexicalScope = LexicalScope(ownerId="native-contract-user", namespace=namespace)
    native: OpenSearchLexicalIndex = OpenSearchLexicalIndex(
        endpoint=endpoint, scope=scope, indexPrefix="knowhere-slice-test",
    )
    try:
        outcome: str = IndexingWorker(sessionFactory=sessions).run(jobId)
        with sessions.begin() as db:
            assert outcome == "completed", db.scalar(select(IndexingAttempt.errorMessage))
        document: PublishedDocument = PublishedDocument(sessions, namespace, "")
        for term in ("尾部标记", "short"):
            assert asyncio.run(document.find(term, whole=False)) == ["doc_native_contract"]
    finally:
        for index in (native.indexName, native.forGrep(scope).indexName):
            httpx.delete(f"{endpoint}/{index}?ignore_unavailable=true", timeout=15, trust_env=False).raise_for_status()
        native.close()
        engine.dispose()


@pytest.mark.parametrize("published", [_PAGES], indirect=True, ids=["page-rows"])
def test_a_chapter_without_rows_of_its_own_is_searched_through_its_pages(published: PublishedDocument) -> None:
    from shared.models.database.document import DocumentScopeEnrichment
    from shared.models.database.job_result import JobResult
    from shared.services.jobs.lifecycle.directory_titles import DirectoryTitle, write_directory_titles
    from shared.services.jobs.page_units import with_unit_text_pages

    document: str = "doc_native_contract"
    with published.sessions.begin() as db:
        result = db.get(JobResult, published.revision)
        assert result is not None
        for target, pages in (("p1-1", {1}), ("p2-3", {2, 3})):
            result.document_metadata = with_unit_text_pages(
                result.document_metadata, scope_id=target, pages=frozenset(pages),
            )
        for start, end in ((1, 1), (2, 3)):
            db.add(DocumentScopeEnrichment(document_id=document, job_result_id=published.revision,
                                           scope_id=f"p{start}-{end}", page_start=start, page_end=end))
        write_directory_titles(db, scope=published.scope, titles=[
            DirectoryTitle(path="Basics", parts=("Basics",), title="Basics", page_start=1, page_end=3, scope_id="p1-1"),
            DirectoryTitle(path="Basics/Setup", parts=("Basics", "Setup"), title="Setup", page_start=2, page_end=3,
                           scope_id="p2-3"),
            DirectoryTitle(path="Use", parts=("Use",), title="Use", page_start=4, page_end=None, scope_id=None),
            DirectoryTitle(path="Later", parts=("Later",), title="Later", page_start=None, page_end=None, scope_id=None),
        ])

    def search(chapter: str) -> ToolResult:
        return asyncio.run(published.grep({
            "patterns": ["zebra"], "scope": [{"document_id": document, "section_path": chapter}],
        }))

    def find(chapter: str) -> set[str]:
        result = search(chapter)
        assert not result.error, result.error
        return {row["section_path"] for row in result.payload["rows"]}

    assert find("Basics") == {"p1", "p2", "p3"}
    assert find("Basics / Setup") == {"p2", "p3"}
    assert find("Use") == {"p4"}
    # Only the chapter without an end page is searched short of its section.
    assert "the end page of Use is not located yet" in search("Use").text
    assert "not located yet" not in search("Basics").text
    assert "Later in doc_native_contract is a chapter whose pages are not located yet" in (search("Later").error or "")
    assert "unknown section_path" in (search("Missing").error or "")

    # Until a refinement commits, its chapter is still searched through the pages.
    first: str = _startRefinement(published, "p1-1", content="zebra refined", path="report.pdf/Basics", pages=[1])
    second: str = _startRefinement(published, "p2-3", content="zebra moved", path="report.pdf/Elsewhere", pages=[2, 3])
    assert find("Basics") == {"p1", "p2", "p3"}
    assert find("Basics / Setup") == {"p2", "p3"}
    _finishRefinement(published, "p1-1", first)
    assert find("Basics") == {"Basics", "p2", "p3"}
    # A chapter in the outline stays a valid scope when its text was published under another heading.
    _finishRefinement(published, "p2-3", second)
    assert find("Basics / Setup") == set()
    assert find("Basics") == {"Basics"}
