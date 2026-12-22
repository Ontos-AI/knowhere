"""Compile exactly the text used by SQL grep, without changing the shared word rule."""

from collections.abc import Iterable
from hashlib import sha256
import json
import re

from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepindex.build import GrepBuild
from shared.services.retrieval.lexical.grepindex.mapping import GrepMapping
from shared.services.retrieval.lexical.grepindex.record import GrepRecord
from shared.services.retrieval.lexical.grepindex.row import GrepRow
from shared.services.retrieval.lexical.scope import LexicalScope
from shared.services.retrieval.word_tokens import word_tokens

_LITERAL: re.Pattern[str] = re.compile(
    r"[\x00-\x7f\u3400-\u4dbf\u4e00-\u9fff\u3000-\u303f\u3040-\u309f\u30a0-\u30ff\uac00-\ud7a3]*"
)


def _hashFields(fields: list[object]) -> str:
    return sha256(json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


class GrepCompiler:
    @staticmethod
    def supportsTerms(terms: tuple[str, ...]) -> bool:
        return all(term and "\\" not in term and _LITERAL.fullmatch(term) for term in terms)

    @staticmethod
    def encodeWords(text: str) -> str:
        # "!" is outside the shared word alphabet. Hashing oversized tokens
        # prevents the whitespace tokenizer from adding a position after 255.
        return " ".join(
            token if len(token) <= 240 else "!" + sha256(token.encode()).hexdigest()
            for token, _, _ in word_tokens(text)
        )

    @classmethod
    def compileBuild(cls, *, scope: LexicalScope, documentId: str, revisionId: str,
                     buildId: str, rows: Iterable[GrepRow]) -> GrepBuild:
        if scope.corpusKind != "private" or not documentId or not revisionId or not buildId:
            raise LexicalIndexError("Invalid private grep build identity")
        records: list[GrepRecord] = []
        for row in sorted(rows, key=lambda source: source.rowId):
            if not row.rowId or (records and records[-1].rowId == row.rowId):
                raise LexicalIndexError("Grep input contains an empty or repeated source row ID")
            records.append(cls._compileRecord(buildId, row))
        sourceHash: str = cls.getSourceHash(
            scope.fingerprint, documentId, revisionId, [record.digest for record in records],
        )
        return GrepBuild(scope.fingerprint, documentId, revisionId, buildId,
                         sourceHash, tuple(records))

    @staticmethod
    def getSourceHash(scopeId: str, documentId: str, revisionId: str, digests: list[str]) -> str:
        """Supply the row digests in ascending source row ID order."""
        return _hashFields([GrepMapping.buildMetadata(), scopeId, documentId, revisionId, digests])

    @classmethod
    def _compileRecord(cls, buildId: str, row: GrepRow) -> GrepRecord:
        words: str = cls.encodeWords(row.text)
        characters: str = row.text.lower()
        needsVerification: bool = (
            characters != row.databaseLower or _LITERAL.fullmatch(row.text) is None
        )
        digest: str = _hashFields([
            row.rowId, row.chunkId, row.chunkType, row.sectionId, row.sortOrder,
            row.text, words, characters, needsVerification,
        ])
        return GrepRecord(buildId, row.rowId, row.chunkId, row.chunkType, row.sectionId,
                          row.sortOrder, len(row.text.encode()), needsVerification,
                          digest, words, characters)
