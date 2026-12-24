"""Snapshot lifecycle for one physical grep index."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from loguru import logger

from shared.services.retrieval.lexical.asyncnative import AsyncOpenSearchLexicalIndex
from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepindex.filter import GrepFilter
from shared.services.retrieval.lexical.grepindex.response import SearchResponse
from shared.services.retrieval.lexical.grepindex.snapshot import GrepSnapshot
from shared.services.retrieval.lexical.scope import LexicalScope


class GrepReader:
    def __init__(self, native: AsyncOpenSearchLexicalIndex, *, scope: LexicalScope,
                 indexUuid: str, pageSize: int = 512) -> None:
        if scope.corpusKind != "private" or not indexUuid or not 0 < pageSize <= 1500:
            raise LexicalIndexError("Invalid grep snapshot parameters")
        self._native: AsyncOpenSearchLexicalIndex = native
        self._scope: str = scope.fingerprint
        self._indexUuid: str = indexUuid
        self._pageSize: int = pageSize

    @asynccontextmanager
    async def openSnapshot(self, *, scope: GrepFilter | None = None,
                           chunkTypes: tuple[str, ...] | None = None) -> AsyncIterator[GrepSnapshot]:
        """Hits include replaced and unpublished builds. The caller keeps the committed ones."""
        path: str = f"/{self._native.indexName}/_search/point_in_time?keep_alive=2m&allow_partial_pit_creation=false"
        # If cancellation races creation, collect the response and close the
        # returned PIT before the caller gives up its lease and native handle.
        opening: asyncio.Task[object] = asyncio.create_task(self._native._request("POST", path))
        try:
            opened: object = await asyncio.shield(opening)
        except asyncio.CancelledError:
            try:
                pending: object = await opening
            except LexicalIndexError:
                # Nothing was opened. The caller must still see its cancellation.
                pending = None
            point: object = pending.get("pit_id") if isinstance(pending, dict) else None
            if isinstance(point, str) and point:
                await self._closeSnapshot(point)
            raise
        identity: object = opened.get("pit_id") if isinstance(opened, dict) else None
        if not isinstance(identity, str) or not identity:
            raise LexicalIndexError("Missing grep point in time", isRetryable=True)
        snapshot: GrepSnapshot = GrepSnapshot(
            self._native, namespace=self._scope, pointId=identity,
            scope=scope, chunkTypes=chunkTypes, pageSize=self._pageSize,
        )
        try:
            SearchResponse.checkShards(opened)
            if await self._native.getIndexUuid() != self._indexUuid:
                raise LexicalIndexError("Grep snapshot index changed", isRetryable=True)
            yield snapshot
        finally:
            closing: asyncio.Task[None] = asyncio.create_task(self._closeSnapshot(snapshot.pointId))
            try:
                await asyncio.shield(closing)
            except asyncio.CancelledError:
                await closing
                raise

    async def _closeSnapshot(self, pointId: str) -> None:
        """Release the snapshot early. It expires by itself, so a failure must not replace the read's outcome."""
        try:
            await self._requestClosure(pointId)
        except LexicalIndexError as error:
            logger.warning("Grep snapshot closure deferred to expiry: registry_id={}, error_type={}",
                           self._scope, type(error).__name__)

    async def _requestClosure(self, pointId: str) -> None:
        closed: object = await self._native._request(
            "DELETE", "/_search/point_in_time", payload={"pit_id": [pointId]},
        )
        results: object = closed.get("pits") if isinstance(closed, dict) else None
        if (not isinstance(results, list) or len(results) != 1
                or not isinstance(results[0], dict) or results[0].get("successful") is not True
                or results[0].get("pit_id") != pointId):
            raise LexicalIndexError("Grep snapshot closure was not confirmed", isRetryable=True)
