from dataclasses import dataclass


@dataclass(frozen=True)
class GrepHit:
    documentId: str
    revisionId: str
    buildId: str
    rowId: str
    chunkType: str
    chunkId: str
    sectionId: str | None
    sortOrder: int
    textBytes: int
    terms: tuple[str, ...]

    @property
    def order(self) -> tuple[str, int, str, str]:
        return self.documentId, self.sortOrder, self.chunkId, self.rowId
