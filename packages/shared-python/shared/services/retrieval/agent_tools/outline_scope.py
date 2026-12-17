"""Partition an authorized outline request without losing its original order."""

from dataclasses import dataclass
from typing import Self

from shared.services.retrieval.agent_tools.enrichment_state import STATUS_TEXT, format_still_structuring_note
from shared.services.retrieval.agent_tools.scope import ScopeTarget


@dataclass(frozen=True)
class OutlineScope:
    targets: tuple[ScopeTarget, ...]
    ready: tuple[ScopeTarget, ...]
    pending: tuple[ScopeTarget, ...]

    @classmethod
    def partition(cls, targets: list[ScopeTarget], revisionStatus: dict[str, str]) -> Self:
        ready: list[ScopeTarget] = []
        pending: list[ScopeTarget] = []
        for target in targets:
            if revisionStatus.get(target.job_result_id) == STATUS_TEXT:
                pending.append(target)
            else:
                ready.append(target)
        return cls(tuple(targets), tuple(ready), tuple(pending))

    def formatPendingNote(self, names: dict[str, str], *, paged: bool) -> str:
        if not self.pending:
            return ""
        files: list[str] = [names.get(target.document_id) or target.document_id for target in self.pending]
        if (paged or self.ready) and sum(map(len, files)) + len(files) * 2 > 1000:
            files = [f"{len(files)} documents"]
        return format_still_structuring_note(files)
