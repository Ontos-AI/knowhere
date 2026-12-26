"""Read published enrichment bodies in batches without sharing their section trees."""

from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass

from sqlalchemy import ColumnElement, and_, func, select, tuple_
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
_Revision = tuple[str, str, str, str]


def _getRevision(scope: DocumentPublicationScope) -> _Revision:
    return scope.user_id, scope.namespace, scope.document_id, scope.job_result_id


@dataclass(frozen=True)
class Enrichments:
    scope: DocumentPublicationScope

    def readPublished(
        self, sessions: sessionmaker[Session], *, attemptIds: frozenset[str] | None,
        excluding: frozenset[str],
    ) -> Iterator[tuple[str, CompilerInput]]:
        if attemptIds == frozenset():
            return
        publication = DocumentEnrichmentPublication
        selection: ColumnElement[bool] = and_(
            publication.document_id == self.scope.document_id, publication.job_result_id == self.scope.job_result_id,
            publication.user_id == self.scope.user_id, publication.namespace == self.scope.namespace,
        )
        yield from _Published(selection, lambda _: self.scope).read(sessions, attemptIds, excluding)

    @staticmethod
    def readSelected(
        sessions: sessionmaker[Session], attempts: Mapping[str, DocumentPublicationScope],
    ) -> Iterator[tuple[str, CompilerInput]]:
        """Read a frozen inventory, checking each attempt against its exact active revision."""
        publication = DocumentEnrichmentPublication
        identities: tuple[str, ...] = tuple(attempts)
        for offset in range(0, len(identities), _MAXIMUM_ROWS):
            window: tuple[str, ...] = identities[offset:offset + _MAXIMUM_ROWS]
            selection: ColumnElement[bool] = tuple_(
                publication.id, publication.user_id, publication.namespace,
                publication.document_id, publication.job_result_id,
            ).in_([(identity, *_getRevision(attempts[identity])) for identity in window])
            yield from _Published(selection, attempts.__getitem__).read(sessions, frozenset(window), frozenset())

    def readSections(self, db: Session, identities: set[str]) -> tuple[SectionRow, ...]:
        revision: _Revision = _getRevision(self.scope)
        return _Published.readSections(db, {revision}, identities).get(revision, ())


@dataclass(frozen=True)
class _Published:
    selection: ColumnElement[bool]
    getScope: Callable[[str], DocumentPublicationScope]

    def _eligible(self) -> ColumnElement[bool]:
        publication = DocumentEnrichmentPublication
        return and_(
            self.selection, publication.state == "published",
            select(Document.document_id).where(
                Document.document_id == publication.document_id, Document.current_job_result_id == publication.job_result_id,
                Document.user_id == publication.user_id, Document.namespace == publication.namespace,
                Document.status == "active",
            ).exists(),
        )

    @staticmethod
    def _belongsToAttempt() -> ColumnElement[bool]:
        chunk = DocumentChunk
        publication = DocumentEnrichmentPublication
        return and_(
            chunk.enrichment_attempt_id == publication.id,
            chunk.document_id == publication.document_id, chunk.job_result_id == publication.job_result_id,
            chunk.user_id == publication.user_id, chunk.namespace == publication.namespace,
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

    def read(
        self, sessions: sessionmaker[Session], attemptIds: frozenset[str] | None,
        excluding: frozenset[str],
    ) -> Iterator[tuple[str, CompilerInput]]:
        for batch in self._batches(sessions, attemptIds):
            groups: dict[_Revision, list[str]] = {}
            for identity in batch:
                groups.setdefault(_getRevision(self.getScope(identity)), []).append(identity)
            with sessions.begin() as db:
                bodies: dict[str, list[UnitRow]] = self._readChunks(db, batch, excluding)
                sections: dict[_Revision, tuple[SectionRow, ...]] = self.readSections(db, set(groups), {
                    row.section_id for body in bodies.values() for row in body if row.section_id is not None
                })
            # An incorrect section reference must fail even if another revision
            # in this batch legitimately owns the referenced section.
            for revision, identities in groups.items():
                yield from self._split(tuple(identities), bodies, sections.get(revision, ()))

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

    @staticmethod
    def readSections(
        db: Session, revisions: set[_Revision], identities: set[str],
    ) -> dict[_Revision, tuple[SectionRow, ...]]:
        if not identities:
            return {}
        section = DocumentSection
        keys = (section.user_id, section.namespace, section.document_id, section.job_result_id)
        branch = select(*keys, section.section_id, section.parent_section_id)
        tree = branch.where(
            tuple_(*keys).in_(revisions), section.section_id.in_(identities),
        ).cte(recursive=True)
        tree = tree.union(branch.join(tree, and_(
            tree.c.parent_section_id == section.section_id,
            tree.c.user_id == section.user_id, tree.c.namespace == section.namespace,
            tree.c.document_id == section.document_id, tree.c.job_result_id == section.job_result_id,
        )))
        columns = LexicalInputBudget.getNativeCompilerColumns(section.__table__, isSection=True)
        statement = select(*keys, *columns).join(tree, tree.c.section_id == section.section_id).order_by(
            section.sort_order, section.section_id,
        )
        grouped: dict[_Revision, list[SectionRow]] = {}
        for row in db.execute(statement):
            key: _Revision = (row.user_id, row.namespace, row.document_id, row.job_result_id)
            grouped.setdefault(key, []).append(SectionRow(
                section_id=row.section_id, parent_section_id=row.parent_section_id,
                section_path=row.section_path, section_title=row.section_title or "",
                section_level=row.section_level, summary=row.summary or "", sort_order=row.sort_order,
            ))
        return {key: tuple(rows) for key, rows in grouped.items()}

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
