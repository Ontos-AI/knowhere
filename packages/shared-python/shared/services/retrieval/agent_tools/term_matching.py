"""Match many terms against chunk texts for ``corpus.grep``.

Plain data in, plain data out: no session and no ORM row, so the caller can run
every ``add`` in a worker thread. Both collectors take chunks batch by batch in
``(document, sort order)`` order and keep only what the answer needs, never a
chunk's text.

With ``whole_word`` a text is tokenized once for all terms. Its tokens are
joined into one space-padded string, and a term's tokens are a consecutive run
of the text's tokens exactly when the term's own joined string is a substring.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from itertools import islice
from typing import Any

from shared.services.retrieval.agent_tools.snippet import build_snippet
from shared.services.retrieval.word_tokens import iter_word_matches, word_tokens

# One matched chunk's address fields and its text.
ChunkText = tuple[dict[str, Any], str]


def _joined_tokens(text: str) -> str:
    """``text``'s lowercased tokens, space-joined and space-padded."""
    return f" {' '.join(match.group() for match in iter_word_matches(text)).lower()} "


class _WordTerms:
    """The whole-word terms, found by their longest token."""

    def __init__(self, terms: list[str]) -> None:
        self._joined: list[str] = []
        self._lengths: list[int] = []
        self._indexes_by_token: dict[str, list[int]] = defaultdict(list)
        for index, term in enumerate(terms):
            tokens = [token for token, _start, _end in word_tokens(term)]
            self._joined.append(f" {' '.join(tokens)} ")
            self._lengths.append(len(tokens))
            # A term without tokens matches nothing.
            if tokens:
                self._indexes_by_token[max(tokens, key=len)].append(index)

    def find(self, joined_text: str) -> list[int]:
        """Indexes of the terms that ``joined_text`` mentions."""
        return [
            index
            for token in self._indexes_by_token.keys() & set(joined_text.split())
            for index in self._indexes_by_token[token]
            if self._joined[index] in joined_text
        ]

    def locate(self, index: int, text: str, joined_text: str) -> tuple[int, int]:
        """Span in ``text`` of the first mention of a term ``find`` returned."""
        # Every token before the run contributes exactly one space.
        first = joined_text.count(" ", 0, joined_text.index(self._joined[index]))
        run = list(islice(iter_word_matches(text), first, first + self._lengths[index]))
        return run[0].start(), run[-1].end()


class DocumentMentions:
    """Per term, the documents that mention it, in document order."""

    def __init__(self, terms: list[str], *, whole_word: bool) -> None:
        self._terms = terms
        self._words = _WordTerms(terms) if whole_word else None
        self._needles = [term.lower() for term in terms]
        self._documents: list[dict[str, None]] = [{} for _ in terms]

    def add(self, chunks: list[ChunkText]) -> None:
        for hit, text in chunks:
            document_id = str(hit["document_id"])
            for index in self._find(document_id, text.lower()):
                self._documents[index][document_id] = None

    def _find(self, document_id: str, lowered: str) -> list[int]:
        if self._words is not None:
            return self._words.find(_joined_tokens(lowered))
        return [
            index
            for index, needle in enumerate(self._needles)
            if document_id not in self._documents[index] and needle in lowered
        ]

    def list_documents(self) -> list[tuple[str, list[str]]]:
        return [
            (term, list(documents))
            for term, documents in zip(self._terms, self._documents, strict=True)
        ]


@dataclass
class TermSections:
    """One term's matching sections: the first ones with a snippet, and how
    many each document has."""

    term: str
    shown: list[dict[str, Any]] = field(default_factory=list)
    count: int = 0
    count_by_document: dict[str, int] = field(default_factory=dict)
    file_name_by_document: dict[str, str] = field(default_factory=dict)


def allocateSections(
    groups: list[TermSections], limit: int,
) -> list[tuple[TermSections, list[dict[str, Any]]]]:
    """Share the same global display budget between hydration and rendering."""
    allocated: list[tuple[TermSections, list[dict[str, Any]]]] = []
    for sections in groups:
        visible: list[dict[str, Any]] = sections.shown[:limit]
        limit -= len(visible)
        allocated.append((sections, visible))
    return allocated


class SectionMentions:
    """Per term, the first mentioning chunk of each section."""

    def __init__(
        self, terms: list[str], *, whole_word: bool, context_chars: int, limit: int
    ) -> None:
        self._words = _WordTerms(terms) if whole_word else None
        self._patterns = [re.compile(re.escape(term), re.IGNORECASE) for term in terms]
        self._context_chars = context_chars
        # No term shows more rows than the call's whole limit.
        self._limit = limit
        self._sections = [TermSections(term) for term in terms]
        self._indexes: dict[str, int] = {term: i for i, term in enumerate(terms)}
        # Chunks arrive document by document, so only the current document's
        # sections can repeat.
        self._document_id: str | None = None
        self._seen: list[set[str]] = [set() for _ in terms]

    def add(self, chunks: list[ChunkText]) -> None:
        for hit, text in chunks:
            self._startDocument(str(hit["document_id"]))
            if self._words is None:
                self._add_substring_mentions(hit, text)
            else:
                self._add_word_mentions(self._words, hit, text)

    def _startDocument(self, documentId: str) -> None:
        if self._document_id != documentId:
            self._document_id = documentId
            self._seen = [set() for _ in self._sections]

    def addIndexed(self, hit: dict[str, object], terms: tuple[str, ...]) -> None:
        """Count indexed matches in source order.

        Keep only display candidates. The reader loads their text after global
        allocation, when the complete section counts are known.
        """
        self._startDocument(str(hit["document_id"]))
        path: str = str(hit["section_path"] or "")
        for term in terms:
            index: int = self._indexes[term]
            if path not in self._seen[index] and self._keep(index, hit):
                self._sections[index].shown.append(dict(hit))

    def _add_substring_mentions(self, hit: dict[str, Any], text: str) -> None:
        section_path = str(hit["section_path"] or "")
        for index, pattern in enumerate(self._patterns):
            if section_path in self._seen[index]:
                continue
            match = pattern.search(text)
            if match is not None and self._keep(index, hit):
                self._show(index, hit, text, match.span())

    def _add_word_mentions(self, words: _WordTerms, hit: dict[str, Any], text: str) -> None:
        section_path = str(hit["section_path"] or "")
        joined = _joined_tokens(text)
        for index in words.find(joined):
            if section_path not in self._seen[index] and self._keep(index, hit):
                self._show(index, hit, text, words.locate(index, text, joined))

    def _keep(self, index: int, hit: dict[str, Any]) -> bool:
        """Count the section; return whether its row may be shown."""
        sections = self._sections[index]
        document_id = str(hit["document_id"])
        self._seen[index].add(str(hit["section_path"] or ""))
        sections.count += 1
        sections.count_by_document[document_id] = sections.count_by_document.get(document_id, 0) + 1
        sections.file_name_by_document.setdefault(document_id, str(hit["source_file_name"] or ""))
        return len(sections.shown) < self._limit

    def _show(self, index: int, hit: dict[str, Any], text: str, span: tuple[int, int]) -> None:
        snippet = build_snippet(text, span, hit_context=self._context_chars)
        self._sections[index].shown.append({**hit, "snippet": snippet})

    def list_sections(self) -> list[TermSections]:
        """Terms with a match; the ones with fewer sections come first."""
        return sorted(
            (sections for sections in self._sections if sections.count),
            key=lambda sections: sections.count,
        )
