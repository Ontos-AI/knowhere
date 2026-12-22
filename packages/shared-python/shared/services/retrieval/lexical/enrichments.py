"""Read published enrichment bodies in batches without sharing their section trees."""

from collections.abc import Iterator
from dataclasses import dataclass

from sqlalchemy import ColumnElement, and_, func, select
from sqlalchemy.orm import Session, sessionmaker

from shared.core.config import settings
from shared.models.database.document import Document, DocumentChunk, DocumentSection
from shared.models.database.document_enrichment_publication import DocumentEnrichmentPublication
from shared.services.retrieval.lexical.compiler_input import CompilerInput
from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.input_budget import LexicalInputBudget
from shared.services.retrieval.publication_models import DocumentPublicationScope
from shared.services.retrieval.scoring.knowhere_provider import SectionRow, UnitRow

_MAXIMUM_ROWS: int = 256


@dataclass(frozen=True)
class Enrichments:
    scope: DocumentPublicationScope

    def _eligible(self) -> ColumnElement[bool]:
        publication = DocumentEnrichmentPublication
        return and_(
            publication.document_id == self.scope.document_id, publication.job_result_id == self.scope.job_result_id,
            publication.user_id == self.scope.user_id, publication.namespace == self.scope.namespace,
            publication.state == "published",
            select(Document.document_id).where(
                Document.document_id == self.scope.document_id, Document.current_job_result_id == self.scope.job_result_id,
                Document.user_id == self.scope.user_id, Document.namespace == self.scope.namespace,
                Document.status == "active",
            ).exists(),
        )

    def _belongsToAttempt(self) -> ColumnElement[bool]:
        chunk = DocumentChunk
        return and_(
            chunk.enrichment_attempt_id == DocumentEnrichmentPublication.id,
            chunk.document_id == self.scope.document_id, chunk.job_result_id == self.scope.job_result_id,
            chunk.user_id == self.scope.user_id, chunk.namespace == self.scope.namespace,
        )

    def _batches(
        self, sessions: sessionmaker[Session], attemptIds: frozenset[str] | None,
    ) -> Iterator[tuple[str, ...]]:
        publication = DocumentEnrichmentPublication
        # Count the outer join row even for an empty attempt. Tiny chunks still
        # carry paths and metadata that a content-only byte target would miss.
        statement = select(
            publication.id, func.count(), func.sum(func.octet_length(DocumentChunk.content)),
        ).select_from(publication).outerjoin(DocumentChunk, self._belongsToAttempt()).where(self._eligible())
        if attemptIds is not None:
            statement = statement.where(publication.id.in_(attemptIds))
        with sessions.begin() as db:
            sizes: dict[str, tuple[int, int]] = {
                identity: (count, int(size or 0)) for identity, count, size in db.execute(
                    statement.group_by(publication.id).order_by(publication.id)
                )
            }
        if attemptIds is not None and sizes.keys() != attemptIds:
            raise LexicalIndexError("Requested enrichment is no longer published", isRetryable=True)
        # Keep a large contribution intact. This is a read target, never a document limit.
        limit: int = settings.KNOWHERE_OPENSEARCH_BULK_MAXIMUM_BYTES
        batch: list[str] = []
        rows: int = 0
        contentBytes: int = 0
        for identity, (count, size) in sizes.items():
            if batch and (rows + count > _MAXIMUM_ROWS or contentBytes + size > limit):
                yield tuple(batch)
                batch, rows, contentBytes = [], 0, 0
            batch.append(identity)
            rows += count
            contentBytes += size
        if batch:
            yield tuple(batch)

    def readPublished(
        self, sessions: sessionmaker[Session], *, attemptIds: frozenset[str] | None,
        excluding: frozenset[str],
    ) -> Iterator[tuple[str, CompilerInput]]:
        if attemptIds == frozenset():
            return
        for batch in self._batches(sessions, attemptIds):
            with sessions.begin() as db:
                bodies: dict[str, list[UnitRow]] = self._readChunks(db, batch, excluding)
                sections: tuple[SectionRow, ...] = self.readSections(db, {
                    row.section_id for body in bodies.values() for row in body if row.section_id is not None
                })
            # Compile outside the SQL transaction. A shared ancestor is read once,
            # but only appears in contributions with a descendant in that tree.
            yield from self._split(batch, bodies, sections)

    def _readChunks(
        self, db: Session, batch: tuple[str, ...], excluding: frozenset[str],
    ) -> dict[str, list[UnitRow]]:
        publication = DocumentEnrichmentPublication
        chunk = DocumentChunk
        included: ColumnElement[bool] = self._belongsToAttempt()
        if excluding:
            included = and_(included, chunk.id.not_in(excluding))
        columns = LexicalInputBudget.getNativeCompilerColumns(chunk.__table__, isSection=False)
        statement = select(publication.id.label("attempt"), chunk.id.label("row_id"), *columns).select_from(
            publication
        ).outerjoin(chunk, included).where(self._eligible(), publication.id.in_(batch)).order_by(
            publication.id, chunk.sort_order, chunk.chunk_id, chunk.id,
        )
        bodies: dict[str, list[UnitRow]] = {}
        for row in db.execute(statement).mappings():
            body: list[UnitRow] = bodies.setdefault(row["attempt"], [])
            if row["row_id"] is not None:
                body.append(CompilerInput.decodeChunk(row))
        if tuple(bodies) != batch:
            raise LexicalIndexError("Published enrichment changed during preparation", isRetryable=True)
        return bodies

    def readSections(self, db: Session, identities: set[str]) -> tuple[SectionRow, ...]:
        if not identities:
            return ()
        section = DocumentSection
        belongs: ColumnElement[bool] = and_(
            section.document_id == self.scope.document_id, section.job_result_id == self.scope.job_result_id,
            section.user_id == self.scope.user_id, section.namespace == self.scope.namespace,
        )
        tree = select(section.section_id, section.parent_section_id).where(
            belongs, section.section_id.in_(identities),
        ).cte(recursive=True)
        tree = tree.union(select(section.section_id, section.parent_section_id)
                          .join(tree, tree.c.parent_section_id == section.section_id).where(belongs))
        return CompilerInput.readSections(db, section.__table__, section.section_id.in_(select(tree.c.section_id)))

    @staticmethod
    def _split(
        batch: tuple[str, ...], bodies: dict[str, list[UnitRow]], sections: tuple[SectionRow, ...],
    ) -> Iterator[tuple[str, CompilerInput]]:
        positions: dict[str, int] = {row.section_id: i for i, row in enumerate(sections)}
        for identity in batch:
            selected: set[int] = set()
            chunks: tuple[UnitRow, ...] = tuple(bodies.pop(identity))
            for chunk in chunks:
                current: str | None = chunk.section_id
                while current is not None:
                    position: int | None = positions.get(current)
                    if position is None:
                        raise LexicalIndexError("Enrichment section is missing from its revision", isRetryable=True)
                    if position in selected:
                        break
                    selected.add(position)
                    current = sections[position].parent_section_id
            yield identity, CompilerInput(tuple(sections[i] for i in sorted(selected)), chunks)
