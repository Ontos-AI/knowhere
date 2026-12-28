"""Verify exact membership, metadata and search visibility for immutable builds."""

from collections.abc import Iterator
from dataclasses import dataclass
import json
from itertools import islice
from typing import ClassVar

from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepindex.build import GrepBuild
from shared.services.retrieval.lexical.grepindex.mapping import GrepMapping
from shared.services.retrieval.lexical.grepindex.mismatch import BuildMismatch
from shared.services.retrieval.lexical.grepindex.record import GrepRecord
from shared.services.retrieval.lexical.grepindex.response import SearchResponse, _Hit
from shared.services.retrieval.lexical.unit import LexicalUnit

_ROW_FIELDS: tuple[str, ...] = ("rowId", "chunkId", "chunkType", "sectionId", "sortOrder", "textBytes", "digest")
_PROJECTIONS: tuple[str, ...] = ("words", "characters", GrepMapping.TRIGRAM_FIELD)
_TOKEN_COUNTS: tuple[str, ...] = ("words.count", "characters.count", GrepMapping.TRIGRAM_COUNT_FIELD)


@dataclass(frozen=True)
class _Expected:
    identity: str
    source: dict[str, object]
    fields: dict[str, list[str | int]] | None = None


@dataclass(frozen=True)
class _Page:
    request: dict[str, object]
    expected: tuple[_Expected, ...]


@dataclass(frozen=True)
class BuildVerification:
    PAGE_SIZE: ClassVar[int] = 256
    indexName: str
    buildId: str
    sortField: str
    count: int
    records: Iterator[_Expected]
    pageSizes: Iterator[int]

    @classmethod
    def forGrep(cls, indexName: str, build: GrepBuild, *,
                maximumBytes: int = 4 * 1024 * 1024) -> "BuildVerification":
        sizes = cls.getPageSizes((record.projectionBytes for record in build.records), maximumBytes)
        return cls(indexName, build.buildId, "rowId", len(build.records), (
            _Expected(record.identity, build.getSource(record), build.getVerificationFields(record))
            for record in build.records
        ), sizes)

    @classmethod
    def forBm25(cls, indexName: str, buildId: str, units: tuple[LexicalUnit, ...]) -> "BuildVerification":
        # The legacy bulk writer keys its units by the same stable pair.
        return cls(indexName, buildId, "unitId", len(units), (
            _Expected(GrepRecord.getIdentity(buildId, unit.unitId), dict(unit.model_dump(), buildId=buildId))
            for unit in sorted(units, key=lambda value: value.unitId)
        ), cls.getPageSizes((0 for _ in units), 0))

    @classmethod
    def getPageSizes(cls, lengths: Iterator[int], maximumBytes: int) -> Iterator[int]:
        """Plan before loading the projections. Oversized records travel alone."""
        count = size = 0
        for length in lengths:
            if count and (count >= cls.PAGE_SIZE or size + length > maximumBytes):
                yield count
                count = size = 0
            size += length
            count += 1
        yield count

    @property
    def path(self) -> str:
        return f"/{self.indexName}/_search?allow_partial_search_results=false&ignore_unavailable=false"

    @classmethod
    def getRequest(cls, buildId: str, sortField: str, cursor: str | None) -> dict[str, object]:
        membership: dict[str, object] = {"term": {"buildId": buildId}}
        request: dict[str, object] = {
            "query": membership, "size": cls.PAGE_SIZE, "sort": [{sortField: "asc"}], "track_total_hits": True,
        }
        if sortField == "rowId":
            # A required exists clause would hide unexpected rows lacking a field.
            # Named clauses preserve exact membership, including empty token streams.
            request["query"] = {"bool": {
                "filter": membership,
                "should": [{"exists": {"field": name, "_name": name}} for name in _PROJECTIONS],
            }}
            # Read the exact inputs to both analyzers only for activation and restore.
            request["_source"] = True
            request["stored_fields"] = ["words", "characters"]
            request["docvalue_fields"] = [*_ROW_FIELDS, *_TOKEN_COUNTS]
        if cursor is not None:
            request["search_after"] = [cursor]
        return request

    @staticmethod
    def checkGrepFields(hit: _Hit) -> None:
        if sorted(hit.matched_queries) != sorted(_PROJECTIONS):
            raise BuildMismatch("Grep search fields are missing", isRetryable=True)
        if any(name in hit.source for name in _PROJECTIONS):
            raise BuildMismatch("Grep search fields were retained in the source", isRetryable=True)
        for key in _ROW_FIELDS:
            value: object = hit.source.get(key)
            if (key not in hit.source or type(value) not in (int, str, type(None))
                    or hit.fields.get(key) != (None if value is None else [value])):
                raise BuildMismatch("Grep indexed metadata differs from its source", isRetryable=True)

    def getPages(self) -> Iterator[_Page]:
        # The source is frozen and sorted. Use expected cursors so even a
        # malformed native page cannot advance past an unchecked record.
        cursor: str | None = None
        for size in self.pageSizes:
            request: dict[str, object] = self.getRequest(self.buildId, self.sortField, cursor)
            request["size"] = max(1, size)
            page: _Page = _Page(request, tuple(islice(self.records, size)))
            if len(page.expected) != size:
                raise LexicalIndexError("Invalid expected publication inventory")
            yield page
            if page.expected:
                cursor = str(page.expected[-1].source[self.sortField])

    def checkPage(self, request: _Page, body: object) -> None:
        page: SearchResponse = SearchResponse.decode(body)
        if page.hits.total.value != self.count:
            raise BuildMismatch("Published build has incorrect coverage", isRetryable=True)
        if len(page.hits.hits) != len(request.expected):
            raise LexicalIndexError("Incomplete native verification page", isRetryable=True)
        for hit, expected in zip(page.hits.hits, request.expected, strict=True):
            if (hit.index != self.indexName or hit.identity != expected.identity
                    or hit.sort != [expected.source[self.sortField]]
                    or json.dumps(hit.source, sort_keys=True) != json.dumps(expected.source, sort_keys=True)):
                raise BuildMismatch("Published record identity or content differs", isRetryable=True)
            if expected.fields is not None:
                self.checkGrepFields(hit)
                if hit.fields != expected.fields:
                    raise BuildMismatch("Grep indexed projections or token counts differ from the source", isRetryable=True)
