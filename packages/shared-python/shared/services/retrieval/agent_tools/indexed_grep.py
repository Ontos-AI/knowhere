"""Search the whole physical index, then check and load the matches in one read-only transaction.

The search holds no lease and no transaction. Up to 1,000 matching chunks need one
transaction after it. A scope adds one before it, and more matches add one per
further 1,000.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime
from time import perf_counter
from weakref import WeakKeyDictionary

from sqlalchemy.exc import SQLAlchemyError

from shared.core.config import settings
from shared.models.database.grepnamespace import GrepNamespaceIndex
from shared.services.retrieval.agent_tools.grep_candidates import MAXIMUM_BATCH_CHUNKS, GrepCandidates
from shared.services.retrieval.agent_tools.grep_scope import GrepScope, InvalidGrepScope, PublishedDuringSearch
from shared.services.retrieval.agent_tools.registry import ToolContext, ToolResult
from shared.services.retrieval.agent_tools.term_matching import TermSections
from shared.services.retrieval.corpus_revision_context import CorpusRevisionContext
from shared.services.retrieval.execution.postgresql_snapshot import open_postgresql_snapshot
from shared.services.retrieval.lexical.asynccoordination import AsyncLexicalCoordination
from shared.services.retrieval.lexical.asyncdatabase import AsyncLexicalDatabase
from shared.services.retrieval.lexical.asyncnative import AsyncOpenSearchLexicalIndex
from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepindex.filter import MAXIMUM_FILTER_VALUES
from shared.services.retrieval.lexical.grepindex.hit import GrepHit
from shared.services.retrieval.lexical.grepindex.reader import GrepReader
from shared.services.retrieval.lexical.manifest_publication import MANIFEST_READ_TIMEOUT_SECONDS
from shared.services.retrieval.lexical.recency import LexicalRecency
from shared.services.retrieval.lexical.scope import LexicalScope

# Leave headroom in the shared native client for ranking and ingestion.
_MAXIMUM_READS: int = 4
_MAXIMUM_ATTEMPTS: int = 2


@dataclass(frozen=True)
class _ReadSlots:
    shared: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(_MAXIMUM_READS))
    largeCounts: asyncio.Lock = field(default_factory=asyncio.Lock)


_slots: WeakKeyDictionary[asyncio.AbstractEventLoop, _ReadSlots] = WeakKeyDictionary()

_RenderDocuments = Callable[[list[tuple[str, list[str]]]], ToolResult]
# Loads what the rows show. The returned function renders them once they have snippets.
_PrepareSections = Callable[[list[TermSections], GrepScope], Awaitable[Callable[[], ToolResult]]]


@dataclass(frozen=True)
class IndexedGrep:
    terms: tuple[str, ...]
    wholeWord: bool
    documentCounts: bool
    chunkTypes: tuple[str, ...]
    limit: int
    contextChars: int

    async def run(
        self, ctx: ToolContext, *, rawScope: object, renderDocuments: _RenderDocuments, prepareSections: _PrepareSections,
    ) -> ToolResult:
        await ctx.db.commit()
        slots: _ReadSlots = _slots.setdefault(asyncio.get_running_loop(), _ReadSlots())
        isLargeCount: bool = self.documentCounts and isinstance(rawScope, list) and len(rawScope) > MAXIMUM_FILTER_VALUES
        ctx.log_fields.update(
            indexed=1, large_count=int(isLargeCount), chunks=0, text_bytes=0, pages=0, snapshot_ms=0, restarts=0,
        )
        queued: float = perf_counter()
        admitted: float | None = None
        try:
            # Queue large counts before taking a shared slot. Resolving several
            # full rosters at once can stall even a single-document lookup.
            async with (
                asyncio.timeout(MANIFEST_READ_TIMEOUT_SECONDS),
                slots.largeCounts if isLargeCount else nullcontext(),
                slots.shared,
            ):
                admitted = perf_counter()
                return await self._readWithRetry(ctx, rawScope, renderDocuments, prepareSections)
        except InvalidGrepScope as error:
            return ToolResult(text="", error=f"grep: {error}")
        except TimeoutError as error:
            ctx.log_fields["timeout"] = 1
            raise LexicalIndexError("Grep exceeded its deadline", isRetryable=True, isTimeout=True) from error
        except SQLAlchemyError:
            # Bound parameters and SQL may include private terms and row IDs.
            raise LexicalIndexError("Grep source is unavailable", isRetryable=True) from None
        finally:
            # A request may time out or be cancelled while still in the queue.
            ctx.log_fields["wait_ms"] = round(((admitted if admitted is not None else perf_counter()) - queued) * 1000)

    async def _readWithRetry(
        self, ctx: ToolContext, rawScope: object, renderDocuments: _RenderDocuments, prepareSections: _PrepareSections,
    ) -> ToolResult:
        readDocuments: set[str] = set()
        earliest: datetime | None = None
        failures: int = 0
        isUnavailable: bool = False
        while True:
            scope: GrepScope = GrepScope(ctx, readDocuments=readDocuments, earliest=earliest)
            try:
                if ctx.document_scope.include == frozenset() or (
                    isUnavailable and not await self._openIndex(ctx, scope)
                ):
                    if rawScope is not None:
                        async with open_postgresql_snapshot(ctx.db):
                            await scope.resolveTargets(rawScope)
                    return await self._renderNothing(scope, renderDocuments, prepareSections)
                return await self._read(ctx, scope, rawScope, renderDocuments, prepareSections)
            except PublishedDuringSearch as change:
                # Happens once: the next search starts after a known database time.
                earliest = change.observedAt
            except LexicalIndexError as error:
                if error.isTimeout:
                    ctx.log_fields["timeout"] = 1
                if (error.isIndexClosed or error.isIndexMissing) and not isUnavailable:
                    isUnavailable = True
                    await ctx.db.rollback()
                    continue
                failures += 1
                if not error.isRetryable or failures >= _MAXIMUM_ATTEMPTS:
                    ctx.log_fields["exhausted"] = 1
                    await ctx.db.rollback()
                    raise
            await ctx.db.rollback()
            ctx.log_fields["restarts"] += 1

    async def _openIndex(self, ctx: ToolContext, scope: GrepScope) -> bool:
        """Open an index that was closed while idle. False if the namespace has nothing to search."""
        async with open_postgresql_snapshot(ctx.db):
            if not await scope.hasDocuments():
                return False
            await scope.requireIndex()
        assert ctx.db.bind is not None
        native: AsyncOpenSearchLexicalIndex = self._createNative(ctx)
        try:
            await AsyncLexicalCoordination(AsyncLexicalDatabase(ctx.db.bind)).ensureIndex(
                scope=self._getNamespace(ctx), native=native)
        finally:
            native.close()
        ctx.log_fields["reopened"] = 1
        return True

    async def _read(
        self, ctx: ToolContext, scope: GrepScope, rawScope: object,
        renderDocuments: _RenderDocuments, prepareSections: _PrepareSections,
    ) -> ToolResult:
        if rawScope is not None:
            async with open_postgresql_snapshot(ctx.db):
                await scope.resolveTargets(rawScope, documentCounts=self.documentCounts)
        elif CorpusRevisionContext.get_pins() is not None:
            # A pin may name a just-committed build. Do not estimate its read time
            # from a later clock reply, or retry against a different publication.
            async with open_postgresql_snapshot(ctx.db):
                await scope.requireIndex()
        candidates: GrepCandidates = GrepCandidates(
            ctx, scope, self.terms, self.wholeWord, self.contextChars, self.limit,
        )
        namespace: LexicalScope = self._getNamespace(ctx)
        LexicalRecency.recordAccess(namespace.fingerprint, registry=GrepNamespaceIndex)
        native: AsyncOpenSearchLexicalIndex = self._createNative(ctx)
        matched: dict[str, set[str]] = {}
        pending: list[GrepHit] = []
        started: float = perf_counter()
        scope.startSearch()
        try:
            async with GrepReader(native, scope=namespace).openSnapshot(
                scope=scope.getSearchFilter(), chunkTypes=self.chunkTypes or None,
            ) as snapshot:
                try:
                    if self.documentCounts:
                        matched = await snapshot.findBuilds(self.terms, wholeWord=self.wholeWord)
                    else:
                        async for hit in snapshot.findMatches(self.terms, wholeWord=self.wholeWord, firstPerSection=True):
                            if len(pending) >= MAXIMUM_BATCH_CHUNKS:
                                async with open_postgresql_snapshot(ctx.db):
                                    await scope.confirmIndex(snapshot.indexUuid)
                                    await candidates.add(pending)
                                pending = []
                            pending.append(hit)
                finally:
                    ctx.log_fields["pages"] += snapshot.pages
                    ctx.log_fields["snapshot_ms"] += round((perf_counter() - started) * 1000)
        finally:
            native.close()

        async with open_postgresql_snapshot(ctx.db):
            await scope.confirmIndex(snapshot.indexUuid)
            await scope.checkAccess()
            if self.documentCounts:
                return renderDocuments(await candidates.listDocuments(matched))
            await candidates.add(pending)
            sections: list[TermSections] = candidates.listSections()
            render: Callable[[], ToolResult] = await prepareSections(sections, scope)
            batches: list[list[GrepHit]] = candidates.batchVisible(sections)
            texts: dict[str, str] = await candidates.loadTexts(batches[0]) if batches else {}
        # Matching text can take a while. No connection is held for it.
        await candidates.addSnippets(texts)
        for batch in batches[1:]:
            async with open_postgresql_snapshot(ctx.db):
                await scope.checkAccess()
                texts = await candidates.loadTexts(batch)
            await candidates.addSnippets(texts)
        return render()

    async def _renderNothing(
        self, scope: GrepScope, renderDocuments: _RenderDocuments, prepareSections: _PrepareSections,
    ) -> ToolResult:
        if self.documentCounts:
            return renderDocuments([(term, []) for term in self.terms])
        return (await prepareSections([], scope))()

    @staticmethod
    def _getNamespace(ctx: ToolContext) -> LexicalScope:
        return LexicalScope(ownerId=ctx.user_id, namespace=ctx.namespace)

    @classmethod
    def _createNative(cls, ctx: ToolContext) -> AsyncOpenSearchLexicalIndex:
        namespace: LexicalScope = cls._getNamespace(ctx)
        return AsyncOpenSearchLexicalIndex(
            endpoint=settings.KNOWHERE_OPENSEARCH_URL, scope=namespace,
            indexPrefix=settings.KNOWHERE_OPENSEARCH_INDEX_PREFIX,
        ).forGrep(namespace)
