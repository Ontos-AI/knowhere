"""API publication of immutable candidates in an admitted private grep index."""

import asyncio
from collections.abc import Awaitable, Callable

from shared.services.retrieval.lexical.asyncnative import AsyncOpenSearchLexicalIndex
from shared.services.retrieval.lexical.grepindex.bulk import GrepBulk
from shared.services.retrieval.lexical.grepindex.identity import GrepIdentity
from shared.services.retrieval.lexical.grepindex.response import SearchResponse
from shared.services.retrieval.lexical.grepindex.verification import BuildVerification
from shared.services.retrieval.lexical.grepindex.build import GrepBuild


class AsyncGrepWriter:
    def __init__(self, native: AsyncOpenSearchLexicalIndex, *, indexUuid: str,
                 maximumBulkBytes: int = 4 * 1024 * 1024) -> None:
        self._native: AsyncOpenSearchLexicalIndex = native
        self._bulk: GrepBulk = GrepBulk(native.indexName, indexUuid, maximumBulkBytes)

    async def writeBuild(self, build: GrepBuild, *,
                   beforeBatch: Callable[[], Awaitable[None]] | None = None) -> None:
        self._bulk.checkIdentity(await self._native.getIndexUuid())
        requests = self._bulk.createRequests(build)
        while (batch := await asyncio.to_thread(next, requests, None)) is not None:
            if beforeBatch is not None:
                await beforeBatch()
            response: object = await self._native._request(
                "POST", f"/{self._native.indexName}/_bulk?refresh=false", textBody=batch.textBody,
            )
            self._bulk.checkItems(batch, response)
        SearchResponse.checkShards(await self._native._request("POST", f"/{self._native.indexName}/_refresh"))
        await self.verifyBuild(build)

    async def verifyBuild(self, build: GrepBuild) -> None:
        check: BuildVerification = BuildVerification.forGrep(
            self._native.indexName, build, maximumBytes=self._bulk.maximumBytes,
        )
        # Exact comparisons can read both projections from the staging file.
        pages = check.getPages()
        while (page := await asyncio.to_thread(next, pages, None)) is not None:
            response = await self._native._request("POST", check.path, payload=page.request)
            await asyncio.to_thread(check.checkPage, page, response)
        name = self._native.indexName
        configuration = await self._native._request("GET", GrepIdentity.getAnalysisPath(name))
        self._bulk.checkIdentity(GrepIdentity.getVerifiedUuid(name, configuration))

    async def deleteBuild(self, buildId: str) -> bool:
        self._bulk.checkIdentity(await self._native.getIndexUuid())
        response: object = await self._native._request(
            "POST", f"/{self._native.indexName}/_delete_by_query?refresh=true",
            payload=self._bulk.getDeleteQuery(buildId),
        )
        if not self._bulk.isDeleted(response):
            return False
        remaining: object = await self._native._request(
            "POST", f"/{self._native.indexName}/_search?allow_partial_search_results=false",
            payload=self._bulk.getRemainingQuery(buildId),
        )
        return self._bulk.verifyDeletion(remaining, await self._native.getIndexUuid())
