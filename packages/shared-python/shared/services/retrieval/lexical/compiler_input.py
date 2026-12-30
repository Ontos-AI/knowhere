"""Read only the persisted fields consumed by the lexical compiler."""

from dataclasses import dataclass

from sqlalchemy import Table, select
from sqlalchemy.engine import RowMapping
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from shared.services.retrieval.corpus_storage import CorpusStorage
from shared.services.retrieval.indexing_metadata import IndexingMetadata
from shared.services.retrieval.lexical.input_budget import LexicalInputBudget
from shared.services.retrieval.scoring.knowhere_provider import SectionRow, UnitRow


@dataclass(frozen=True)
class CompilerInput:
    sections: tuple[SectionRow, ...]
    chunks: tuple[UnitRow, ...]

    @classmethod
    def readRevision(cls, db: Session, *, storage: CorpusStorage, documentId: str,
                     revisionId: str) -> "CompilerInput":
        LexicalInputBudget.assertCanReadNativeCompilerInput(
            db, storage=storage, documentId=documentId, revisionId=revisionId
        )
        section: Table = storage.DocumentSection.__table__
        chunk: Table = storage.DocumentChunk.__table__
        return cls(
            sections=cls.readSections(db, section, section.c.document_id == documentId,
                                      section.c.job_result_id == revisionId),
            chunks=cls.readChunks(db, chunk, chunk.c.document_id == documentId,
                                  chunk.c.job_result_id == revisionId),
        )

    @staticmethod
    def readSections(db: Session, table: Table, *conditions: ColumnElement[bool]) -> tuple[SectionRow, ...]:
        rows = db.execute(
            select(*LexicalInputBudget.getNativeCompilerColumns(table, isSection=True))
            .where(*conditions).order_by(table.c.sort_order, table.c.section_id)
        )
        return tuple(
            SectionRow(section_id=row.section_id, parent_section_id=row.parent_section_id,
                       section_path=row.section_path, section_title=row.section_title or "",
                       section_level=row.section_level, summary=row.summary or "", sort_order=row.sort_order)
            for row in rows
        )

    @staticmethod
    def readChunks(db: Session, table: Table, *conditions: ColumnElement[bool]) -> tuple[UnitRow, ...]:
        rows = db.execute(
            select(*LexicalInputBudget.getNativeCompilerColumns(table, isSection=False))
            .where(*conditions).order_by(table.c.sort_order, table.c.chunk_id, table.c.id)
        )
        return tuple(CompilerInput.decodeChunk(row) for row in rows.mappings())

    @staticmethod
    def decodeChunk(row: RowMapping) -> UnitRow:
        return UnitRow(chunk_id=row["chunk_id"], section_id=row["section_id"], chunk_type=row["chunk_type"],
                       content=row["content"] or "", sort_order=row["sort_order"],
                       source_chunk_path=row["source_chunk_path"] or "", file_path=row["file_path"] or "",
                       metadata=IndexingMetadata.COMPILER.read(row))
