"""SQL-only logical byte and conservative working-set bounds before hydration."""

from typing import Literal

from sqlalchemy import BigInteger, JSON, String, Table, Text, cast, func, select
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from shared.core.config import settings
from shared.services.retrieval.corpus_storage import CorpusStorage
from shared.services.retrieval.indexing_metadata import IndexingMetadata
from shared.services.retrieval.lexical.error import LexicalIndexError

_Purpose = Literal["raw", "native_compiler", "publication", "manifest", "section_ids"]
_TEXT_WORKING_MULTIPLIER: int = 4
_JSON_WORKING_MULTIPLIER: int = 64
_ROW_WORKING_BYTES: int = 4_096
_PROJECTED_SECTION_WORKING_BYTES: int = 512
_WORKING_LIMIT_MULTIPLIER: int = 4
_SECTION_PUBLICATION_FIELDS: frozenset[str] = frozenset((
    "section_id", "parent_section_id", "section_path", "section_title", "summary",
))
_CHUNK_PUBLICATION_FIELDS: frozenset[str] = frozenset(("chunk_id", "section_id", "chunk_type"))
_NATIVE_SECTION_FIELDS: tuple[str, ...] = (
    "section_id", "parent_section_id", "section_path", "section_title",
    "section_level", "summary", "sort_order",
)
_NATIVE_CHUNK_FIELDS: tuple[str, ...] = (
    "chunk_id", "section_id", "chunk_type", "content", "sort_order",
    "source_chunk_path", "file_path",
)


def _getColumns(table: Table, isSection: bool, purpose: _Purpose) -> tuple[ColumnElement[object], ...]:
    if purpose == "section_ids":
        return (table.c.section_id,)
    if purpose == "raw":
        return tuple(table.columns)
    if purpose == "native_compiler":
        return LexicalInputBudget.getNativeCompilerColumns(table, isSection=isSection)
    if isSection:
        return tuple(table.c[name] for name in _SECTION_PUBLICATION_FIELDS)
    columns = tuple(table.c[name] for name in _CHUNK_PUBLICATION_FIELDS)
    manifest = IndexingMetadata.MANIFEST.columns(table)
    if purpose == "manifest":
        return (*columns, *manifest)
    return (*columns, *manifest, *IndexingMetadata.GRAPH.columns(table))


def _measureTable(db: Session, table: Table, *, documentId: str, revisionId: str,
                  isSection: bool, purpose: _Purpose) -> tuple[int, int]:
    rawBytes: ColumnElement[int] = cast(func.coalesce(0, 0), BigInteger)
    workingBytes: ColumnElement[int] = cast(
        _PROJECTED_SECTION_WORKING_BYTES if purpose == "section_ids" else _ROW_WORKING_BYTES, BigInteger)
    for column in _getColumns(table, isSection, purpose):
        isJson: bool = isinstance(column.type, JSON)
        if not isJson and not isinstance(column.type, String):
            continue
        value: ColumnElement = column
        if isJson:
            value = cast(value, Text)
        length: ColumnElement[int] = cast(func.coalesce(func.octet_length(value), 0), BigInteger)
        rawBytes = rawBytes + length
        workingBytes = workingBytes + length * (_JSON_WORKING_MULTIPLIER if isJson else _TEXT_WORKING_MULTIPLIER)
    logical, working = db.execute(select(func.coalesce(func.sum(rawBytes), 0),
        func.coalesce(func.sum(workingBytes), 0)).where(table.c.document_id == documentId,
            table.c.job_result_id == revisionId)).one()
    return int(logical), int(working)


def _assertBudget(db: Session, *, storage: CorpusStorage, documentId: str,
                  revisionId: str, purpose: _Purpose) -> int:
    # The existing cap still bounds logical decompressed input bytes. Its 4x
    # working-set allowance covers row objects, Python strings/JSON containers
    # and the shallow metadata copy; this is an estimate, not an RSS promise.
    maximumBytes: int = settings.KNOWHERE_INDEXING_INPUT_MAXIMUM_BYTES
    workingLimit: int = maximumBytes * _WORKING_LIMIT_MULTIPLIER
    logical: int = 0
    working: int = 0
    tables: tuple[tuple[Table, bool], ...] = ((storage.DocumentSection.__table__, True),)
    if purpose != "section_ids":
        tables += ((storage.DocumentChunk.__table__, False),)
    for table, isSection in tables:
        rawBytes, workingBytes = _measureTable(db, table, documentId=documentId,
            revisionId=revisionId, isSection=isSection, purpose=purpose)
        logical += rawBytes
        working += workingBytes
        if logical > maximumBytes or working > workingLimit:
            raise LexicalIndexError(f"Indexing input hydration budget exceeded: logical_bytes={logical}, "
                f"logical_limit={maximumBytes}, estimated_working_bytes={working}, working_limit={workingLimit}", isSizeLimit=True)
    return working


class LexicalInputBudget:
    @staticmethod
    def getNativeCompilerColumns(table: Table, *, isSection: bool) -> tuple[ColumnElement[object], ...]:
        """Select the same persisted fields measured by the native input budget."""
        if isSection:
            return tuple(table.c[name] for name in _NATIVE_SECTION_FIELDS)
        columns = tuple(table.c[name] for name in _NATIVE_CHUNK_FIELDS)
        return columns + IndexingMetadata.COMPILER.columns(table)

    @staticmethod
    def assertCanReadNativeCompilerInput(db: Session, *, storage: CorpusStorage, documentId: str,
                                         revisionId: str) -> int:
        return _assertBudget(db, storage=storage, documentId=documentId,
            revisionId=revisionId, purpose="native_compiler")

    @staticmethod
    def assertCanHydrate(db: Session, *, storage: CorpusStorage, documentId: str,
                         revisionId: str, areOnlySectionIdsNeeded: bool = False) -> int:
        """Call under the existing indexing SQL deadline before selecting raw rows."""
        return _assertBudget(db, storage=storage, documentId=documentId, revisionId=revisionId,
            purpose="section_ids" if areOnlySectionIdsNeeded else "raw")

    @staticmethod
    def assertCanPublish(db: Session, *, storage: CorpusStorage, documentId: str,
                         revisionId: str, doesIncludeGraphMetadata: bool = True) -> int:
        """Bound only the fields actually read by serving manifests and graphs."""
        return _assertBudget(db, storage=storage, documentId=documentId, revisionId=revisionId,
            purpose="publication" if doesIncludeGraphMetadata else "manifest")
