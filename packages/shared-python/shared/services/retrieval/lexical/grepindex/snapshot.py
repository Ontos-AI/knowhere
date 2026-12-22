"""Use one PIT across coverage, filtered buckets, direct matches and exceptions."""

from collections.abc import AsyncIterator
import json

from shared.services.retrieval.lexical.asyncnative import AsyncOpenSearchLexicalIndex
from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepindex.groups import GrepGroups
from shared.services.retrieval.lexical.grepindex.hit import GrepHit
from shared.services.retrieval.lexical.grepindex.mapping import GrepMapping
from shared.services.retrieval.lexical.grepindex.matches import GrepMatches
from shared.services.retrieval.lexical.grepindex.predicates import GrepPredicates
from shared.services.retrieval.lexical.grepindex.response import SearchResponse
from shared.services.retrieval.lexical.grepindex.window import GrepWindow

_SORT: tuple[str, ...] = ("documentId", "sortOrder", "chunkId", "rowId")
_MAXIMUM_BYTES: int = 1024 * 1024


class GrepSnapshot:
    def __init__(self, native: AsyncOpenSearchLexicalIndex, *, scope: str, pointId: str,
                 selection: GrepWindow, chunkTypes: tuple[str, ...] | None, pageSize: int) -> None:
        self._native: AsyncOpenSearchLexicalIndex = native
        self._selection: GrepWindow = selection
        self._chunkTypes: tuple[str, ...] | None = chunkTypes
        self._pageSize: int = pageSize
        self._baseFilters: list[dict[str, object]] = [
            {"term": {name: value}} for name, value in
            {"scope": scope, **GrepMapping.buildMetadata()}.items()
        ]
        self.pointId: str = pointId
        self.pages: int = 0

    async def _search(self, request: dict[str, object]) -> SearchResponse:
        payload: dict[str, object] = {
            "size": 0, "track_total_hits": True, "pit": {"id": self.pointId, "keep_alive": "2m"},
            **request,
        }
        if len(json.dumps(payload, ensure_ascii=False).encode()) > _MAXIMUM_BYTES:
            raise LexicalIndexError("Grep request exceeds byte budget", isSizeLimit=True)
        body: object = await self._native._request(
            "POST", "/_search?allow_partial_search_results=false", payload=payload,
        )
        self.pages += 1
        response: SearchResponse = SearchResponse.decode(body)
        if response.pit_id is not None:
            self.pointId = response.pit_id
        return response

    async def verifyCoverage(self) -> None:
        # Verify the selected builds without the caller's term, section or type filters.
        for window in self._selection.getCoverageWindows():
            filters: list[dict[str, object]] = [
                *self._baseFilters, {"terms": {"binding": list(window.builds)}},
            ]
            response: SearchResponse = await self._search({
                "query": {"bool": {"filter": filters}},
                "aggs": {"builds": window.getAggregation()},
            })
            GrepGroups.checkCoverage(window, response)

    def _getFilters(self, window: GrepWindow, needsVerification: bool | None) -> list[dict[str, object]]:
        filters: list[dict[str, object]] = [*self._baseFilters, window.getFilter()]
        if self._chunkTypes is not None:
            filters.append({"terms": {"chunkType": self._chunkTypes}})
        if needsVerification is not None:
            filters.append({"term": {"needsVerification": needsVerification}})
        return filters

    async def findDocuments(self, terms: tuple[str, ...], *, wholeWord: bool) -> dict[str, set[str]]:
        results: dict[str, set[str]] = {term: set() for term in terms}
        for predicates in GrepPredicates.getWindows(terms, wholeWord):
            queries: dict[str, dict[str, object]] = predicates.getQueries(named=False)
            for windows in self._selection.getSearchWindows():
                for window in windows:
                    filters: list[dict[str, object]] = self._getFilters(window, None if wholeWord else False)
                    response: SearchResponse = await self._search({
                        "query": {"bool": {"filter": filters}},
                        "aggs": {"mentions": {
                            "filters": {"filters": queries},
                            "aggs": {"builds": window.getAggregation()},
                        }},
                    })
                    GrepGroups.collectDocuments(window, response, predicates.getLabels(), results)
        return results

    def findMatches(self, terms: tuple[str, ...], *, wholeWord: bool) -> AsyncIterator[GrepHit]:
        predicates: tuple[GrepPredicates, ...] = tuple(GrepPredicates.getWindows(terms, wholeWord))
        return self._findRows(terms, predicates, None if wholeWord else False)

    def findExceptions(self) -> AsyncIterator[GrepHit]:
        return self._findRows((), (None,), True)

    async def _findRows(self, terms: tuple[str, ...], predicates: tuple[GrepPredicates | None, ...],
                        needsVerification: bool | None) -> AsyncIterator[GrepHit]:
        if not predicates:
            return
        for windows in self._selection.getSearchWindows():
            # Each stream retains one page. Share the page budget across streams.
            size: int = max(1, self._pageSize // (len(windows) * len(predicates)))
            streams: list[AsyncIterator[GrepHit]] = [
                self._readPages(window, batch, needsVerification, size)
                for window in windows for batch in predicates
            ]
            async for hit in GrepMatches.merge(streams, terms):
                yield hit

    async def _readPages(self, window: GrepWindow, predicates: GrepPredicates | None,
                         needsVerification: bool | None, size: int) -> AsyncIterator[GrepHit]:
        query: dict[str, object] = {"filter": self._getFilters(window, needsVerification)}
        labels: dict[str, tuple[str, ...]] = {}
        if predicates is not None:
            labels = predicates.getLabels()
            query.update(should=list(predicates.getQueries(named=True).values()), minimum_should_match=1)
        request: dict[str, object] = {
            "size": size, "query": {"bool": query}, "sort": [{name: "asc"} for name in _SORT],
        }
        cursor: tuple[str, int, str, str] | None = None
        total: int | None = None
        received: int = 0
        while total is None or received < total:
            if cursor is not None:
                request["search_after"] = cursor
            response: SearchResponse = await self._search(request)
            if total is None:
                total = response.hits.total.value
            if total != response.hits.total.value or len(response.hits.hits) != min(size, total - received):
                raise LexicalIndexError("Incomplete grep hit page", isRetryable=True)
            for native in response.hits.hits:
                hit: GrepHit = GrepMatches.decode(
                    native, indexName=self._native.indexName, window=window,
                    chunkTypes=self._chunkTypes, labels=labels, needsVerification=needsVerification,
                )
                if cursor is not None and hit.order <= cursor:
                    raise LexicalIndexError("Grep source order did not advance", isRetryable=True)
                cursor = hit.order
                received += 1
                yield hit
