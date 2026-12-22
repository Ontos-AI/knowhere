"""Use one PIT across coverage, filtered buckets and ordered matches."""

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
from shared.services.retrieval.lexical.grepindex.sections import GrepSections
from shared.services.retrieval.lexical.grepindex.window import GrepWindow

_SORT: tuple[str, ...] = ("documentId", "sortOrder", "chunkId", "rowId")
_DENSE_THRESHOLD: int = 4096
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

    def _getFilters(self, window: GrepWindow) -> list[dict[str, object]]:
        filters: list[dict[str, object]] = [*self._baseFilters, window.getFilter()]
        if self._chunkTypes is not None:
            filters.append({"terms": {"chunkType": self._chunkTypes}})
        return filters

    async def findDocuments(self, terms: tuple[str, ...], *, wholeWord: bool) -> dict[str, set[str]]:
        results: dict[str, set[str]] = {term: set() for term in terms}
        for predicates in GrepPredicates.getWindows(terms, wholeWord):
            queries: dict[str, dict[str, object]] = predicates.getQueries(named=False)
            for windows in self._selection.getSearchWindows():
                for window in windows:
                    filters: list[dict[str, object]] = self._getFilters(window)
                    response: SearchResponse = await self._search({
                        "query": {"bool": {"filter": filters}},
                        "aggs": {"mentions": {
                            "filters": {"filters": queries},
                            "aggs": {"builds": window.getAggregation()},
                        }},
                    })
                    GrepGroups.collectDocuments(window, response, predicates.getLabels(), results)
        return results

    async def findMatches(self, terms: tuple[str, ...], *, wholeWord: bool, firstPerSection: bool = False) -> AsyncIterator[GrepHit]:
        predicates: tuple[GrepPredicates, ...] = tuple(GrepPredicates.getWindows(terms, wholeWord))
        if not predicates:
            return
        for windows in self._selection.getSearchWindows():
            # Each stream retains one page. Share the page budget across streams.
            size: int = max(1, self._pageSize // (len(windows) * len(predicates)))
            streams: list[AsyncIterator[GrepHit]] = [
                self._readPages(window, batch, size, firstPerSection and len(predicates) == 1 and len(windows) == 1)
                for window in windows for batch in predicates
            ]
            async for hit in GrepMatches.merge(streams, terms):
                yield hit

    async def _readPages(self, window: GrepWindow, predicates: GrepPredicates, size: int,
                         firstPerSection: bool) -> AsyncIterator[GrepHit]:
        query: dict[str, object] = {
            "filter": self._getFilters(window),
            "should": list(predicates.getQueries(named=True).values()), "minimum_should_match": 1,
        }
        labels: dict[str, tuple[str, ...]] = predicates.getLabels()
        sort: list[dict[str, str]] = [{name: "asc"} for name in _SORT]
        request: dict[str, object] = {
            "size": size, "query": {"bool": query}, "sort": sort,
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
            # With multiple predicates the first hit can differ per term. Only
            # group when all labels describe the very same phrase.
            if not received and firstPerSection and len(labels) == 1 and total > _DENSE_THRESHOLD:
                grouped: SearchResponse = await self._search({
                    "query": {"bool": query}, "aggs": {"sections": GrepSections.getAggregation(sort)},
                })
                first: list[GrepHit] | None = GrepSections.collect(
                    grouped, total=total, indexName=self._native.indexName, window=window,
                    chunkTypes=self._chunkTypes, labels=labels,
                )
                if first is not None:
                    for hit in first:
                        yield hit
                    return
            for native in response.hits.hits:
                hit: GrepHit = GrepMatches.decode(
                    native, indexName=self._native.indexName, window=window,
                    chunkTypes=self._chunkTypes, labels=labels,
                )
                if cursor is not None and hit.order <= cursor:
                    raise LexicalIndexError("Grep source order did not advance", isRetryable=True)
                cursor = hit.order
                received += 1
                yield hit
