"""Use one PIT across build groups and ordered matches."""

from collections.abc import AsyncIterator
import json

from shared.services.retrieval.lexical.asyncnative import AsyncOpenSearchLexicalIndex
from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepindex.filter import GrepFilter
from shared.services.retrieval.lexical.grepindex.groups import GrepGroups
from shared.services.retrieval.lexical.grepindex.hit import GrepHit
from shared.services.retrieval.lexical.grepindex.mapping import GrepMapping
from shared.services.retrieval.lexical.grepindex.matches import GrepMatches
from shared.services.retrieval.lexical.grepindex.predicates import GrepPredicates
from shared.services.retrieval.lexical.grepindex.response import SearchResponse
from shared.services.retrieval.lexical.grepindex.sections import GrepSections

_SORT: tuple[str, ...] = ("documentId", "sortOrder", "chunkId", "rowId", "buildId")
# A build list needs no named queries, so one search can carry more terms.
_MAXIMUM_LABELS: int = 128
_DENSE_THRESHOLD: int = 4096
_MAXIMUM_BYTES: int = 1024 * 1024


class GrepSnapshot:
    def __init__(self, native: AsyncOpenSearchLexicalIndex, *, namespace: str, pointId: str,
                 scope: GrepFilter | None, chunkTypes: tuple[str, ...] | None, pageSize: int) -> None:
        self._native: AsyncOpenSearchLexicalIndex = native
        self._scope: GrepFilter | None = scope
        self._clauses: tuple[dict[str, object] | None, ...] = (None,) if scope is None else tuple(scope.getClauses())
        self._chunkTypes: tuple[str, ...] | None = chunkTypes
        self._pageSize: int = pageSize
        self._baseFilters: list[dict[str, object]] = GrepMapping.buildFilters(namespace)
        self.pointId: str = pointId
        # Set by the reader before the first search.
        self.indexUuid: str = ""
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

    def _getFilters(self, clause: dict[str, object] | None) -> list[dict[str, object]]:
        filters: list[dict[str, object]] = [*self._baseFilters]
        if clause is not None:
            filters.append(clause)
        if self._chunkTypes is not None:
            filters.append({"terms": {"chunkType": self._chunkTypes}})
        return filters

    async def findBuilds(self, terms: tuple[str, ...], *, wholeWord: bool) -> dict[str, set[str]]:
        """Every build with a matching row, per term."""
        results: dict[str, set[str]] = {term: set() for term in terms}
        for predicates in GrepPredicates.getWindows(terms, wholeWord, maximum=_MAXIMUM_LABELS):
            labels: dict[str, tuple[str, ...]] = predicates.getLabels()
            for clause in self._clauses:
                groups: GrepGroups = GrepGroups(self._getFilters(clause), predicates.getQueries(named=False))
                for request in groups.getRequests():
                    groups.accept(await self._search(request))
                for label, counts in groups.getCounts().items():
                    for term in labels[label]:
                        results[term].update(counts)
        return results

    async def findMatches(self, terms: tuple[str, ...], *, wholeWord: bool, firstPerSection: bool = False) -> AsyncIterator[GrepHit]:
        predicates: tuple[GrepPredicates, ...] = tuple(GrepPredicates.getWindows(terms, wholeWord))
        streamCount: int = len(self._clauses) * len(predicates)
        if not streamCount:
            return
        # Each stream retains one page. Share the page budget across streams.
        size: int = max(1, self._pageSize // streamCount)
        streams: list[AsyncIterator[GrepHit]] = [
            self._readPages(clause, batch, size, firstPerSection and streamCount == 1)
            for clause in self._clauses for batch in predicates
        ]
        async for hit in GrepMatches.merge(streams, terms):
            yield hit

    async def _readPages(self, clause: dict[str, object] | None, predicates: GrepPredicates, size: int,
                         firstPerSection: bool) -> AsyncIterator[GrepHit]:
        query: dict[str, object] = {
            "filter": self._getFilters(clause),
            "should": list(predicates.getQueries(named=True).values()), "minimum_should_match": 1,
        }
        labels: dict[str, tuple[str, ...]] = predicates.getLabels()
        sort: list[dict[str, str]] = [{name: "asc"} for name in _SORT]
        request: dict[str, object] = {
            "size": size, "query": {"bool": query}, "sort": sort,
        }
        cursor: tuple[str, int, str, str, str] | None = None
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
                    grouped, total=total, indexName=self._native.indexName, scope=self._scope,
                    chunkTypes=self._chunkTypes, labels=labels,
                )
                if first is not None:
                    for hit in first:
                        yield hit
                    return
            for native in response.hits.hits:
                hit: GrepHit = GrepMatches.decode(
                    native, indexName=self._native.indexName, scope=self._scope,
                    chunkTypes=self._chunkTypes, labels=labels,
                )
                if cursor is not None and hit.order <= cursor:
                    raise LexicalIndexError("Grep source order did not advance", isRetryable=True)
                cursor = hit.order
                received += 1
                yield hit
