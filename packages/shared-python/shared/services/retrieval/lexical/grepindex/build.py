from dataclasses import dataclass, replace

from shared.services.retrieval.lexical.grepindex.mapping import GrepMapping
from shared.services.retrieval.lexical.grepindex.record import GrepRecord
from shared.services.retrieval.lexical.grepindex.selection import GrepSelection


@dataclass(frozen=True)
class GrepBuild:
    scope: str
    documentId: str
    revisionId: str
    buildId: str
    sourceHash: str
    records: tuple[GrepRecord, ...]

    def withBuildId(self, buildId: str) -> "GrepBuild":
        """Verify the same frozen projection against an existing physical build."""
        return replace(self, buildId=buildId,
                       records=tuple(replace(record, buildId=buildId) for record in self.records))

    @property
    def selection(self) -> GrepSelection:
        return GrepSelection(self.documentId, self.revisionId, self.buildId, len(self.records),
                             sourceHash=self.sourceHash)

    def getSource(self, record: GrepRecord) -> dict[str, object]:
        """Exact search-visible metadata, excluding both positional fields."""
        return {
            **GrepMapping.buildMetadata(),
            "scope": self.scope,
            "documentId": self.documentId,
            "revisionId": self.revisionId,
            "binding": self.selection.getBinding(self.scope),
            "buildId": record.buildId,
            "rowId": record.rowId,
            "chunkId": record.chunkId,
            "chunkType": record.chunkType,
            "sectionId": record.sectionId,
            "sortOrder": record.sortOrder,
            "textBytes": record.textBytes,
            "needsVerification": record.needsVerification,
            "digest": record.digest,
        }
