"""Limit a grep search to the documents and sections its caller named."""

from collections.abc import Iterator
from dataclasses import dataclass

MAXIMUM_FILTER_VALUES: int = 4096


@dataclass(frozen=True)
class GrepFilter:
    documentIds: frozenset[str]
    sectionIds: frozenset[str] = frozenset()

    def allows(self, documentId: str, sectionId: str | None) -> bool:
        return documentId in self.documentIds or sectionId in self.sectionIds

    def getClauses(self) -> Iterator[dict[str, object]]:
        """Split a long scope across searches. No clause means that nothing is in scope."""
        values: list[tuple[str, str]] = [
            *(("documentId", identity) for identity in sorted(self.documentIds)),
            *(("sectionId", identity) for identity in sorted(self.sectionIds)),
        ]
        for offset in range(0, len(values), MAXIMUM_FILTER_VALUES):
            groups: dict[str, list[str]] = {}
            for field, value in values[offset:offset + MAXIMUM_FILTER_VALUES]:
                groups.setdefault(field, []).append(value)
            clauses: list[dict[str, object]] = [{"terms": {field: members}} for field, members in groups.items()]
            yield clauses[0] if len(clauses) == 1 else {"bool": {"should": clauses, "minimum_should_match": 1}}
