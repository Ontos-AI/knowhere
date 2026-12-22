"""A single immutable grep record, including the transient positional fields."""

from dataclasses import dataclass, field
from hashlib import sha256
import json


@dataclass(frozen=True)
class GrepRecord:
    buildId: str
    rowId: str
    chunkId: str
    chunkType: str
    sectionId: str | None
    sortOrder: int
    textBytes: int
    needsVerification: bool
    digest: str
    words: str = field(repr=False)
    characters: str = field(repr=False)

    @property
    def identity(self) -> str:
        return self.getIdentity(self.buildId, self.rowId)

    @staticmethod
    def getIdentity(buildId: str, rowId: str) -> str:
        return sha256(json.dumps([buildId, rowId], separators=(",", ":")).encode()).hexdigest()
