"""Bound the filters and group windows in document order for streaming reads."""

from collections.abc import Iterator
from dataclasses import dataclass, replace
from itertools import groupby

from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepindex.selection import GrepSelection

_MAXIMUM_BUILDS: int = 1024
_MAXIMUM_SECTIONS: int = 4096
_MAXIMUM_SCOPED_BUILDS: int = 128


@dataclass(frozen=True)
class GrepWindow:
    builds: dict[str, GrepSelection]

    @classmethod
    def select(cls, scope: str, selections: tuple[GrepSelection, ...]) -> "GrepWindow":
        builds: dict[str, GrepSelection] = {}
        identities: set[str] = set()
        for selection in sorted(selections, key=lambda entry: entry.documentId):
            if (not selection.sourceHash or not selection.buildId or not selection.revisionId
                    or not selection.documentId or selection.expectedCount < 0):
                raise LexicalIndexError("Incomplete grep publication binding", isRetryable=True)
            key: str = selection.getBinding(scope)
            if selection.buildId in identities and builds.get(key) != selection:
                raise LexicalIndexError("Conflicting grep publication bindings", isRetryable=True)
            identities.add(selection.buildId)
            builds[key] = selection
        return cls(builds)

    def getCoverageWindows(self) -> Iterator["GrepWindow"]:
        bindings: list[str] = list(self.builds)
        for offset in range(0, len(bindings), _MAXIMUM_BUILDS):
            yield GrepWindow({key: self.builds[key] for key in bindings[offset:offset + _MAXIMUM_BUILDS]})

    def getSearchWindows(self) -> Iterator[tuple["GrepWindow", ...]]:
        """Keep documents disjoint across groups. Merge streams only for split documents."""
        pending: dict[str, GrepSelection] = {}
        sectionCount: int = 0
        scopedCount: int = 0
        for _, entries in groupby(self.builds.items(), key=lambda item: item[1].documentId):
            document: dict[str, GrepSelection] = {
                key: value for key, value in entries if value.sectionIds != () and value.expectedCount
            }
            sections: int = sum(len(value.sectionIds or ()) for value in document.values())
            scoped: int = sum(value.sectionIds is not None for value in document.values())
            if (len(pending) + len(document) > _MAXIMUM_BUILDS
                    or sectionCount + sections > _MAXIMUM_SECTIONS
                    or scopedCount + scoped > _MAXIMUM_SCOPED_BUILDS):
                if pending:
                    yield (GrepWindow(pending),)
                pending, sectionCount, scopedCount = {}, 0, 0
            if (len(document) > _MAXIMUM_BUILDS or sections > _MAXIMUM_SECTIONS
                    or scoped > _MAXIMUM_SCOPED_BUILDS):
                yield tuple(GrepWindow(document)._splitDocument())
                continue
            pending.update(document)
            sectionCount += sections
            scopedCount += scoped
        if pending:
            yield (GrepWindow(pending),)

    def _splitDocument(self) -> Iterator["GrepWindow"]:
        groups: dict[tuple[str, ...] | None, dict[str, GrepSelection]] = {}
        for key, selection in self.builds.items():
            groups.setdefault(selection.sectionIds, {})[key] = selection
        for sections, entries in groups.items():
            for window in GrepWindow(entries).getCoverageWindows():
                if sections is None:
                    yield window
                    continue
                unique: tuple[str, ...] = tuple(dict.fromkeys(sections))
                for offset in range(0, len(unique), _MAXIMUM_SECTIONS):
                    subset: tuple[str, ...] = unique[offset:offset + _MAXIMUM_SECTIONS]
                    yield GrepWindow({
                        key: replace(value, sectionIds=subset)
                        for key, value in window.builds.items()
                    })

    def getFilter(self) -> dict[str, object]:
        groups: dict[tuple[str, ...] | None, list[str]] = {}
        for key, selection in self.builds.items():
            groups.setdefault(selection.sectionIds, []).append(key)
        clauses: list[dict[str, object]] = []
        for sections, bindings in groups.items():
            membership: dict[str, object] = {"terms": {"binding": bindings}}
            if sections is None:
                clauses.append(membership)
            else:
                clauses.append({"bool": {"filter": [membership, {"terms": {"sectionId": sections}}]}})
        if len(clauses) == 1:
            return clauses[0]
        return {"bool": {"should": clauses, "minimum_should_match": 1}}

    def getAggregation(self) -> dict[str, object]:
        size: int = len(self.builds)
        # OpenSearch can report a nonzero error bound when a segment fills its
        # entire terms queue. The binding filter admits at most 'size' keys.
        return {"terms": {"field": "binding", "size": size, "shard_size": size + 1}}
