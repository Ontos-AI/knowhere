"""Validate search hits and merge the ordered streams of one document range."""

from collections.abc import AsyncIterator
from dataclasses import replace
from heapq import heappop, heappush
from typing import TypeAlias

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepindex.hit import GrepHit
from shared.services.retrieval.lexical.grepindex.record import GrepRecord
from shared.services.retrieval.lexical.grepindex.response import _Hit
from shared.services.retrieval.lexical.grepindex.selection import GrepSelection
from shared.services.retrieval.lexical.grepindex.window import GrepWindow

_Order: TypeAlias = tuple[str, int, str, str]
_Entry: TypeAlias = tuple[_Order, int, GrepHit]


class _Source(BaseModel):
    model_config = ConfigDict(strict=True)
    documentId: str
    revisionId: str
    buildId: str
    binding: str
    rowId: str
    chunkId: str
    chunkType: str
    sectionId: str | None
    sortOrder: int
    textBytes: int = Field(ge=0)
    needsVerification: bool


class GrepMatches:
    @staticmethod
    def decode(native: _Hit, *, indexName: str, window: GrepWindow,
               chunkTypes: tuple[str, ...] | None, labels: dict[str, tuple[str, ...]],
               needsVerification: bool | None) -> GrepHit:
        try:
            source: _Source = _Source.model_validate(native.source)
        except ValidationError:
            raise LexicalIndexError("Malformed grep hit metadata", isRetryable=True) from None
        selection: GrepSelection | None = window.builds.get(source.binding)
        if (selection is None or source.documentId != selection.documentId
                or source.revisionId != selection.revisionId or source.buildId != selection.buildId
                or native.index != indexName
                or native.identity != GrepRecord.getIdentity(source.buildId, source.rowId)
                or (needsVerification is not None and source.needsVerification != needsVerification)
                or (selection.sectionIds is not None and source.sectionId not in selection.sectionIds)
                or (chunkTypes is not None and source.chunkType not in chunkTypes)):
            raise LexicalIndexError("Grep hit escaped the selected scope", isRetryable=True)
        matched: set[str] = set(native.matched_queries)
        if bool(matched) != bool(labels) or not matched.issubset(labels) or len(matched) != len(native.matched_queries):
            raise LexicalIndexError("Unexpected grep term labels", isRetryable=True)
        terms: tuple[str, ...] = tuple(term for key in labels if key in matched for term in labels[key])
        hit: GrepHit = GrepHit(source.documentId, source.revisionId, source.buildId, source.rowId,
                               source.chunkType, source.chunkId, source.sectionId, source.sortOrder,
                               source.textBytes, terms)
        if hit.order != tuple(native.sort):
            raise LexicalIndexError("Grep sort key does not match its source", isRetryable=True)
        return hit

    @staticmethod
    async def merge(streams: list[AsyncIterator[GrepHit]], terms: tuple[str, ...]) -> AsyncIterator[GrepHit]:
        heap: list[_Entry] = []

        async def advance(position: int) -> None:
            item: GrepHit | None = await anext(streams[position], None)
            if item is not None:
                heappush(heap, (item.order, position, item))

        for i in range(len(streams)):
            await advance(i)
        order: dict[str, int] = {term: i for i, term in enumerate(terms)}
        while heap:
            key, position, hit = heappop(heap)
            matched: set[str] = set(hit.terms)
            await advance(position)
            while heap and heap[0][0] == key:
                _, position, other = heappop(heap)
                if replace(other, terms=hit.terms) != hit:
                    raise LexicalIndexError("Conflicting grep row identities", isRetryable=True)
                matched.update(other.terms)
                await advance(position)
            yield replace(hit, terms=tuple(sorted(matched, key=order.__getitem__)))
