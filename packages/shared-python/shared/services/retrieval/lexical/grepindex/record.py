"""A single immutable grep record, including the transient positional fields."""

from dataclasses import dataclass, field, replace
from hashlib import sha256
import json
from tempfile import SpooledTemporaryFile

from shared.services.retrieval.lexical.error import LexicalIndexError


@dataclass(frozen=True)
class _StoredText:
    stream: SpooledTemporaryFile[bytes]
    offset: int
    length: int
    digest: bytes

    @classmethod
    def append(cls, stream: SpooledTemporaryFile[bytes], text: str) -> "_StoredText":
        data: bytes = text.encode()
        offset: int = stream.tell()
        if stream.write(data) != len(data):
            raise LexicalIndexError("Incomplete grep staging write", isRetryable=True)
        return cls(stream, offset, len(data), sha256(data).digest())

    def read(self) -> str:
        self.stream.seek(self.offset)
        data: bytes = self.stream.read(self.length)
        if len(data) != self.length or sha256(data).digest() != self.digest:
            raise LexicalIndexError("Grep staging data changed", isRetryable=True)
        return data.decode()


@dataclass(frozen=True)
class GrepRecord:
    buildId: str
    rowId: str
    chunkId: str
    chunkType: str
    sectionId: str | None
    sortOrder: int
    textBytes: int
    wordCount: int
    characterCount: int
    digest: str
    _words: str | _StoredText = field(repr=False)
    _characters: str | _StoredText = field(repr=False)

    def stage(self, stream: SpooledTemporaryFile[bytes]) -> "GrepRecord":
        return replace(self, _words=_StoredText.append(stream, self.words),
                       _characters=_StoredText.append(stream, self.characters))

    @property
    def projectionBytes(self) -> int:
        """Size staged fields without reading their contents into memory."""
        return sum(part.length if isinstance(part, _StoredText) else len(part.encode())
                   for part in (self._words, self._characters))

    @property
    def words(self) -> str:
        return self._words if isinstance(self._words, str) else self._words.read()

    @property
    def characters(self) -> str:
        return self._characters if isinstance(self._characters, str) else self._characters.read()

    @property
    def identity(self) -> str:
        return self.getIdentity(self.buildId, self.rowId)

    @staticmethod
    def getIdentity(buildId: str, rowId: str) -> str:
        return sha256(json.dumps([buildId, rowId], separators=(",", ":")).encode()).hexdigest()
