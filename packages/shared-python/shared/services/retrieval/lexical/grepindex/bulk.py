"""Build bounded requests and require confirmation of every deterministic ID."""

from collections.abc import Iterator
from dataclasses import dataclass
import json
from typing import Final

from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepindex.build import GrepBuild
from shared.services.retrieval.lexical.grepindex.response import SearchResponse


# A record stores its text twice, so the longest accepted chunk exceeds one ordinary
# batch and travels alone. The bound equals the largest configurable batch.
MAXIMUM_RECORD_BYTES: Final[int] = 32 * 1024 * 1024


@dataclass(frozen=True)
class _Batch:
    textBody: str
    identities: tuple[str, ...]


@dataclass(frozen=True)
class GrepBulk:
    indexName: str
    indexUuid: str
    maximumBytes: int

    def checkIdentity(self, actual: str) -> None:
        if not self.indexUuid or actual != self.indexUuid:
            raise LexicalIndexError("Grep index identity changed", isRetryable=True)

    def createRequests(self, build: GrepBuild) -> Iterator[_Batch]:
        lines: list[str] = []
        identities: list[str] = []
        size: int = 0
        for record in build.records:
            action: str = json.dumps({"index": {"_id": record.identity}})
            source: str = json.dumps(
                dict(build.getSource(record), words=record.words, characters=record.characters),
                ensure_ascii=False, separators=(",", ":"),
            )
            line: str = f"{action}\n{source}\n"
            length: int = len(line.encode())
            if length > MAXIMUM_RECORD_BYTES:
                raise LexicalIndexError("Grep record exceeds its byte limit", isSizeLimit=True)
            if size and size + length > self.maximumBytes:
                yield _Batch("".join(lines), tuple(identities))
                lines, identities, size = [], [], 0
            lines.append(line)
            identities.append(record.identity)
            size += length
        if lines:
            yield _Batch("".join(lines), tuple(identities))

    def checkItems(self, batch: _Batch, body: object) -> None:
        items: object = body.get("items") if isinstance(body, dict) else None
        if (not isinstance(items, list) or len(items) != len(batch.identities)
                or not isinstance(body, dict) or not isinstance(body.get("errors"), bool)):
            raise LexicalIndexError("Invalid grep bulk response", isRetryable=True, hasUnknownOutcome=True)
        for operation, identity in zip(items, batch.identities, strict=True):
            item: object = operation.get("index") if isinstance(operation, dict) and set(operation) == {"index"} else None
            if (not isinstance(item, dict) or item.get("_id") != identity or item.get("_index") != self.indexName
                    or type(item.get("status")) is not int):
                raise LexicalIndexError("Unconfirmed grep bulk item", isRetryable=True, hasUnknownOutcome=True)
            status: int = item["status"]
            if status not in (200, 201) or item.get("error") is not None:
                error: object = item.get("error")
                isClosed: bool = isinstance(error, dict) and error.get("type") == "index_closed_exception"
                raise LexicalIndexError("Failed grep bulk item", isIndexClosed=isClosed,
                                        isRetryable=isClosed or LexicalIndexError.isUnavailableStatus(status))
            if item.get("result") not in ("created", "updated"):
                raise LexicalIndexError("Unexpected grep bulk outcome", isRetryable=True, hasUnknownOutcome=True)
            SearchResponse.checkShards(item)
        if body["errors"]:
            raise LexicalIndexError("Inconsistent grep bulk response", isRetryable=True, hasUnknownOutcome=True)

    @staticmethod
    def getDeleteQuery(buildId: str) -> dict[str, object]:
        return {"query": {"term": {"buildId": buildId}}}

    @classmethod
    def getRemainingQuery(cls, buildId: str) -> dict[str, object]:
        return {**cls.getDeleteQuery(buildId), "size": 0, "track_total_hits": True}

    def verifyDeletion(self, response: object, indexUuid: str) -> bool:
        self.checkIdentity(indexUuid)
        return SearchResponse.decode(response).hits.total.value == 0

    @staticmethod
    def isDeleted(body: object) -> bool:
        return (isinstance(body, dict) and body.get("timed_out") is False
                and body.get("failures") == [] and body.get("version_conflicts") == 0
                and isinstance(body.get("total"), int) and body["total"] == body.get("deleted"))
