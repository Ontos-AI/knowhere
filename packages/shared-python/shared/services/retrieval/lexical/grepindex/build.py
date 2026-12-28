from dataclasses import dataclass, replace
from hashlib import sha256
import json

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
            **self._getRowSource(record),
        }

    @staticmethod
    def _getRowSource(record: GrepRecord) -> dict[str, str | int | None]:
        return {
            "rowId": record.rowId,
            "chunkId": record.chunkId,
            "chunkType": record.chunkType,
            "sectionId": record.sectionId,
            "sortOrder": record.sortOrder,
            "textBytes": record.textBytes,
            "digest": record.digest,
        }

    @classmethod
    def getVerificationFields(cls, record: GrepRecord) -> dict[str, list[str | int]]:
        """Expected doc values and stored positional inputs. OpenSearch omits nulls and returns arrays."""
        fields: dict[str, list[str | int]] = {
            key: [value] for key, value in cls._getRowSource(record).items() if value is not None
        }
        fields["words"] = [record.words]
        fields["characters"] = [record.characters]
        fields["words.count"] = [record.wordCount]
        fields["characters.count"] = [record.characterCount]
        fields[GrepMapping.TRIGRAM_COUNT_FIELD] = [max(0, record.characterCount - GrepMapping.TRIGRAM_SIZE + 1)]
        return fields

    @classmethod
    def getVerificationDigest(cls, record: GrepRecord) -> str:
        return cls.hashIndexedFields(cls.getVerificationFields(record))

    @staticmethod
    def hashIndexedFields(fields: dict[str, list[str | int]]) -> str:
        """The frozen hash binds the actual projections, lengths and filters to the row digest."""
        return sha256(json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
