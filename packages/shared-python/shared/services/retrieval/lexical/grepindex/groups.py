"""Count matching rows per physical build, for every query and with proof of completeness.

A plan performs no I/O, so the public reader and the background check share it:
search each request and pass its response to ``accept`` before taking the next.
"""

from collections.abc import Iterator
from math import ceil
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from typing_extensions import TypedDict

from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepindex.response import SearchResponse

# OpenSearch rejects a response with more than 65,535 buckets, parents included.
_MAXIMUM_BUCKETS: int = 60_000
# Most terms match few builds. A larger first guess repeats more work for dense terms.
_FIRST_BUCKETS: int = 1024


class _Bucket(TypedDict):
    key: str
    doc_count: Annotated[int, Field(gt=0)]


class _Builds(BaseModel):
    model_config = ConfigDict(strict=True)
    doc_count_error_upper_bound: int
    sum_other_doc_count: int
    buckets: list[_Bucket]


class _Group(BaseModel):
    model_config = ConfigDict(strict=True)
    doc_count: int = Field(ge=0)
    builds: _Builds


class _Mentions(BaseModel):
    model_config = ConfigDict(strict=True)
    buckets: dict[str, _Group]


class GrepGroups:
    def __init__(self, filters: list[dict[str, object]], queries: dict[str, dict[str, object]]) -> None:
        self._filters: list[dict[str, object]] = filters
        self._queries: dict[str, dict[str, object]] = queries
        self._labels: tuple[str, ...] = ()
        # Matching rows of the labels whose builds did not fit the first response.
        self._pending: dict[str, int] = {}
        self._counts: dict[str, dict[str, int]] = {label: {} for label in queries}

    def getCounts(self) -> dict[str, dict[str, int]]:
        """Matching rows per build and label. Valid once every request was accepted."""
        return self._counts

    def getRequests(self) -> Iterator[dict[str, object]]:
        labels: tuple[str, ...] = tuple(self._queries)
        yield self._createRequest(labels, size=min(_FIRST_BUCKETS, _MAXIMUM_BUCKETS // len(labels)))
        # A build matches at least one row, so the row counts now bound the buckets.
        expected: dict[str, int] = dict(self._pending)
        for batch, partitions in self._planBatches(expected):
            size: int = min(_MAXIMUM_BUCKETS, max(expected[label] for label in batch))
            for partition in range(partitions):
                yield self._createRequest(batch, size=size, partition=partition, partitions=partitions)
            if any(sum(self._counts[label].values()) != expected[label] for label in batch):
                raise LexicalIndexError("Incomplete grep build buckets", isRetryable=True)

    @staticmethod
    def _planBatches(expected: dict[str, int]) -> Iterator[tuple[tuple[str, ...], int]]:
        batch: list[str] = []
        size: int = 0
        for label, rows in expected.items():
            if rows > _MAXIMUM_BUCKETS:
                # Partitions are hashed, not equal. Leave each one half empty.
                yield (label,), ceil(2 * rows / _MAXIMUM_BUCKETS)
                continue
            if size + rows > _MAXIMUM_BUCKETS:
                yield tuple(batch), 1
                batch, size = [], 0
            batch.append(label)
            size += rows
        if batch:
            yield tuple(batch), 1

    def _createRequest(self, labels: tuple[str, ...], *, size: int,
                       partition: int = 0, partitions: int = 1) -> dict[str, object]:
        self._labels = labels
        # OpenSearch can report a nonzero error bound when a segment fills its
        # entire terms queue. One spare entry keeps an exact fit free of it.
        terms: dict[str, object] = {"field": "buildId", "size": size, "shard_size": size + 1}
        if partitions > 1:
            terms["include"] = {"partition": partition, "num_partitions": partitions}
        return {
            "query": {"bool": {"filter": self._filters}},
            "aggs": {"mentions": {
                "filters": {"filters": {label: self._queries[label] for label in labels}},
                "aggs": {"builds": {"terms": terms}},
            }},
        }

    def accept(self, response: SearchResponse) -> None:
        try:
            groups: dict[str, _Group] = _Mentions.model_validate(response.aggregations.get("mentions")).buckets
        except ValidationError:
            raise LexicalIndexError("Invalid grep aggregation response", isRetryable=True) from None
        if groups.keys() != set(self._labels):
            raise LexicalIndexError("Missing grep term buckets", isRetryable=True)
        for label, group in groups.items():
            if group.doc_count > response.hits.total.value:
                raise LexicalIndexError("Grep term count exceeds selected rows", isRetryable=True)
            isRepeated: bool = label in self._pending
            if group.builds.sum_other_doc_count:
                if isRepeated:
                    raise LexicalIndexError("Incomplete grep build buckets", isRetryable=True)
                self._pending[label] = group.doc_count
                continue
            counts: dict[str, int] = {bucket["key"]: bucket["doc_count"] for bucket in group.builds.buckets}
            if group.builds.doc_count_error_upper_bound or len(counts) != len(group.builds.buckets) or (
                not isRepeated and sum(counts.values()) != group.doc_count
            ):
                raise LexicalIndexError("Incomplete grep build buckets", isRetryable=True)
            self._counts[label].update(counts)
