"""Canonical predicates group equivalent inputs while preserving their original labels."""

from collections.abc import Iterator
from dataclasses import dataclass

from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepindex.compiler import GrepCompiler

# At most 32 parents with 1,024 children each, below 65,535 buckets.
_MAXIMUM_PREDICATES: int = 32
_MAXIMUM_PHRASE_BYTES: int = 256 * 1024


@dataclass(frozen=True)
class GrepPredicates:
    field: str
    phrases: dict[str, tuple[str, ...]]

    @classmethod
    def getWindows(cls, terms: tuple[str, ...], wholeWord: bool) -> Iterator["GrepPredicates"]:
        if not wholeWord and not GrepCompiler.supportsTerms(terms):
            raise LexicalIndexError("Unsupported literal in indexed grep request")
        grouped: dict[str, list[str]] = {}
        for term in dict.fromkeys(terms):
            phrase: str = GrepCompiler.encodeWords(term) if wholeWord else term.lower()
            if phrase:
                grouped.setdefault(phrase, []).append(term)
        field: str = "words" if wholeWord else "characters"
        size: int = 0
        batch: dict[str, tuple[str, ...]] = {}
        for phrase, originals in grouped.items():
            length: int = len(phrase.encode())
            if length > _MAXIMUM_PHRASE_BYTES:
                raise LexicalIndexError("Grep phrase exceeds request budget", isSizeLimit=True)
            if len(batch) == _MAXIMUM_PREDICATES or size + length > _MAXIMUM_PHRASE_BYTES:
                yield cls(field, batch)
                batch, size = {}, 0
            batch[phrase] = tuple(originals)
            size += length
        if batch:
            yield cls(field, batch)

    def getQueries(self, *, named: bool) -> dict[str, dict[str, object]]:
        queries: dict[str, dict[str, object]] = {}
        for i, phrase in enumerate(self.phrases):
            options: dict[str, object] = {"query": phrase, "slop": 0}
            if named:
                options["_name"] = str(i)
            queries[str(i)] = {"match_phrase": {self.field: options}}
        return queries

    def getLabels(self) -> dict[str, tuple[str, ...]]:
        return {str(i): terms for i, terms in enumerate(self.phrases.values())}
