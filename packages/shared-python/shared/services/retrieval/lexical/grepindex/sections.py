"""Bounded first hits for dense, single-predicate section searches."""

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepindex.filter import GrepFilter
from shared.services.retrieval.lexical.grepindex.hit import GrepHit
from shared.services.retrieval.lexical.grepindex.matches import GrepMatches
from shared.services.retrieval.lexical.grepindex.response import SearchResponse, _Hits

_MAXIMUM_SECTIONS: int = 2048


class _Key(BaseModel):
    model_config = ConfigDict(strict=True)
    documentId: str
    sectionId: str | None
    buildId: str


class _First(BaseModel):
    hits: _Hits


class _Bucket(BaseModel):
    model_config = ConfigDict(strict=True)
    key: _Key
    doc_count: int = Field(gt=0)
    first: _First


class GrepSections(BaseModel):
    buckets: list[_Bucket]
    after_key: _Key | None = None

    @staticmethod
    def getAggregation(sort: list[dict[str, str]]) -> dict[str, object]:
        return {
            "composite": {
                "size": _MAXIMUM_SECTIONS,
                "sources": [
                    {"documentId": {"terms": {"field": "documentId"}}},
                    {"sectionId": {"terms": {"field": "sectionId", "missing_bucket": True}}},
                    # The first hit of a replaced build must not hide the one that replaced it.
                    {"buildId": {"terms": {"field": "buildId"}}},
                ],
            },
            "aggs": {"first": {"top_hits": {"size": 1, "sort": sort}}},
        }

    @classmethod
    def collect(
        cls, response: SearchResponse, *, total: int, indexName: str, scope: GrepFilter | None,
        chunkTypes: tuple[str, ...] | None, labels: dict[str, tuple[str, ...]],
    ) -> list[GrepHit] | None:
        """The first hit per section and build, if one page accounts for every matching row."""
        try:
            groups: GrepSections = cls.model_validate(response.aggregations.get("sections"))
        except ValidationError:
            raise LexicalIndexError("Invalid grep section aggregation", isRetryable=True) from None
        if response.hits.total.value != total or len(groups.buckets) > _MAXIMUM_SECTIONS:
            raise LexicalIndexError("Grep section total changed", isRetryable=True)
        hits: dict[tuple[str, str | None, str], GrepHit] = {}
        covered: int = 0
        for bucket in groups.buckets:
            first: _Hits = bucket.first.hits
            if first.total.relation != "eq" or first.total.value != bucket.doc_count or len(first.hits) != 1:
                raise LexicalIndexError("Incomplete grep section hits", isRetryable=True)
            hit: GrepHit = GrepMatches.decode(
                first.hits[0], indexName=indexName, scope=scope, chunkTypes=chunkTypes, labels=labels,
            )
            key: tuple[str, str | None, str] = bucket.key.documentId, bucket.key.sectionId, bucket.key.buildId
            if key in hits or key != (hit.documentId, hit.sectionId, hit.buildId):
                raise LexicalIndexError("Invalid grep section membership", isRetryable=True)
            hits[key] = hit
            covered += bucket.doc_count
        if covered == total:
            return sorted(hits.values(), key=lambda hit: hit.order)
        if covered < total and len(hits) == _MAXIMUM_SECTIONS and groups.after_key is not None:
            # A second composite page could require unbounded reordering. Discard
            # this optimization and continue the original immutable row stream.
            return None
        raise LexicalIndexError("Incomplete grep section coverage", isRetryable=True)
