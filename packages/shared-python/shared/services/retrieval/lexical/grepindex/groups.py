"""A zero result requires exact shard coverage and complete parent and child buckets."""

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepindex.response import SearchResponse
from shared.services.retrieval.lexical.grepindex.window import GrepWindow


class _Bucket(BaseModel):
    model_config = ConfigDict(strict=True)
    key: str
    doc_count: int = Field(gt=0)


class _Builds(BaseModel):
    model_config = ConfigDict(strict=True)
    doc_count_error_upper_bound: int
    sum_other_doc_count: int
    buckets: list[_Bucket]

    def getCounts(self, window: GrepWindow, total: int) -> dict[str, int]:
        counts: dict[str, int] = {bucket.key: bucket.doc_count for bucket in self.buckets}
        if (self.doc_count_error_upper_bound or self.sum_other_doc_count
                or len(counts) != len(self.buckets) or sum(counts.values()) != total
                or any(key not in window.builds or count > window.builds[key].expectedCount
                       for key, count in counts.items())):
            raise LexicalIndexError("Incomplete grep build buckets", isRetryable=True)
        return counts


class _Group(BaseModel):
    model_config = ConfigDict(strict=True)
    doc_count: int = Field(ge=0)
    builds: _Builds


class GrepGroups(BaseModel):
    model_config = ConfigDict(strict=True)
    buckets: dict[str, _Group]

    @staticmethod
    def checkCoverage(window: GrepWindow, response: SearchResponse) -> None:
        try:
            builds: _Builds = _Builds.model_validate(response.aggregations.get("builds"))
        except ValidationError:
            raise LexicalIndexError("Invalid grep coverage response", isRetryable=True) from None
        counts: dict[str, int] = builds.getCounts(window, response.hits.total.value)
        if any(counts.get(key, 0) != entry.expectedCount for key, entry in window.builds.items()):
            raise LexicalIndexError("Selected grep builds are incomplete", isRetryable=True)

    @classmethod
    def collectDocuments(cls, window: GrepWindow, response: SearchResponse,
                         labels: dict[str, tuple[str, ...]], results: dict[str, set[str]]) -> None:
        try:
            groups: GrepGroups = cls.model_validate(response.aggregations.get("mentions"))
        except ValidationError:
            raise LexicalIndexError("Invalid grep aggregation response", isRetryable=True) from None
        if groups.buckets.keys() != labels.keys():
            raise LexicalIndexError("Missing grep term buckets", isRetryable=True)
        for label, group in groups.buckets.items():
            if group.doc_count > response.hits.total.value:
                raise LexicalIndexError("Grep term count exceeds selected rows", isRetryable=True)
            counts: dict[str, int] = group.builds.getCounts(window, group.doc_count)
            documents: set[str] = {window.builds[key].documentId for key in counts}
            for term in labels[label]:
                results[term].update(documents)
