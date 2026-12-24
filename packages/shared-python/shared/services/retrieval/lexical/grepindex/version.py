"""A small immutable source projection retained across the native writes."""

from dataclasses import dataclass
from hashlib import sha256

from shared.services.retrieval.lexical.grepindex.row import GrepRow


@dataclass(frozen=True)
class GrepRowVersion:
    rowId: str
    chunkId: str
    sectionId: str | None
    sortOrder: int
    chunkType: str
    textDigest: bytes
    textBytes: int

    @classmethod
    def capture(cls, row: GrepRow) -> "GrepRowVersion":
        data: bytes = row.text.encode()
        return cls(row.rowId, row.chunkId, row.sectionId, row.sortOrder, row.chunkType,
                   sha256(data).digest(), len(data))
