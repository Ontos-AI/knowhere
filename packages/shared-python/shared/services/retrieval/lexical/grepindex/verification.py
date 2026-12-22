"""Verify exact identities and stored payloads for immutable publication candidates."""

from collections.abc import Iterator
from dataclasses import dataclass
import json
from itertools import islice

from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepindex.build import GrepBuild
from shared.services.retrieval.lexical.grepindex.mismatch import BuildMismatch
from shared.services.retrieval.lexical.grepindex.record import GrepRecord
from shared.services.retrieval.lexical.grepindex.response import SearchResponse
from shared.services.retrieval.lexical.unit import LexicalUnit

_PAGE_SIZE: int = 256


@dataclass(frozen=True)
class _Page:
    request: dict[str, object]
    expected: tuple[tuple[str, dict[str, object]], ...]


@dataclass(frozen=True)
class BuildVerification:
    indexName: str
    buildId: str
    sortField: str
    count: int
    records: Iterator[tuple[str, dict[str, object]]]

    @classmethod
    def forGrep(cls, indexName: str, build: GrepBuild) -> "BuildVerification":
        return cls(indexName, build.buildId, "rowId", len(build.records),
                   ((record.identity, build.getSource(record)) for record in build.records))

    @classmethod
    def forBm25(cls, indexName: str, buildId: str, units: tuple[LexicalUnit, ...]) -> "BuildVerification":
        # The legacy bulk writer keys its units by the same stable pair.
        return cls(indexName, buildId, "unitId", len(units), (
            (GrepRecord.getIdentity(buildId, unit.unitId), dict(unit.model_dump(), buildId=buildId))
            for unit in sorted(units, key=lambda value: value.unitId)
        ))

    @property
    def path(self) -> str:
        return f"/{self.indexName}/_search?allow_partial_search_results=false&ignore_unavailable=false"

    def getPages(self) -> Iterator[_Page]:
        # The source is frozen and sorted. Use expected cursors so even a
        # malformed native page cannot advance past an unchecked record.
        cursor: str | None = None
        for offset in range(0, max(1, self.count), _PAGE_SIZE):
            request: dict[str, object] = {
                "query": {"term": {"buildId": self.buildId}},
                "size": _PAGE_SIZE,
                "sort": [{self.sortField: "asc"}],
                "track_total_hits": True,
            }
            if cursor is not None:
                request["search_after"] = [cursor]
            page: _Page = _Page(request, tuple(islice(self.records, _PAGE_SIZE)))
            if len(page.expected) != min(_PAGE_SIZE, self.count - offset):
                raise LexicalIndexError("Invalid expected publication inventory")
            yield page
            if page.expected:
                cursor = str(page.expected[-1][1][self.sortField])

    def checkPage(self, request: _Page, body: object) -> None:
        page: SearchResponse = SearchResponse.decode(body)
        if page.hits.total.value != self.count:
            raise BuildMismatch("Published build has incorrect coverage", isRetryable=True)
        if len(page.hits.hits) != len(request.expected):
            raise LexicalIndexError("Incomplete native verification page", isRetryable=True)
        for hit, (identity, source) in zip(page.hits.hits, request.expected, strict=True):
            if (hit.index != self.indexName or hit.identity != identity
                    or hit.sort != [source[self.sortField]]
                    or json.dumps(hit.source, sort_keys=True) != json.dumps(source, sort_keys=True)):
                raise BuildMismatch("Published record identity or content differs", isRetryable=True)
