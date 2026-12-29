"""Compare public grep results against the SQL tool on an isolated PostgreSQL and OpenSearch pair."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from functools import partial
import os
import time
from types import SimpleNamespace
from typing import cast
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import create_engine, delete, event, func, select, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.schema import CreateSchema, CreateTable, DropSchema

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("TMP_PATH", "/tmp/knowhere-test")
os.environ.setdefault("S3_BUCKET_NAME", "test-uploads")
os.environ.setdefault("S3_ACCESS_KEY_ID", "test")
os.environ.setdefault("S3_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("S3_TEMP_PATH", "/tmp")

from shared.core.config import settings
from shared.models.database.document import Document, DocumentChunk, DocumentSection, RetrievalNamespaceGeneration
from shared.models.database.document_enrichment_publication import DocumentEnrichmentPublication
from shared.models.database.grepbuild import GrepBuildReceipt
from shared.models.database.greplease import GrepLease
from shared.models.database.grepnamespace import GrepNamespaceIndex
from shared.models.database.job import Job
from shared.models.database.job_result import JobResult
from shared.models.database.lexicalcontrol import LexicalBackendControl
from shared.models.database.lexicallease import LexicalLease
from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
from shared.services.retrieval.agent_tools import indexed_grep
from shared.services.retrieval.agent_tools.grep_candidates import GrepCandidates
from shared.services.retrieval.agent_tools.registry import REGISTRY, ToolContext, ToolResult
from shared.services.retrieval.corpus_revision_context import CorpusRevisionContext
from shared.services.retrieval.document_scope import DocumentScope
from shared.services.retrieval.lexical.asyncdatabase import AsyncLexicalDatabase
from shared.services.retrieval.lexical.asynccoordination import AsyncLexicalCoordination
from shared.services.retrieval.lexical.asyncnative import AsyncOpenSearchLexicalIndex
from shared.services.retrieval.lexical.asyncruntime import AsyncOpenSearchRuntime
from shared.services.retrieval.lexical.coordination import LexicalCoordination
from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepcoverage import GrepCoverage
from shared.services.retrieval.lexical.grepindex.asyncwriter import AsyncGrepWriter
from shared.services.retrieval.lexical.grepindex.build import GrepBuild
from shared.services.retrieval.lexical.grepindex.compiler import GrepCompiler
from shared.services.retrieval.lexical.grepindex.hit import GrepHit
from shared.services.retrieval.lexical.grepindex.lifecycle import GrepLifecycle
from shared.services.retrieval.lexical.grepindex.mapping import GrepMapping
from shared.services.retrieval.lexical.grepindex.reader import GrepReader
from shared.services.retrieval.lexical.grepindex.response import SearchResponse
from shared.services.retrieval.lexical.grepindex.row import GrepRow
from shared.services.retrieval.lexical.grepindex.snapshot import GrepSnapshot
from shared.services.retrieval.lexical.greppublication import GrepPublication
from shared.services.retrieval.lexical.opensearch import OpenSearchLexicalIndex
from shared.services.retrieval.lexical.scope import LexicalScope

_SCOPE: LexicalScope = LexicalScope(ownerId="grep-reader", namespace="parity")
_LONG: str = "B" * 273


@dataclass(frozen=True)
class _Source:
    identity: str
    document: str
    section: str
    body: str
    kind: str = "text"


_ROWS: tuple[_Source, ...] = (
    _Source("first", "a", "Fees", "cart paid ı gate"),
    _Source("second", "a", "Fees", "cart again"),
    _Source("child", "a", "Fees / Tax", "cart 50%_A 中 文 claude-code", "page"),
    _Source("sibling", "a", "FeesExtra", f"cart {_LONG}"),
    _Source("image", "a", "Root", "diagram 50%_A", "image"),
    _Source("unicode", "a", "Word", "Kfoo"),
    _Source("bfees", "b", "Fees", "cart"),
    _Source("btax", "b", "Tax", "art 中文"),
    _Source("admit", "c", "Special", "ı gate"),
    _Source("literal", "c", "Literal", "Straße，Ｃ％ 20%_A c:\\report café 東京 Σς 👨‍💻 abcXbcd aaaa"),
)


async def _seed(engine: AsyncEngine, native: AsyncOpenSearchLexicalIndex) -> None:
    database: AsyncLexicalDatabase = AsyncLexicalDatabase(engine)
    baseline, epoch = await AsyncLexicalCoordination(database).ensureIndex(scope=_SCOPE, native=native)
    async with GrepLifecycle(database).acquireAsync(scope=_SCOPE, kind="write", native=native) as lease:
        writer: AsyncGrepWriter = AsyncGrepWriter(lease.native, indexUuid=lease.indexUuid)
        for document in ("a", "b", "c"):
            revision: str = "revision-" + document
            rows: list[_Source] = [row for row in _ROWS if row.document == document]
            sections: dict[str, str] = {row.section: f"{document}-{row.section}" for row in rows}
            common: dict[str, str] = dict(document_id=document, user_id=_SCOPE.ownerId, namespace=_SCOPE.namespace)
            async with AsyncSession(engine) as session, session.begin():
                session.add(Document(
                    **common, current_job_result_id=revision, current_indexing_build_id=f"baseline-{document}",
                    source_file_name=f"{document}.pdf",
                ))
                session.add(JobResult(id=revision, job_id=f"job-{document}", delivery_mode="inline"))
                for path, section in sections.items():
                    session.add(DocumentSection(**common, job_result_id=revision, section_id=section,
                                                section_path=path, section_title=path))
                for i, row in enumerate(rows):
                    metadata: dict[str, object] = (
                        {"connect_to": [{"target": "image", "relation": "embeds"}]} if row.identity == "child" else {}
                    )
                    session.add(DocumentChunk(
                        **common, id=row.identity, job_result_id=revision, chunk_id=row.identity,
                        chunk_type=row.kind, sort_order=i, section_id=sections[row.section],
                        content=row.body, term_search_text=row.body, chunk_metadata=metadata,
                    ))
                await session.flush()
                source = (await session.execute(select(
                    DocumentChunk.id, DocumentChunk.chunk_id, DocumentChunk.section_id, DocumentChunk.sort_order,
                    DocumentChunk.chunk_type, DocumentChunk.term_search_text,
                ).where(DocumentChunk.document_id == document))).all()
                build: GrepBuild = GrepCompiler.compileBuild(
                    scope=_SCOPE, documentId=document, revisionId=revision, buildId=f"grep-{document}",
                    rows=[GrepRow(*record) for record in source],
                )
            await writer.writeBuild(build)
            now: datetime = datetime.now(timezone.utc)
            async with AsyncSession(engine) as session, session.begin():
                session.add(GrepBuildReceipt(
                    id=build.buildId, namespaceIndexId=_SCOPE.fingerprint, documentId=document, revisionId=revision,
                    sourceBuildId=f"baseline-{document}", ownerToken="test", publicationNumber=1,
                    parentNumber=0, epoch=epoch, indexUuid=lease.indexUuid, bm25IndexUuid=baseline,
                    sourceHash=build.sourceHash, bm25Hash="b" * 64, expectedCount=len(rows), state="published",
                    createdAt=now, verifiedAt=now,
                ))


@pytest_asyncio.fixture
async def corpus(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[ToolContext]:
    endpoint: str | None = os.environ.get("KNOWHERE_TEST_OPENSEARCH_URL")
    postgres: str | None = os.environ.get("KNOWHERE_TEST_POSTGRESQL_URL")
    if not (endpoint and postgres):
        pytest.skip("Set KNOWHERE_TEST_OPENSEARCH_URL and KNOWHERE_TEST_POSTGRESQL_URL to isolated services")
    suffix: str = uuid4().hex[:12]
    schema: str = f"reader_{suffix}"
    prefix: str = f"reader-{suffix}"
    engine: AsyncEngine = create_async_engine(
        make_url(postgres).set(drivername="postgresql+asyncpg"),
        connect_args={"server_settings": {"search_path": schema}},
    )
    monkeypatch.setattr(settings, "KNOWHERE_LEXICAL_BACKEND", "opensearch")
    monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_URL", endpoint)
    monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_INDEX_PREFIX", prefix)
    monkeypatch.setattr(indexed_grep, "GrepReader", partial(GrepReader, pageSize=1))
    native: AsyncOpenSearchLexicalIndex = AsyncOpenSearchLexicalIndex(
        endpoint=endpoint, scope=_SCOPE, indexPrefix=prefix,
    )
    async with engine.begin() as connection:
        await connection.execute(CreateSchema(schema))
        for model in (
            Document, DocumentChunk, DocumentSection, RetrievalNamespaceGeneration, Job, JobResult,
            DocumentEnrichmentPublication, LexicalBackendControl, LexicalNamespaceIndex, LexicalLease,
            GrepNamespaceIndex, GrepLease, GrepBuildReceipt,
        ):
            await connection.execute(CreateTable(model.__table__, include_foreign_key_constraints=[]))
    try:
        await _seed(engine, native)
        async with AsyncSession(engine) as session:
            yield ToolContext(db=session, user_id=_SCOPE.ownerId, namespace=_SCOPE.namespace,
                              db_factory=partial(AsyncSession, engine))
        async with AsyncSession(engine) as session:
            assert not (await session.scalars(select(GrepLease))).all()
    finally:
        async with engine.begin() as connection:
            await connection.execute(DropSchema(schema, cascade=True))
        await engine.dispose()
        for index in (native.indexName, native.forGrep(_SCOPE).indexName):
            await native._request("DELETE", f"/{index}?ignore_unavailable=true")
        await AsyncOpenSearchRuntime.closeCurrent()


async def _dispatch(ctx: ToolContext, **arguments: object) -> ToolResult:
    ctx.log_fields.clear()
    return await REGISTRY.dispatch("corpus.grep", ctx, arguments)


@pytest.mark.asyncio
async def test_public_outputs_match_sql_across_modes_scopes_and_types(
    corpus: ToolContext, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cases: list[dict[str, object]] = [
        {"patterns": ["cart", "art", "cart", "missing", "中 文", "claude code", "--", _LONG], "limit": 1},
        {"patterns": ["cart", "CART", "art", "50%_A"], "scope": [
            {"document_id": "a", "section_path": "Fees"},
            {"document_id": "a", "section_path": "Fees / Tax"},
            {"document_id": "b", "section_path": "Tax"},
        ]},
        {"pattern": "cart", "scope": [{"document_id": "b"}, {"document_id": "a"}], "chunk_types": ["page"]},
        {"pattern": "diagram", "chunk_types": ["image"]},
        {"patterns": ["gate", "%", "_"]},
        {"pattern": "diagram", "scope": [{"document_id": "a", "section_path": "Root"}]},
        {"pattern": "diagram", "scope": [{"document_id": "a", "section_path": "Fees"}]},
        {"pattern": "cart", "scope": [{"document_id": "a"}, {"document_id": "b", "section_path": "FeesExtra"}]},
        {"pattern": "cart", "scope": [{"document_id": "a"}, {"document_id": "missing"}]},
    ]
    for wholeWord in (False, True):
        for counts in (False, True):
            for case in cases:
                arguments: dict[str, object] = {**case, "whole_word": wholeWord, "document_counts": counts}
                with monkeypatch.context() as legacy:
                    legacy.setattr(settings, "KNOWHERE_LEXICAL_BACKEND", "postgresql")
                    expected: ToolResult = await _dispatch(corpus, **arguments)
                actual: ToolResult = await _dispatch(corpus, **arguments)
                assert actual == expected, arguments
                assert corpus.log_fields["indexed"] == 1
                if counts:
                    assert corpus.log_fields["text_bytes"] == 0
                assert corpus.log_fields["restarts"] == 0


@pytest.mark.asyncio
async def test_all_literals_use_the_index_and_words_use_original_boundaries(
    corpus: ToolContext, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for pattern in ("İ", "K", "a\\b"):
        await _dispatch(corpus, patterns=["cart", pattern])
        assert corpus.log_fields["indexed"] == 1
    with monkeypatch.context() as legacy:
        legacy.setattr(settings, "KNOWHERE_LEXICAL_BACKEND", "postgresql")
        lowered: ToolResult = await _dispatch(corpus, pattern="foo", whole_word=True, document_counts=True)
    assert not lowered.payload["details"]["document_counts"][0]["documents"]
    # Lowercasing Kfoo first yields one token kfoo. Tokenizing the original
    # spelling first yields foo. Both indexed outputs follow the latter rule.
    words: ToolResult = await _dispatch(corpus, pattern="foo", whole_word=True, document_counts=True)
    assert words.payload["details"]["document_counts"][0]["documents"] == [{"document_id": "a"}]
    rows: ToolResult = await _dispatch(corpus, pattern="foo", whole_word=True)
    assert rows.refs == [{"document_id": "a", "chunk_id": "unicode"}]
    corpus.document_scope = DocumentScope(exclude=frozenset({"a"}))
    assert not (await _dispatch(corpus, pattern="foo", whole_word=True)).refs
    # The index leaves out the documents that the request does not include.
    corpus.document_scope = DocumentScope(include=frozenset({"b"}))
    assert _getDocuments(await _dispatch(corpus, pattern="cart")) == ["bfees"]
    assert corpus.log_fields["ignored_chunks"] == 0
    corpus.document_scope = DocumentScope(include=frozenset())
    assert not (await _dispatch(corpus, pattern="cart")).refs
    assert (await _dispatch(corpus, pattern="cart", scope=[{"document_id": "a"}])).error
    corpus.document_scope = DocumentScope()
    with CorpusRevisionContext.bind({"a": "retained"}):
        result: ToolResult = await _dispatch(corpus, pattern="cart")
        assert not result.refs
        assert corpus.log_fields["indexed"] == 1


@pytest.mark.asyncio
async def test_literal_matches_are_independent_of_other_terms(corpus: ToolContext) -> None:
    positive: list[str] = ["STRASSE", "，ｃ％", "20%_A", "c:\\report", "CAFÉ", "東京", "σσ", "👨‍💻"]
    negative: list[str] = ["20xa", "20%xa", "c:report", "cafe", "，c%", "gateStraße", "i"]
    scope: list[dict[str, str]] = [{"document_id": "c"}]
    result: ToolResult = await _dispatch(corpus, patterns=positive + negative, scope=scope, document_counts=True)
    assert result.payload["details"]["document_counts"] == [
        {"term": term, "documents": [{"document_id": "c"}] if term in positive else []}
        for term in positive + negative
    ]
    assert corpus.log_fields["text_bytes"] == 0
    sections: ToolResult = await _dispatch(corpus, patterns=positive + negative, scope=scope)
    assert sections.refs == [{"document_id": "c", "chunk_id": "literal"}] * len(positive)
    assert corpus.log_fields["text_bytes"] == len(_ROWS[-1].body.encode())


@pytest.mark.asyncio
async def test_trigrams_must_be_adjacent_and_short_literals_keep_their_labels(corpus: ToolContext) -> None:
    # abc and bcd occur separately. Reusing the same aaa position would invent a fifth a.
    positive: list[str] = ["東", "東京", "ße", "SSE", "abcXbcd", "aaaa"]
    negative: list[str] = ["abcd", "aaaaa", "東京Σ"]
    scope: list[dict[str, str]] = [{"document_id": "c"}]
    result: ToolResult = await _dispatch(corpus, patterns=positive + negative, scope=scope, document_counts=True)
    assert result.payload["details"]["document_counts"] == [
        {"term": term, "documents": [{"document_id": "c"}] if term in positive else []}
        for term in positive + negative
    ]
    assert corpus.log_fields["text_bytes"] == 0
    sections: ToolResult = await _dispatch(corpus, patterns=positive + negative, scope=scope)
    assert sections.refs == [{"document_id": "c", "chunk_id": "literal"}] * len(positive)


@pytest.mark.asyncio
async def test_dense_first_hits_and_excess_groups_preserve_order_and_folds(
    corpus: ToolContext, monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected: ToolResult = await _dispatch(corpus, pattern="cart", limit=1)
    monkeypatch.setattr("shared.services.retrieval.lexical.grepindex.snapshot._DENSE_THRESHOLD", 1)
    assert await _dispatch(corpus, pattern="cart", limit=1) == expected
    assert corpus.log_fields["chunks"] == 4
    assert corpus.log_fields["pages"] == 2
    monkeypatch.setattr("shared.services.retrieval.lexical.grepindex.sections._MAXIMUM_SECTIONS", 2)
    assert await _dispatch(corpus, pattern="cart", limit=1) == expected
    assert corpus.log_fields["chunks"] == 5


@pytest.mark.asyncio
async def test_scope_and_visible_hydration_do_not_scan_candidates(corpus: ToolContext) -> None:
    assert isinstance(corpus.db.bind, AsyncEngine)
    statements: list[str] = []

    @event.listens_for(corpus.db.bind.sync_engine, "before_cursor_execute")
    def recordQuery(connection: object, cursor: object, statement: str, *rest: object) -> None:
        statements.append(statement)

    result: ToolResult = await _dispatch(corpus, pattern="cart", limit=1, whole_word=True)
    assert result.refs == [{"document_id": "a", "chunk_id": "first"}]
    assert "a.pdf 还有 2 节命中" in result.text and "b.pdf 还有 1 节命中" in result.text
    assert corpus.log_fields["text_bytes"] == len(_ROWS[0].body.encode())
    assert corpus.log_fields["pages"] > 2
    assert not any("MATERIALIZED" in statement or " LIKE " in statement for statement in statements)
    for arguments in ({"pattern": "i"}, {"patterns": ["i", "gate"]}):
        result = await _dispatch(corpus, **arguments, scope=[{"document_id": "c"}])
        assert len(result.refs) == int("patterns" in arguments)
        assert corpus.log_fields["text_bytes"] == (len("ı gate".encode()) if result.refs else 0)
    for counts in (True, False):
        result = await _dispatch(corpus, patterns=["未命中，", "İ", "a\\b"], document_counts=counts)
        assert not result.refs and corpus.log_fields["text_bytes"] == 0
    assert not any("MATERIALIZED" in sql or " LIKE " in sql or "lower(document_chunks.term_search_text)" in sql
                   for sql in statements)


def _interruptRead(monkeypatch: pytest.MonkeyPatch, *operations: Callable[[], Awaitable[None]]) -> None:
    """Run each operation once: the first after the first request of the first search, and so on per search."""
    original = GrepSnapshot._search
    remaining: list[Callable[[], Awaitable[None]]] = list(operations)
    interrupted: list[GrepSnapshot] = []

    async def interrupt(snapshot: GrepSnapshot, request: dict[str, object]) -> SearchResponse:
        response: SearchResponse = await original(snapshot, request)
        if remaining and snapshot not in interrupted:
            interrupted.append(snapshot)
            await remaining.pop(0)()
        return response

    monkeypatch.setattr(GrepSnapshot, "_search", interrupt)


def _interruptAfterCheck(monkeypatch: pytest.MonkeyPatch, operation: Callable[[], Awaitable[None]]) -> None:
    """Read one hit at a time and run exactly once, after the first hit was checked."""
    original = GrepCandidates._selectCommitted
    remaining: list[Callable[[], Awaitable[None]]] = [operation]

    async def select(candidates: GrepCandidates, batch: list[GrepHit]) -> list[GrepHit]:
        committed: list[GrepHit] = await original(candidates, batch)
        if remaining:
            await remaining.pop()()
        return committed

    monkeypatch.setattr(indexed_grep, "GrepReader", partial(GrepReader, pageSize=1))
    monkeypatch.setattr(indexed_grep, "MAXIMUM_BATCH_CHUNKS", 1)
    monkeypatch.setattr(GrepCandidates, "_selectCommitted", select)


async def _stageBuild(ctx: ToolContext, document: str, *rowIds: str, revision: str | None = None) -> str:
    """Write a verified but unpublished build that keeps only some rows of the document."""
    database: AsyncLexicalDatabase = AsyncLexicalDatabase(ctx.db.bind)  # type: ignore[arg-type]
    async with ctx.db_factory() as session:
        source = (await session.execute(select(
            DocumentChunk.id, DocumentChunk.chunk_id, DocumentChunk.section_id, DocumentChunk.sort_order,
            DocumentChunk.chunk_type, DocumentChunk.term_search_text,
        ).where(DocumentChunk.id.in_(rowIds)))).all()
        old: GrepBuildReceipt = (await session.scalars(select(GrepBuildReceipt).where(
            GrepBuildReceipt.documentId == document))).one()
    build: GrepBuild = GrepCompiler.compileBuild(
        scope=_SCOPE, documentId=document, revisionId=revision or old.revisionId, buildId=f"staged-{document}",
        rows=[GrepRow(*record) for record in source],
    )
    async with GrepLifecycle(database).acquireAsync(scope=_SCOPE, kind="write") as lease:
        await AsyncGrepWriter(lease.native, indexUuid=lease.indexUuid).writeBuild(build)
    async with ctx.db_factory() as session, session.begin():
        session.add(GrepBuildReceipt(
            id=build.buildId, namespaceIndexId=_SCOPE.fingerprint, documentId=document, revisionId=build.revisionId,
            sourceBuildId=old.sourceBuildId, ownerToken="test", publicationNumber=2, parentNumber=1, epoch=old.epoch,
            indexUuid=old.indexUuid, bm25IndexUuid=old.bm25IndexUuid, sourceHash=build.sourceHash, bm25Hash="b" * 64,
            expectedCount=len(source), state="writing", createdAt=old.createdAt,
            cleanupAfter=old.createdAt + timedelta(hours=1),
        ))
    return build.buildId


async def _getDatabaseTime(ctx: ToolContext) -> datetime:
    async with ctx.db_factory() as session:
        now: datetime | None = await session.scalar(select(func.clock_timestamp()))
    assert now is not None
    return now


async def _publishStaged(
    ctx: ToolContext, document: str, *, instant: datetime | None = None, fileName: str | None = None,
) -> None:
    """Replace the published build. An earlier ``instant`` is a switch that commits late."""
    instant = instant or await _getDatabaseTime(ctx)
    async with ctx.db_factory() as session, session.begin():
        await session.run_sync(partial(GrepPublication.retire, scope=_SCOPE, documentId=document, retiredAt=instant))
        receipt: GrepBuildReceipt | None = await session.get(GrepBuildReceipt, f"staged-{document}")
        assert receipt is not None
        receipt.state, receipt.verifiedAt, receipt.cleanupAfter = "published", instant, None
        await session.execute(update(Document).where(Document.document_id == document).values(
            current_job_result_id=receipt.revisionId, source_file_name=fileName or Document.source_file_name,
        ))


def _getDocuments(result: ToolResult) -> list[str]:
    if result.refs:
        return [ref["chunk_id"] for ref in result.refs]
    return [entry["document_id"] for entry in result.payload["details"]["document_counts"][0]["documents"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("counts", [False, True])
async def test_discard_every_reference_to_revoked_or_archived_documents(
    corpus: ToolContext, monkeypatch: pytest.MonkeyPatch, counts: bool,
) -> None:
    async def revoke() -> None:
        assert not corpus.db.in_transaction()
        async with corpus.db_factory() as database, database.begin():
            await database.execute(update(Document).where(Document.document_id == "a").values(user_id="other"))
            await database.execute(update(Document).where(Document.document_id == "b").values(status="archived"))

    _interruptRead(monkeypatch, revoke)
    result: ToolResult = await _dispatch(corpus, pattern="cart", whole_word=True, document_counts=counts)
    assert not result.error and not result.refs and not result.payload["rows"]
    assert not result.payload["details"].get("document_counts", [{}])[0].get("documents")
    assert "a.pdf" not in result.text and "b.pdf" not in result.text
    # Matches are checked after the search, so the read already sees the change.
    assert corpus.log_fields["restarts"] == 0
    assert (await _dispatch(corpus, pattern="cart", scope=[{"document_id": "a"}])).error


@pytest.mark.asyncio
async def test_restart_when_access_is_lost_after_the_match_check(
    corpus: ToolContext, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def archive() -> None:
        async with corpus.db_factory() as database, database.begin():
            await database.execute(update(Document).where(Document.document_id == "a").values(status="archived"))

    _interruptAfterCheck(monkeypatch, archive)
    result: ToolResult = await _dispatch(corpus, pattern="cart", whole_word=True)
    assert _getDocuments(result) == ["bfees"] and "a.pdf" not in result.text
    assert corpus.log_fields["restarts"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("counts", [False, True])
async def test_unpublished_builds_are_ignored(corpus: ToolContext, counts: bool) -> None:
    expected: ToolResult = await _dispatch(corpus, pattern="diagram", document_counts=counts)
    await _stageBuild(corpus, "a", "image")
    assert await _dispatch(corpus, pattern="diagram", document_counts=counts) == expected
    assert corpus.log_fields["ignored_builds" if counts else "ignored_chunks"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("isDense", [False, True])
async def test_search_again_when_a_match_is_replaced_during_the_search(
    corpus: ToolContext, monkeypatch: pytest.MonkeyPatch, isDense: bool,
) -> None:
    if isDense:
        monkeypatch.setattr("shared.services.retrieval.lexical.grepindex.snapshot._DENSE_THRESHOLD", 1)
    await _stageBuild(corpus, "a", "second")
    with monkeypatch.context() as during:
        _interruptRead(during, partial(_publishStaged, corpus, "a"))
        result: ToolResult = await _dispatch(corpus, pattern="cart", whole_word=True)
    assert _getDocuments(result) == ["second", "bfees"]
    assert corpus.log_fields["restarts"] == 1
    # The replaced rows are still in the index and sort before the new one.
    assert await _dispatch(corpus, pattern="cart", whole_word=True) == result
    assert corpus.log_fields["restarts"] == 0
    assert corpus.log_fields["ignored_chunks"] == (3 if isDense else 4)
    assert _getDocuments(await _dispatch(corpus, pattern="child", document_counts=True)) == []
    counts: ToolResult = await _dispatch(corpus, pattern="claude", document_counts=True)
    assert _getDocuments(counts) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("hasOriginalName", [True, False])
async def test_pinned_hits_keep_the_original_name_during_a_renamed_replacement(
    corpus: ToolContext, monkeypatch: pytest.MonkeyPatch, hasOriginalName: bool,
) -> None:
    async with corpus.db_factory() as database, database.begin():
        database.add(Job(
            job_id="job-a", user_id=_SCOPE.ownerId, job_type="document_ingestion", source_type="direct_upload",
            job_metadata={"source_file_name": "a.pdf"} if hasOriginalName else {},
        ))
        await database.execute(update(JobResult).where(JobResult.id == "revision-a").values(document_id="a"))
    await _stageBuild(corpus, "a", "image", revision="replacement")
    with CorpusRevisionContext.bind({"a": "revision-a"}):
        original = await _dispatch(corpus, pattern="cart", limit=1)
        _interruptRead(monkeypatch, partial(_publishStaged, corpus, "a", fileName="replacement.pdf"))
        result = await _dispatch(corpus, pattern="cart", limit=1)
    assert _getDocuments(result) == ["first"]
    assert "replacement.pdf" not in result.text
    assert "replacement.pdf" not in str(result.payload)
    if hasOriginalName:
        assert "a.pdf" in original.text and result == original
    else:
        assert "a 还有" in result.text


@pytest.mark.asyncio
async def test_constant_publication_cannot_restart_a_read_forever(
    corpus: ToolContext, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _stageBuild(corpus, "a", "second")
    await _stageBuild(corpus, "b", "btax")
    _interruptRead(monkeypatch, partial(_publishStaged, corpus, "a"), partial(_publishStaged, corpus, "b"))
    result: ToolResult = await _dispatch(corpus, pattern="cart", whole_word=True)
    # The second search answers for the moment it began, before "b" was replaced.
    assert _getDocuments(result) == ["second", "bfees"]
    assert corpus.log_fields["restarts"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("counts", [False, True])
async def test_named_documents_keep_the_version_they_resolved_to(
    corpus: ToolContext, monkeypatch: pytest.MonkeyPatch, counts: bool,
) -> None:
    await _stageBuild(corpus, "a", "image")
    _interruptRead(monkeypatch, partial(_publishStaged, corpus, "a"))
    scope: list[dict[str, str]] = [{"document_id": "a"}]
    result: ToolResult = await _dispatch(corpus, pattern="cart", whole_word=True, document_counts=counts, scope=scope)
    assert _getDocuments(result) == (["a"] if counts else ["first", "child", "sibling"])
    assert corpus.log_fields["restarts"] == 0
    result = await _dispatch(corpus, pattern="cart", whole_word=True, document_counts=counts, scope=scope)
    assert (_getDocuments(result) if counts else result.refs) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("counts", [False, True])
async def test_switch_before_a_read_that_commits_late_selects_only_the_new_build(
    corpus: ToolContext, monkeypatch: pytest.MonkeyPatch, counts: bool,
) -> None:
    await _stageBuild(corpus, "a", "second")
    _interruptRead(monkeypatch, partial(_publishStaged, corpus, "a", instant=await _getDatabaseTime(corpus)))
    # The estimated start of a search can be slightly too early.
    await asyncio.sleep(0.5)
    result: ToolResult = await _dispatch(corpus, pattern="cart", whole_word=True, document_counts=counts)
    assert _getDocuments(result) == (["a", "b"] if counts else ["second", "bfees"])
    assert corpus.log_fields["restarts"] == 0


@pytest.mark.asyncio
async def test_later_pages_never_change_the_build_of_a_document(
    corpus: ToolContext, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The switch was prepared before the read but commits after its first check.
    await _stageBuild(corpus, "a", "second", "child", "sibling")
    _interruptAfterCheck(monkeypatch, partial(_publishStaged, corpus, "a", instant=await _getDatabaseTime(corpus)))
    result: ToolResult = await _dispatch(corpus, pattern="cart", whole_word=True)
    assert _getDocuments(result) == ["first", "child", "sibling", "bfees"]
    assert corpus.log_fields["restarts"] == 0


@pytest.mark.asyncio
async def test_a_search_uses_one_transaction_and_a_scope_adds_one(corpus: ToolContext) -> None:
    assert isinstance(corpus.db.bind, AsyncEngine)
    begun: list[object] = []
    event.listen(corpus.db.bind.sync_engine, "begin", begun.append)
    scope: list[dict[str, str]] = [{"document_id": "a"}]
    for expected, arguments in (
        (1, {"pattern": "cart"}), (1, {"pattern": "absent"}), (1, {"pattern": "cart", "document_counts": True}),
        (1, {"patterns": ["cart", "gate", "diagram", "absent"], "whole_word": True}),
        (2, {"pattern": "cart", "scope": scope}), (2, {"pattern": "cart", "scope": scope, "document_counts": True}),
    ):
        begun.clear()
        assert not (await _dispatch(corpus, **arguments)).error
        assert len(begun) == expected, arguments


async def _closeIndexes(ctx: ToolContext, monkeypatch: pytest.MonkeyPatch) -> None:
    """Close every idle index, as the sweep does under pressure. A search does not prevent it."""
    monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_IDLE_HIGH_WATERMARK", 1)
    monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_IDLE_LOW_WATERMARK", 0)
    assert isinstance(ctx.db.bind, AsyncEngine)
    async with ctx.db_factory() as database:
        schema: str | None = await database.scalar(select(func.current_schema()))
    engine = create_engine(ctx.db.bind.url.set(drivername="postgresql+psycopg2"),
                           connect_args={"options": f"-csearch_path={schema}"})
    native: OpenSearchLexicalIndex = OpenSearchLexicalIndex(
        endpoint=settings.KNOWHERE_OPENSEARCH_URL, scope=_SCOPE,
        indexPrefix=settings.KNOWHERE_OPENSEARCH_INDEX_PREFIX,
    )
    try:
        while await asyncio.to_thread(LexicalCoordination(sessionmaker(engine)).trimIdle, native):
            pass
    finally:
        native.close()
        engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("isScoped", [False, True])
async def test_open_an_index_that_was_closed_before_or_during_a_search(
    corpus: ToolContext, monkeypatch: pytest.MonkeyPatch, isScoped: bool,
) -> None:
    arguments: dict[str, object] = {"pattern": "cart", "whole_word": True}
    if isScoped:
        arguments["scope"] = [{"document_id": "a"}, {"document_id": "b"}]
    expected: ToolResult = await _dispatch(corpus, **arguments)
    assert expected.refs
    await _closeIndexes(corpus, monkeypatch)
    assert await _dispatch(corpus, **arguments) == expected
    assert corpus.log_fields["reopened"] == 1 and corpus.log_fields["restarts"] == 0
    _interruptRead(monkeypatch, partial(_closeIndexes, corpus, monkeypatch))
    assert await _dispatch(corpus, **arguments) == expected
    assert corpus.log_fields["reopened"] == 1


@pytest.mark.asyncio
async def test_a_namespace_without_an_index_is_empty_only_if_it_has_no_documents(corpus: ToolContext) -> None:
    corpus.namespace = "unused"
    for counts in (False, True):
        result: ToolResult = await _dispatch(corpus, pattern="cart", document_counts=counts)
        assert not result.error and not result.refs
        assert not result.payload["details"].get("document_counts", [{}])[0].get("documents")
    assert "unknown document_id" in str((await _dispatch(corpus, pattern="cart", scope=[{"document_id": "a"}])).error)
    async with corpus.db_factory() as database, database.begin():
        database.add(Document(document_id="unindexed", user_id=_SCOPE.ownerId, namespace="unused",
                              current_job_result_id="revision-u", source_file_name="u.pdf"))
    with pytest.raises(LexicalIndexError, match="No verified grep index") as failure:
        await _dispatch(corpus, pattern="cart")
    assert failure.value.isRetryable


@pytest.mark.asyncio
async def test_coverage_quarantines_search_analyzer_drift_with_unchanged_counts(corpus: ToolContext) -> None:
    assert isinstance(corpus.db.bind, AsyncEngine)
    schema = await corpus.db.scalar(select(func.current_schema()))
    await corpus.db.commit()
    engine = create_engine(corpus.db.bind.url.set(drivername="postgresql+psycopg2"),
                           connect_args={"options": f"-csearch_path={schema}"})
    coverage = GrepCoverage(sessionmaker(engine))
    native = OpenSearchLexicalIndex(
        endpoint=settings.KNOWHERE_OPENSEARCH_URL, scope=_SCOPE,
        indexPrefix=settings.KNOWHERE_OPENSEARCH_INDEX_PREFIX,
    ).forGrep(_SCOPE)

    def setSearchAnalyzer(analyzer: str) -> None:
        mapping = cast(dict[str, object], GrepMapping.buildIndexPayload()["mappings"])
        properties = cast(dict[str, dict[str, object]], mapping["properties"])
        fields = cast(dict[str, dict[str, object]], properties["characters"]["fields"])
        fields["trigrams"]["search_analyzer"] = analyzer
        native._request("PUT", f"/{native.indexName}/_mapping", payload=mapping)

    try:
        identity = native.getIndexUuid()
        assert coverage.checkNamespace(_SCOPE)
        assert _getDocuments(await _dispatch(corpus, pattern="cart", document_counts=True)) == ["a", "b"]
        setSearchAnalyzer("whitespace")
        assert native.getIndexUuid() == identity
        assert _getDocuments(await _dispatch(corpus, pattern="cart", document_counts=True)) == []
        assert not coverage.checkNamespace(_SCOPE)
        assert not coverage.checkNamespace(_SCOPE)
        with pytest.raises(LexicalIndexError, match="missing committed rows"):
            await _dispatch(corpus, pattern="cart")
        setSearchAnalyzer("trigram")
        assert coverage.checkNamespace(_SCOPE)
        assert _getDocuments(await _dispatch(corpus, pattern="cart", document_counts=True)) == ["a", "b"]
    finally:
        native.close()
        engine.dispose()


@pytest.mark.asyncio
async def test_coverage_check_stops_reads_until_every_committed_row_is_back(
    corpus: ToolContext, monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert isinstance(corpus.db.bind, AsyncEngine)
    schema: str | None = await corpus.db.scalar(select(func.current_schema()))
    await corpus.db.commit()
    engine = create_engine(corpus.db.bind.url.set(drivername="postgresql+psycopg2"),
                           connect_args={"options": f"-csearch_path={schema}"})
    coverage: GrepCoverage = GrepCoverage(sessionmaker(engine))

    def check() -> int:
        return coverage.checkIndexes(time.monotonic() + 60)

    async def getState() -> tuple[datetime | None, datetime | None]:
        async with corpus.db_factory() as database:
            row: GrepNamespaceIndex = (await database.scalars(select(GrepNamespaceIndex))).one()
            return row.checkedAt, row.incompleteSince

    try:
        assert check() == 1
        checkedAt, incompleteSince = await getState()
        assert checkedAt is not None and incompleteSince is None
        async with GrepLifecycle(AsyncLexicalDatabase(corpus.db.bind)).acquireAsync(scope=_SCOPE, kind="write") as lease:
            await AsyncGrepWriter(lease.native, indexUuid=lease.indexUuid).deleteBuild("grep-b")
        # A read cannot see that rows are gone. The check can, and stops later reads.
        assert _getDocuments(await _dispatch(corpus, pattern="art", document_counts=True, whole_word=True)) == []
        assert check() == 0
        _, since = await getState()
        assert since is not None
        assert check() == 0 and (await getState())[1] == since
        with pytest.raises(LexicalIndexError, match="missing committed rows"):
            await _dispatch(corpus, pattern="cart")
        async with corpus.db_factory() as database, database.begin():
            await database.execute(delete(GrepBuildReceipt).where(GrepBuildReceipt.documentId == "b"))
        assert check() == 0
        async with corpus.db_factory() as database, database.begin():
            await database.execute(update(Document).where(Document.document_id == "b").values(status="archived"))
        # Reads no longer open an incomplete index, so the check must also reach a closed one.
        monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_IDLE_HIGH_WATERMARK", 2)
        monkeypatch.setattr(settings, "KNOWHERE_OPENSEARCH_IDLE_LOW_WATERMARK", 0)
        native: OpenSearchLexicalIndex = OpenSearchLexicalIndex(
            endpoint=settings.KNOWHERE_OPENSEARCH_URL, scope=_SCOPE,
            indexPrefix=settings.KNOWHERE_OPENSEARCH_INDEX_PREFIX,
        )
        try:
            assert LexicalCoordination(sessionmaker(engine)).trimIdle(native) == 2
        finally:
            native.close()
        assert check() == 1
        assert _getDocuments(await _dispatch(corpus, pattern="cart", document_counts=True)) == ["a"]
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_retry_once_without_sql_fallback_when_a_snapshot_or_body_is_lost(
    corpus: ToolContext, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def expire() -> None:
        raise LexicalIndexError("Snapshot expired", isRetryable=True)

    _interruptRead(monkeypatch, expire)
    actual: ToolResult = await _dispatch(corpus, pattern="cart", whole_word=True, limit=1)
    assert actual.refs == [{"document_id": "a", "chunk_id": "first"}]
    assert corpus.log_fields["restarts"] == 1

    async def remove() -> None:
        async with corpus.db_factory() as database, database.begin():
            await database.execute(delete(DocumentChunk).where(DocumentChunk.id == "first"))

    _interruptRead(monkeypatch, remove)
    with pytest.raises(LexicalIndexError, match="Missing selected grep source") as failure:
        await _dispatch(corpus, pattern="cart", whole_word=True, limit=1)
    assert failure.value.isRetryable
    assert corpus.log_fields["exhausted"] == 1 and corpus.log_fields["restarts"] == 1
    async with corpus.db_factory() as database, database.begin():
        await database.execute(delete(GrepBuildReceipt).where(GrepBuildReceipt.documentId == "a"))
    with pytest.raises(LexicalIndexError, match="coverage"):
        await _dispatch(corpus, pattern="absent", document_counts=True, scope=[{"document_id": "a"}])
    assert corpus.log_fields["restarts"] == 1


@pytest.mark.asyncio
async def test_cancelled_read_releases_its_snapshot(
    corpus: ToolContext, monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered: asyncio.Event = asyncio.Event()
    closed: asyncio.Event = asyncio.Event()
    original = GrepReader._closeSnapshot

    async def pause() -> None:
        entered.set()
        await asyncio.Event().wait()

    async def close(reader: GrepReader, point: str) -> None:
        await original(reader, point)
        closed.set()

    monkeypatch.setattr(GrepReader, "_closeSnapshot", close)
    _interruptRead(monkeypatch, pause)
    read: asyncio.Task[ToolResult] = asyncio.create_task(_dispatch(corpus, pattern="cart"))
    await asyncio.wait_for(entered.wait(), timeout=10)
    read.cancel()
    with pytest.raises(asyncio.CancelledError):
        await read
    await asyncio.wait_for(closed.wait(), timeout=5)
    assert (await _dispatch(corpus, pattern="cart")).refs


@pytest.mark.asyncio
async def test_committed_scope_and_pending_ocr_exclude_writing_attempts(corpus: ToolContext) -> None:
    async with corpus.db_factory() as database, database.begin():
        common: dict[str, str] = dict(
            user_id=_SCOPE.ownerId, namespace=_SCOPE.namespace, document_id="a", job_result_id="revision-a",
        )
        database.add(DocumentEnrichmentPublication(**common, id="unpublished", scope_id="p1", state="writing"))
        database.add(DocumentSection(**common, section_id="early", section_path="Early", section_title="Early"))
        database.add(DocumentChunk(
            **common, id="early", chunk_id="early", enrichment_attempt_id="unpublished", section_id="early",
            chunk_type="page", content="early result", term_search_text="early result", sort_order=-1,
            chunk_metadata={"connect_to": [{"target": "image", "relation": "embeds"}]},
        ))
        await database.execute(update(JobResult).where(JobResult.id == "revision-a").values(
            document_metadata={"enrichment_status": "text"},
        ))
        await database.execute(update(DocumentChunk).where(DocumentChunk.id == "child").values(
            content="", chunk_metadata={
                "enrichment_state": "text", "page_assets": ["scan"], "connect_to": [{"target": "image"}],
            },
        ))
    with CorpusRevisionContext.bind({"a": "revision-a", "b": "retained"}):
        assert not (await _dispatch(corpus, pattern="early")).refs
        assert corpus.log_fields["indexed"] == 1
        assert not (await _dispatch(corpus, pattern="cart", scope=[{"document_id": "b"}])).refs
        counts: ToolResult = await _dispatch(corpus, patterns=["early", "cart"], document_counts=True)
        assert [group["documents"] for group in counts.payload["details"]["document_counts"]] == [
            [], [{"document_id": "a"}],
        ]
        assert corpus.log_fields["text_bytes"] == 0
    scoped: ToolResult = await _dispatch(corpus, pattern="early", scope=[
        {"document_id": "a"}, {"document_id": "a", "section_path": "Early"},
    ])
    assert scoped.error and "unknown section_path" in scoped.error
    invisible: ToolResult = await _dispatch(corpus, pattern="early")
    assert not invisible.refs and "text is not recognized yet" in invisible.text
    hosted: ToolResult = await _dispatch(corpus, pattern="diagram")
    assert hosted.payload["rows"][0]["section_path"] == "Fees / Tax"
    assert hosted.payload["rows"][0]["hosted"]


@pytest.mark.asyncio
async def test_pending_ocr_aggregates_all_pages_without_returning_bodies(corpus: ToolContext) -> None:
    async with corpus.db_factory() as database, database.begin():
        database.add(Job(
            job_id="job-a", user_id=_SCOPE.ownerId, job_type="document_ingestion", source_type="direct_upload",
            job_metadata={"enrichment_status": " TeXt "},
        ))
        await database.execute(update(JobResult).where(JobResult.id == "revision-b").values(
            document_metadata={"enrichment_status": "text"},
        ))
        await database.execute(update(DocumentChunk).where(DocumentChunk.id == "child").values(
            content="\t\n\u00a0\u3000\x1f", chunk_metadata={"enrichment_state": "text", "page_assets": ["scan"]},
        ))
        database.add(DocumentChunk(
            user_id=_SCOPE.ownerId, namespace=_SCOPE.namespace, document_id="a", job_result_id="revision-a",
            chunk_id="scan", id="scan", chunk_type="page", content=None,
            chunk_metadata={"enrichment_state": "text", "page_assets": ["scan"]},
        ))

    assert isinstance(corpus.db.bind, AsyncEngine)
    statements: list[str] = []

    @event.listens_for(corpus.db.bind.sync_engine, "before_cursor_execute")
    def recordQuery(connection: object, cursor: object, statement: str, *rest: object) -> None:
        if statement.startswith("SELECT"):
            statements.append(statement)

    result: ToolResult = await _dispatch(corpus, pattern="absent", whole_word=True)
    assert "a.pdf" in result.text and "text is not recognized yet" in result.text
    assert "b.pdf" not in result.text  # No pages, even though the revision has text status.
    assert any("bool_and" in query for query in statements)
    for statement in statements:
        projection: str = statement.partition("FROM")[0]
        assert "document_chunks.content" not in projection and "document_chunks.chunk_metadata" not in projection
        for column in ("job_results.document_metadata", "jobs.job_metadata"):
            if column in projection:
                assert f"{column} ->" in projection

    # One non-scanned page disqualifies the entire document. Absent and JSON
    # null keys must not be silently discarded by the PostgreSQL aggregate.
    cases: list[tuple[str, dict[str, object]]] = [
        ("", {}), ("text", {"page_assets": ["scan"]}),
        *[("", {"page_assets": value}) for value in (None, [], {}, "", 0, False)],
    ]
    for content, metadata in cases:
        async with corpus.db_factory() as database, database.begin():
            await database.execute(update(DocumentChunk).where(DocumentChunk.id == "scan").values(
                content=content, chunk_metadata={"enrichment_state": "text", **metadata},
            ))
        result = await _dispatch(corpus, pattern="absent", whole_word=True)
        assert not result.error and not result.payload["details"], (content, metadata)

    # A refined chapter has its text, so only the pages still waiting count.
    # The document is unfinished until its last chapter is refined.
    for status, isPending in (("coarse", True), ("complete", False)):
        async with corpus.db_factory() as database, database.begin():
            await database.execute(update(DocumentChunk).where(DocumentChunk.id == "scan").values(
                content="recognized", chunk_metadata={"enrichment_state": "refined"},
            ))
            await database.execute(update(Job).where(Job.job_id == "job-a").values(
                job_metadata={"enrichment_status": status},
            ))
        result = await _dispatch(corpus, pattern="absent", whole_word=True)
        assert ("a.pdf" in result.text) is isPending


@pytest.mark.asyncio
async def test_page_hits_name_the_chapter_of_the_revision_that_was_searched(
    corpus: ToolContext, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with corpus.db_factory() as database, database.begin():
        await database.execute(update(DocumentSection).where(DocumentSection.section_id == "a-Fees / Tax").values(
            section_path="p2",
        ))
        for revision, title in (("revision-a", "Searched"), ("replacement", "Newer")):
            database.add(DocumentSection(
                user_id=_SCOPE.ownerId, namespace=_SCOPE.namespace, document_id="a", job_result_id=revision,
                section_id=title, section_path=title, section_title=title,
                section_metadata={"directory_title": {"path": title, "page_start": 1, "page_end": 3}},
            ))
    result: ToolResult = await _dispatch(corpus, pattern="claude-code")
    assert [(row["section_path"], row["chapter"], row["pages"]) for row in result.payload["rows"]] == [
        ("p2", "Searched", "2"),
    ]

    await _stageBuild(corpus, "a", "first", revision="replacement")

    async def replace() -> None:
        await _publishStaged(corpus, "a")

    _interruptAfterCheck(monkeypatch, replace)
    result = await _dispatch(corpus, pattern="claude-code")
    assert [(row["section_path"], row["chapter"]) for row in result.payload["rows"]] == [("p2", "Searched")]
    assert corpus.log_fields["restarts"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("counts", [False, True])
async def test_recent_pinned_matches_survive_a_delayed_clock_reply(
    corpus: ToolContext, monkeypatch: pytest.MonkeyPatch, counts: bool,
) -> None:
    # Model time spent waiting for the database clock response, without slowing the loop.
    monkeypatch.setattr(
        "shared.services.retrieval.lexical.grepindex.readpoint.time",
        SimpleNamespace(monotonic=lambda: time.monotonic() + 60),
    )
    with CorpusRevisionContext.bind({"a": "revision-a"}):
        result = await _dispatch(corpus, pattern="cart", whole_word=True, document_counts=counts)
    assert not result.error
    assert _getDocuments(result) == (["a"] if counts else ["first", "child", "sibling"])


@pytest.mark.asyncio
async def test_large_section_roster_preserves_exact_subtrees_in_both_modes(corpus: ToolContext) -> None:
    paths: list[str] = [f"Chapter {i}" for i in range(8191)]
    async with corpus.db_factory() as database, database.begin():
        database.add_all([
            DocumentSection(
                user_id=_SCOPE.ownerId, namespace=_SCOPE.namespace, document_id="a", job_result_id="revision-a",
                section_id=f"title-{i}", section_path=path, section_title=path,
                section_metadata={"directory_title": {"path": path, "page_start": 1, "page_end": 1}},
            )
            for i, path in enumerate(paths)
        ])
    scope = [{"document_id": "a", "section_path": path} for path in [*paths, "Fees"]]
    for counts in (False, True):
        result = await _dispatch(corpus, pattern="cart", scope=scope, whole_word=True, document_counts=counts)
        assert not result.error
        assert _getDocuments(result) == (["a"] if counts else ["first", "child"])


@pytest.mark.asyncio
async def test_large_rosters_preserve_access_and_revision_pairs(corpus: ToolContext) -> None:
    pins: dict[str, str] = {f"missing-{i}": f"revision-{i}" for i in range(33_000)}
    pins.update({"a": "revision-a", "b": "revision-b"})
    excluded: frozenset[str] = frozenset(f"denied-{i}" for i in range(33_000)) | {"b"}
    corpus.document_scope = DocumentScope(exclude=excluded)
    with CorpusRevisionContext.bind(pins):
        result: ToolResult = await _dispatch(corpus, pattern="diagram", whole_word=True)
        assert result.refs == [{"document_id": "a", "chunk_id": "image"}]
        assert result.payload["rows"][0]["hosted"]
        scoped: ToolResult = await _dispatch(
            corpus, pattern="cart", scope=[{"document_id": "a", "section_path": "Fees"}],
        )
        assert scoped.refs and {ref["document_id"] for ref in scoped.refs} == {"a"}


@pytest.mark.asyncio
async def test_subtree_names_are_literal_and_tied_to_their_document(corpus: ToolContext) -> None:
    root: str = "F%_\\s"
    async with corpus.db_factory() as database, database.begin():
        for section, name in (("a-Fees", root), ("a-Fees / Tax", root + " / Tax"), ("a-FeesExtra", "Fees / Tax")):
            await database.execute(update(DocumentSection).where(DocumentSection.section_id == section).values(
                section_path=name,
            ))
    result: ToolResult = await _dispatch(corpus, pattern="cart", scope=[{"document_id": "a", "section_path": root}])
    assert result.refs == [{"document_id": "a", "chunk_id": "first"}, {"document_id": "a", "chunk_id": "child"}]
    assert [row["section_path"] for row in result.payload["rows"]] == [root, root + " / Tax"]


@pytest.mark.asyncio
async def test_explicit_pin_never_advances_or_reverts_to_sql_during_retry(
    corpus: ToolContext, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _stageBuild(corpus, "a", "first", revision="replacement")

    async def replace() -> None:
        await _publishStaged(corpus, "a")
        raise LexicalIndexError("Snapshot lost after replacement", isRetryable=True)

    _interruptAfterCheck(monkeypatch, replace)
    with CorpusRevisionContext.bind({"a": "revision-a"}):
        with pytest.raises(LexicalIndexError, match="Pinned"):
            await _dispatch(corpus, pattern="cart")
        assert corpus.log_fields["indexed"] == 1
        assert corpus.log_fields["restarts"] == 1
        # A later call never saw the pinned revision and leaves the document out.
        assert not (await _dispatch(corpus, pattern="cart")).refs

@pytest.mark.asyncio
async def test_document_counts_do_not_plan_a_parameter_array_scan_per_row(corpus: ToolContext) -> None:
    """Check both the explicit roster and the builds found by a namespace search."""
    assert isinstance(corpus.db.bind, AsyncEngine)
    statements: list[str] = []

    @event.listens_for(corpus.db.bind.sync_engine, "before_cursor_execute")
    def recordQuery(connection: object, cursor: object, statement: str, *rest: object) -> None:
        if "documents.document_id" in statement or "grep_build_receipts" in statement:
            statements.append(statement)

    for arguments in ({}, {"scope": [{"document_id": "a"}, {"document_id": "b"}]}):
        result: ToolResult = await _dispatch(corpus, pattern="cart", whole_word=True, document_counts=True, **arguments)
        assert result.error is None
        assert _getDocuments(result) == ["a", "b"]
    assert statements
    assert not [sql for sql in statements if " = ANY (" in sql]


@pytest.mark.asyncio
async def test_complete_document_counts_need_no_extra_search_pages(
    corpus: ToolContext, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Exercise both sides of the native terms limit with the three-document fixture.
    monkeypatch.setattr("shared.services.retrieval.lexical.grepindex.filter.MAXIMUM_FILTER_VALUES", 1)
    monkeypatch.setattr("shared.services.retrieval.agent_tools.grep_scope.MAXIMUM_FILTER_VALUES", 1)
    allDocuments = [{"document_id": identity} for identity in ("a", "b", "c")]
    reference = await _dispatch(corpus, pattern="cart", document_counts=True)
    pages = corpus.log_fields["pages"]
    assert _getDocuments(reference) == ["a", "b"]
    assert await _dispatch(corpus, pattern="cart", document_counts=True, scope=allDocuments) == reference
    assert corpus.log_fields["pages"] == pages
    subset = [allDocuments[0], allDocuments[2], allDocuments[0]]
    assert _getDocuments(await _dispatch(corpus, pattern="cart", document_counts=True, scope=subset)) == ["a"]
    sections = [{"document_id": "a", "section_path": "Word"}, *allDocuments[1:]]
    assert _getDocuments(await _dispatch(corpus, pattern="cart", document_counts=True, scope=sections)) == ["b"]
    corpus.document_scope = DocumentScope(exclude=frozenset({"b"}))
    denied = await _dispatch(corpus, pattern="cart", document_counts=True, scope=allDocuments)
    assert denied.error and "unknown document_id" in denied.error


@pytest.mark.asyncio
async def test_named_roster_excludes_a_document_restored_after_resolution(
    corpus: ToolContext, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("shared.services.retrieval.lexical.grepindex.filter.MAXIMUM_FILTER_VALUES", 1)
    monkeypatch.setattr("shared.services.retrieval.agent_tools.grep_scope.MAXIMUM_FILTER_VALUES", 1)

    async def changeStatus(status: str) -> None:
        async with corpus.db_factory() as database, database.begin():
            await database.execute(update(Document).where(Document.document_id == "b").values(status=status))

    await changeStatus("archived")
    _interruptRead(monkeypatch, partial(changeStatus, "active"))
    result = await _dispatch(
        corpus, pattern="cart", document_counts=True, scope=[{"document_id": "a"}, {"document_id": "c"}],
    )
    assert _getDocuments(result) == ["a"]


@pytest.mark.asyncio
async def test_large_counts_leave_room_for_a_small_search(
    corpus: ToolContext, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stalled batch of full-library reads must not starve a single document lookup."""
    # Repeat the three known IDs to reproduce a 5,673-entry request without changing the expected hits.
    roster: list[dict[str, str]] = [{"document_id": identity} for identity in ("a", "b", "c")] * 1891
    submitted: list[asyncio.Event] = [asyncio.Event() for _ in range(4)]
    blocked: asyncio.Event = asyncio.Event()
    release: asyncio.Event = asyncio.Event()

    async def countDocuments(ready: asyncio.Event) -> ToolResult:
        async with corpus.db_factory() as database:
            # Each dispatch ends its initial transaction before waiting for read admission.
            event.listen(database.sync_session, "after_commit", lambda session: ready.set(), once=True)
            return await _dispatch(
                replace(corpus, db=database, log_fields={}), pattern="cart", document_counts=True, scope=roster,
            )

    async def pauseLargeSearch() -> None:
        if asyncio.current_task() in large:
            blocked.set()
            await release.wait()

    _interruptRead(monkeypatch, *(pauseLargeSearch for _ in submitted))
    large: list[asyncio.Task[ToolResult]] = [asyncio.create_task(countDocuments(ready)) for ready in submitted]
    try:
        async with asyncio.timeout(10):
            for ready in submitted:
                await ready.wait()
            await blocked.wait()
        async with asyncio.timeout(3):
            result = await _dispatch(corpus, pattern="cart", document_counts=True, scope=[{"document_id": "a"}])
        assert _getDocuments(result) == ["a"]
    finally:
        release.set()
        results = await asyncio.gather(*large)
    assert all(_getDocuments(reply) == ["a", "b"] for reply in results)


