"""Search the whole physical index, then keep the matches of committed, visible documents."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from dataclasses import dataclass
from time import perf_counter
from weakref import WeakKeyDictionary

from sqlalchemy.exc import SQLAlchemyError

from shared.services.retrieval.agent_tools.grep_candidates import GrepCandidates
from shared.services.retrieval.agent_tools.grep_scope import GrepScope, InvalidGrepScope
from shared.services.retrieval.agent_tools.registry import ToolContext, ToolResult
from shared.services.retrieval.agent_tools.term_matching import TermSections
from shared.services.retrieval.execution.postgresql_snapshot import open_postgresql_snapshot
from shared.services.retrieval.lexical.asyncdatabase import AsyncLexicalDatabase
from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepindex.lifecycle import GrepIndexLease, GrepLifecycle
from shared.services.retrieval.lexical.asyncnative import AsyncOpenSearchLexicalIndex
from shared.services.retrieval.lexical.grepindex.reader import GrepReader
from shared.services.retrieval.lexical.manifest_publication import MANIFEST_READ_TIMEOUT_SECONDS
from shared.services.retrieval.lexical.scope import LexicalScope

# Leave headroom in the shared native client for ranking and ingestion.
_MAXIMUM_READS: int = 4
_MAXIMUM_ATTEMPTS: int = 2
_slots: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = WeakKeyDictionary()

_RenderDocuments = Callable[[list[tuple[str, list[str]]]], ToolResult]
_RenderSections = Callable[[list[TermSections], GrepScope], Awaitable[ToolResult]]


@dataclass(frozen=True)
class IndexedGrep:
    terms: tuple[str, ...]
    wholeWord: bool
    documentCounts: bool
    chunkTypes: tuple[str, ...]
    limit: int
    contextChars: int

    async def run(
        self, ctx: ToolContext, *, rawScope: object, renderDocuments: _RenderDocuments, renderSections: _RenderSections,
    ) -> ToolResult:
        await ctx.db.commit()
        if ctx.db.bind is None:
            raise LexicalIndexError("Grep needs an active database", isRetryable=True)
        namespace: LexicalScope = LexicalScope(ownerId=ctx.user_id, namespace=ctx.namespace)
        lifecycle: GrepLifecycle = GrepLifecycle(AsyncLexicalDatabase(ctx.db.bind))
        readDocuments: set[str] = set()
        admission: asyncio.Semaphore = _slots.setdefault(
            asyncio.get_running_loop(), asyncio.Semaphore(_MAXIMUM_READS),
        )
        queued: float = perf_counter()
        try:
            async with asyncio.timeout(MANIFEST_READ_TIMEOUT_SECONDS), admission:
                ctx.log_fields.update(
                    indexed=1, wait_ms=round((perf_counter() - queued) * 1000), chunks=0, text_bytes=0,
                    pages=0, snapshot_ms=0, restarts=0,
                )
                for attempt in range(_MAXIMUM_ATTEMPTS):
                    try:
                        # Retired builds are protected only for leases acquired before retirement.
                        guard = (lifecycle.acquireAsync(scope=namespace, kind="read")
                                 if await GrepScope.hasDocuments(ctx) else nullcontext(None))
                        async with guard as lease:
                            scope: GrepScope = await GrepScope.capture(
                                ctx, rawScope, lease=lease, readDocuments=readDocuments,
                            )
                            result: ToolResult = await self._search(
                                ctx, scope, lease, namespace, renderDocuments, renderSections,
                            )
                            # An unscoped list decides its documents last. All other
                            # results were prepared after that decision.
                            if not self.documentCounts or scope.filter is not None:
                                await scope.checkAccess()
                            return result
                    except LexicalIndexError as error:
                        await ctx.db.rollback()
                        if error.isTimeout:
                            ctx.log_fields["timeout"] = 1
                        if not error.isRetryable or attempt + 1 >= _MAXIMUM_ATTEMPTS:
                            ctx.log_fields["exhausted"] = 1
                            raise
                        ctx.log_fields["restarts"] += 1
        except InvalidGrepScope as error:
            return ToolResult(text="", error=f"grep: {error}")
        except TimeoutError as error:
            ctx.log_fields["timeout"] = 1
            raise LexicalIndexError("Grep exceeded its deadline", isRetryable=True, isTimeout=True) from error
        except SQLAlchemyError:
            # Bound parameters and SQL may include private terms and row IDs.
            raise LexicalIndexError("Grep source is unavailable", isRetryable=True) from None
        raise LexicalIndexError("Grep did not complete", isRetryable=True)

    async def _search(
        self, ctx: ToolContext, scope: GrepScope, lease: GrepIndexLease[AsyncOpenSearchLexicalIndex] | None,
        namespace: LexicalScope, renderDocuments: _RenderDocuments, renderSections: _RenderSections,
    ) -> ToolResult:
        if lease is None:
            if self.documentCounts:
                return renderDocuments([(term, []) for term in self.terms])
            return await renderSections([], scope)
        candidates: GrepCandidates = GrepCandidates(
            ctx, scope, self.terms, self.wholeWord, self.contextChars, self.limit,
        )
        reader: GrepReader = GrepReader(lease.native, scope=namespace, indexUuid=lease.indexUuid)
        started: float = perf_counter()
        matched: dict[str, set[str]] = {}
        sections: list[TermSections] = []
        async with reader.openSnapshot(scope=scope.filter, chunkTypes=self.chunkTypes or None) as snapshot:
            try:
                if self.documentCounts:
                    matched = await snapshot.findBuilds(self.terms, wholeWord=self.wholeWord)
                else:
                    sections = await candidates.collectSections(snapshot)
            finally:
                ctx.log_fields["pages"] += snapshot.pages
                ctx.log_fields["snapshot_ms"] += round((perf_counter() - started) * 1000)
        if self.documentCounts:
            return renderDocuments(await candidates.listDocuments(matched))
        await candidates.hydrate(sections)
        # Host relationships and pending-page metadata must belong to
        # the same SQL observation as their retained-row check.
        async with open_postgresql_snapshot(ctx.db):
            return await renderSections(sections, scope)
