"""Read a single contribution to a private revision, including the database case rule."""

from dataclasses import dataclass

from sqlalchemy import ColumnElement, func, literal_column, select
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

    def read(self, db: Session) -> tuple[GrepRow, ...]:
        return self.readContributions(db, (self,))[self]

    @classmethod
    def readContributions(
        cls, db: Session, sources: tuple["GrepSource", ...], *, excluding: frozenset[str] = frozenset(),
    ) -> dict["GrepSource", tuple[GrepRow, ...]]:
        """Group the baseline and all requested attempts in one statement, retaining empty contributions."""
        chunk = DocumentChunk
        grouped: dict[str | None, list[GrepRow]] = {source.attemptId: [] for source in sources}
        rows = db.execute(select(
            chunk.enrichment_attempt_id, chunk.id, chunk.chunk_id, chunk.section_id, chunk.sort_order,
            chunk.chunk_type, chunk.term_search_text, func.lower(chunk.term_search_text),
        ).where(*cls._conditions(sources)).order_by(chunk.id))
        for row in rows:
            if row[1] not in excluding:
                grouped[row[0]].append(GrepRow(*row[1:]))
        return {source: tuple(grouped[source.attemptId]) for source in sources}

    @classmethod
    def requireUnchanged(cls, db: Session, expected: dict["GrepSource", tuple[GrepRowVersion, ...]]) -> None:
        # Compare exact membership and metadata after retirement without transferring text
        # or tokenizing under the publication locks. Each source row ID is globally unique.
        chunk = DocumentChunk
        digest = func.sha256(func.convert_to(chunk.term_search_text, literal_column("'UTF8'")))
        actual = db.execute(select(
            chunk.enrichment_attempt_id, chunk.id, chunk.chunk_id, chunk.section_id, chunk.sort_order,
            chunk.chunk_type, digest,
        ).where(*cls._conditions(tuple(expected))).order_by(chunk.id).with_for_update(read=True))
        remaining: dict[str, tuple[str | None, GrepRowVersion]] = {
            version.rowId: (source.attemptId, version) for source, versions in expected.items() for version in versions
        }
        for row in actual:
            version: GrepRowVersion = GrepRowVersion(row[1], row[2], row[3], row[4], row[5], bytes(row[6]))
            if remaining.pop(row[1], None) != (row[0], version):
                raise LexicalIndexError("Grep publication source changed", isRetryable=True)
        if remaining:
            raise LexicalIndexError("Grep publication membership changed", isRetryable=True)