@pytest.mark.asyncio
async def test_large_count_queue_uses_the_read_deadline_and_releases_cancelled_reads(
    corpus: ToolContext, monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered: asyncio.Event = asyncio.Event()
    roster: list[dict[str, str]] = [{"document_id": "a"}, {"document_id": "b"}]
    monkeypatch.setattr(indexed_grep, "MAXIMUM_FILTER_VALUES", 1)

    async def pause() -> None:
        entered.set()
        await asyncio.Event().wait()

    _interruptRead(monkeypatch, pause)
    async with corpus.db_factory() as database:
        holder: ToolContext = replace(corpus, db=database, log_fields={})
        read = asyncio.create_task(_dispatch(holder, pattern="cart", document_counts=True, scope=roster))
        try:
            await asyncio.wait_for(entered.wait(), timeout=10)
            with monkeypatch.context() as deadline:
                deadline.setattr(indexed_grep, "MANIFEST_READ_TIMEOUT_SECONDS", 0.1)
                with pytest.raises(LexicalIndexError, match="deadline") as failure:
                    await _dispatch(corpus, pattern="cart", document_counts=True, scope=roster)
            assert failure.value.isTimeout and failure.value.isRetryable
            assert corpus.log_fields["timeout"] == 1
            assert corpus.log_fields["wait_ms"] > 0
            assert corpus.log_fields["pages"] == 0
        finally:
            read.cancel()
            with pytest.raises(asyncio.CancelledError):
                await read

    async with asyncio.timeout(5):
        result = await _dispatch(corpus, pattern="cart", document_counts=True, scope=roster)
    assert _getDocuments(result) == ["a", "b"]
