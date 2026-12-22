"""The published SQL candidate predicate shared by legacy and flagged rows."""

from collections.abc import Iterable

from sqlalchemy import ColumnElement, false, func, or_

from shared.services.retrieval.corpus_storage import CorpusStorage


def buildGrepPredicate(needles: Iterable[str], namespace: str) -> ColumnElement[bool]:
    # This is the exact expression of idx_document_chunks_term_trgm. Keep
    # PostgreSQL's LIKE escaping and wildcard semantics across both readers.
    chunk = CorpusStorage.resolve_namespace(namespace).DocumentChunk
    lowered = func.lower(func.coalesce(chunk.term_search_text, ""))
    return or_(false(), *(lowered.like(f"%{needle}%") for needle in needles if needle))
