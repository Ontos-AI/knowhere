from dataclasses import dataclass
from hashlib import sha256
import json

from shared.services.retrieval.lexical.grepindex.mapping import GrepMapping


@dataclass(frozen=True)
class GrepSelection:
    """The immutable identity selected in PostgreSQL before starting a read."""

    documentId: str
    revisionId: str
    buildId: str
    expectedCount: int
    sourceHash: str
    sectionIds: tuple[str, ...] | None = None

    def getBinding(self, scope: str) -> str:
        # One keyword ties the entire selection together inside large terms filters.
        fields: list[object] = [
            scope, self.documentId, self.revisionId, self.buildId,
            self.expectedCount, self.sourceHash, GrepMapping.buildMetadata(),
        ]
        return sha256(json.dumps(fields, separators=(",", ":")).encode()).hexdigest()
