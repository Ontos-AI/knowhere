"""Compare public grep results against the SQL tool on an isolated PostgreSQL and OpenSearch pair."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import partial
import os
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, event, select, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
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
from shared.services.retrieval.agent_tools.grep_scope import GrepScope
from shared.services.retrieval.agent_tools.registry import REGISTRY, ToolContext, ToolResult
from shared.services.retrieval.corpus_revision_context import CorpusRevisionContext
from shared.services.retrieval.document_scope import DocumentScope
from shared.services.retrieval.lexical.asyncdatabase import AsyncLexicalDatabase
from shared.services.retrieval.lexical.asynccoordination import AsyncLexicalCoordination
from shared.services.retrieval.lexical.asyncnative import AsyncOpenSearchLexicalIndex
from shared.services.retrieval.lexical.asyncruntime import AsyncOpenSearchRuntime
from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepindex.asyncwriter import AsyncGrepWriter
from shared.services.retrieval.lexical.grepindex.build import GrepBuild
from shared.services.retrieval.lexical.grepindex.compiler import GrepCompiler
from shared.services.retrieval.lexical.grepindex.lifecycle import GrepLifecycle
from shared.services.retrieval.lexical.grepindex.reader import GrepReader
from shared.services.retrieval.lexical.grepindex.response import SearchResponse
from shared.services.retrieval.lexical.grepindex.row import GrepRow
from shared.services.retrieval.lexical.grepindex.snapshot import GrepSnapshot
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
    assert corpus.log_fields["pages"] == 3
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


def _interruptRead(
    monkeypatch: pytest.MonkeyPatch, operation: Callable[[], Awaitable[None]],
) -> None:
    """Run exactly once between search windows after coverage has passed."""
    original = GrepSnapshot._search
    pending: bool = True

    async def interrupt(snapshot: GrepSnapshot, request: dict[str, object]) -> SearchResponse:
        nonlocal pending
        response: SearchResponse = await original(snapshot, request)
        if pending and ("sort" in request or "mentions" in response.aggregations):
            pending = False
            await operation()
        return response

    monkeypatch.setattr("shared.services.retrieval.lexical.grepindex.window._MAXIMUM_BUILDS", 1)
    monkeypatch.setattr(GrepSnapshot, "_search", interrupt)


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
    assert corpus.log_fields["restarts"] == 1
    assert (await _dispatch(corpus, pattern="cart", scope=[{"document_id": "a"}])).error


@pytest.mark.asyncio
@pytest.mark.parametrize("counts", [False, True])
async def test_captured_selection_survives_a_concurrent_publication(
    corpus: ToolContext, monkeypatch: pytest.MonkeyPatch, counts: bool,
) -> None:
    expected: ToolResult = await _dispatch(corpus, pattern="cart", whole_word=True, document_counts=counts)

    async def replace() -> None:
        # The former bodies remain readable for in-flight references. The new
        # revisions have no searchable text, with a verified empty receipt.
        assert not corpus.db.in_transaction()
        async with corpus.db_factory() as database, database.begin():
            for document in ("c", "a"):
                revision: str = "updated-" + document
                empty: GrepBuild = GrepCompiler.compileBuild(
                    scope=_SCOPE, documentId=document, revisionId=revision, buildId=revision, rows=[],
                )
                await database.execute(update(Document).where(Document.document_id == document).values(
                    current_job_result_id=revision, current_indexing_build_id=revision, source_file_name="latest",
                ))
                await database.execute(update(GrepBuildReceipt).where(GrepBuildReceipt.documentId == document).values(
                    id=revision, revisionId=revision, sourceBuildId=revision, sourceHash=empty.sourceHash, expectedCount=0,
                ))

    _interruptRead(monkeypatch, replace)
    actual: ToolResult = await _dispatch(corpus, pattern="cart", whole_word=True, document_counts=counts)
    assert actual == expected
    assert corpus.log_fields["restarts"] == 0
    fresh: ToolResult = await _dispatch(corpus, pattern="cart", whole_word=True, document_counts=counts)
    if counts:
        assert fresh.payload["details"]["document_counts"][0]["documents"] == [{"document_id": "b"}]
    else:
        assert fresh.refs == [{"document_id": "b", "chunk_id": "bfees"}]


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
        await _dispatch(corpus, pattern="absent", document_counts=True)
    assert corpus.log_fields["restarts"] == 1


@pytest.mark.asyncio
async def test_cancelled_read_releases_lease_and_snapshot(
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
            content="", chunk_metadata={"page_assets": ["scan"], "connect_to": [{"target": "image"}]},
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
    assert not invisible.refs and "awaiting background OCR" in invisible.text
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
            content="\t\n\u00a0\u3000\x1f", chunk_metadata={"page_assets": ["scan"]},
        ))
        database.add(DocumentChunk(
            user_id=_SCOPE.ownerId, namespace=_SCOPE.namespace, document_id="a", job_result_id="revision-a",
            chunk_id="scan", id="scan", chunk_type="page", content=None, chunk_metadata={"page_assets": ["scan"]},
        ))

    assert isinstance(corpus.db.bind, AsyncEngine)
    statements: list[str] = []

    @event.listens_for(corpus.db.bind.sync_engine, "before_cursor_execute")
    def recordQuery(connection: object, cursor: object, statement: str, *rest: object) -> None:
        if statement.startswith("SELECT"):
            statements.append(statement)

    result: ToolResult = await _dispatch(corpus, pattern="absent", whole_word=True)
    assert "a.pdf" in result.text and "awaiting background OCR" in result.text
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
    cases: list[tuple[str, object]] = [
        ("", {}), ("", None), ("", []), ("text", {"page_assets": ["scan"]}),
        *[("", {"page_assets": value}) for value in (None, [], {}, "", 0, False)],
    ]
    for content, metadata in cases:
        async with corpus.db_factory() as database, database.begin():
            await database.execute(update(DocumentChunk).where(DocumentChunk.id == "scan").values(
                content=content, chunk_metadata=metadata,
            ))
        result = await _dispatch(corpus, pattern="absent", whole_word=True)
        assert not result.error and not result.payload["details"], (content, metadata)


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

    # Simulate a large previously captured roster after revocation. The
    # final query must still detect loss of access in one observation.
    pins["b"], pins["missing-0"] = pins["missing-0"], pins["b"]
    scope: GrepScope = GrepScope(pins, {}, [], {}, {})
    documents: set[str] = set(await corpus.db.scalars(
        select(DocumentChunk.document_id).where(scope.allowChunks(set(pins)))
    ))
    assert documents == {"a"}
    assert await scope.loadPendingNote(corpus) is None
    with pytest.raises(LexicalIndexError, match="access changed"):
        await scope.checkAccess(corpus)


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
    async def replace() -> None:
        async with corpus.db_factory() as database, database.begin():
            await database.execute(update(Document).where(Document.document_id == "a").values(
                current_job_result_id="replacement",
            ))
        raise LexicalIndexError("Snapshot lost after replacement", isRetryable=True)

    _interruptRead(monkeypatch, replace)
    with CorpusRevisionContext.bind({"a": "revision-a"}), pytest.raises(LexicalIndexError, match="Pinned"):
        await _dispatch(corpus, pattern="cart", document_counts=True)
    assert corpus.log_fields["indexed"] == 1
    assert corpus.log_fields["restarts"] == 1
