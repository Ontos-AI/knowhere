"""Snapshot private revision membership and read each batch with the database case rule."""

from dataclasses import dataclass

from sqlalchemy import ColumnElement, func, literal_column, select, tuple_
from sqlalchemy.orm import Session

from shared.models.database.document import DocumentChunk
from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepindex.row import GrepRow
from shared.services.retrieval.lexical.grepindex.version import GrepRowVersion
from shared.services.retrieval.lexical.scope import LexicalScope


@dataclass(frozen=True)
class GrepSource:
    scope: LexicalScope
    documentId: str
    revisionId: str
    sourceBuildId: str
    attemptId: str | None = None

    @staticmethod
    def _conditions(sources: tuple["GrepSource", ...]) -> tuple[ColumnElement[bool], ...]:
        first: GrepSource = sources[0]
        if any(source.scope != first.scope or source.documentId != first.documentId
               or source.revisionId != first.revisionId for source in sources):
            raise LexicalIndexError("Cannot combine grep sources from different revisions")
        attempts: set[str | None] = {source.attemptId for source in sources}
        if len(attempts) != len(sources):
            raise LexicalIndexError("Repeated grep contribution")
        chunk = DocumentChunk
        included: ColumnElement[bool] = chunk.enrichment_attempt_id.in_(attempts - {None})
        if None in attempts:
            included = included | chunk.enrichment_attempt_id.is_(None)
        return (
            chunk.user_id == first.scope.ownerId, chunk.namespace == first.scope.namespace,
            chunk.document_id == first.documentId, chunk.job_result_id == first.revisionId,
            included, chunk.term_search_text.is_not(None),
        )

    @classmethod
    def capture(
        cls, db: Session, sources: tuple["GrepSource", ...], *, excluding: frozenset[str] = frozenset(),
        lock: bool = False,
    ) -> dict["GrepSource", tuple[GrepRowVersion, ...]]:
        """Freeze membership, sizes and digests without loading text under publication locks."""
        chunk = DocumentChunk
        grouped: dict[str | None, list[GrepRowVersion]] = {source.attemptId: [] for source in sources}
        digest = func.sha256(func.convert_to(chunk.term_search_text, literal_column("'UTF8'")))
        statement = select(
            chunk.enrichment_attempt_id, chunk.id, chunk.chunk_id, chunk.section_id, chunk.sort_order,
            chunk.chunk_type, digest, func.octet_length(chunk.term_search_text),
        ).where(*cls._conditions(sources)).order_by(chunk.id)
        if lock:
            statement = statement.with_for_update(read=True)
        for row in db.execute(statement):
            if row[1] not in excluding:
                grouped[row[0]].append(GrepRowVersion(row[1], row[2], row[3], row[4], row[5], bytes(row[6]), row[7]))
        return {source: tuple(grouped[source.attemptId]) for source in sources}

    @classmethod
    def readBatch(
        cls, db: Session, batch: dict[str, tuple["GrepSource", GrepRowVersion]],
    ) -> tuple[tuple["GrepSource", GrepRow], ...]:
        """Reject a concurrent resize in SQL before transferring a larger body."""
        chunk = DocumentChunk
        sources: tuple[GrepSource, ...] = tuple(dict.fromkeys(source for source, _ in batch.values()))
        sizes: list[tuple[str, int]] = [(key, version.textBytes) for key, (_, version) in batch.items()]
        rows = db.execute(select(
            chunk.enrichment_attempt_id, chunk.id, chunk.chunk_id, chunk.section_id, chunk.sort_order,
            chunk.chunk_type, chunk.term_search_text, func.lower(chunk.term_search_text),
        ).where(*cls._conditions(sources), tuple_(chunk.id, func.octet_length(chunk.term_search_text)).in_(sizes)))
        loaded: list[tuple[GrepSource, GrepRow]] = []
        for row in rows:
            source, version = batch[row[1]]
            item: GrepRow = GrepRow(*row[1:])
            if source.attemptId != row[0] or GrepRowVersion.capture(item) != version:
                raise LexicalIndexError("Grep publication source changed", isRetryable=True)
            loaded.append((source, item))
        if len(loaded) != len(batch):
            raise LexicalIndexError("Grep publication membership or size changed", isRetryable=True)
        return tuple(loaded)

    @classmethod
    def requireUnchanged(cls, db: Session, expected: dict["GrepSource", tuple[GrepRowVersion, ...]]) -> None:
        if cls.capture(db, tuple(expected), lock=True) != expected:
            raise LexicalIndexError("Grep publication source changed", isRetryable=True)
