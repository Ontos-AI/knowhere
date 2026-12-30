"""Publication-time materialization of persisted map-unit lexical units."""

from __future__ import annotations

from shared.services.retrieval.corpus_storage import CorpusStorage

from hashlib import sha256
from typing import TYPE_CHECKING
from uuid import uuid4

from sqlalchemy import Table, delete, insert, select
from sqlalchemy.orm import Session

from shared.models.database.document import (
    DocumentMapUnit,
    DocumentMapUnitToken,
)
from shared.services.retrieval.lexical.compiler_input import CompilerInput
from shared.services.retrieval.map_units import MapUnitStatistics, iterate_map_units
from shared.services.retrieval.scoring.knowhere_hybrid import (
    MAP_UNIT_INDEX_FORMAT_VERSION,
)
from shared.services.retrieval.publication_models import DocumentPublicationScope
from shared.services.retrieval.publication_token_copy import (
    TokenCopyRow,
    insert_token_records_with_copy,
)
from shared.services.retrieval.publication_trace_stage import trace_publication_stage

if TYPE_CHECKING:
    from shared.services.jobs.lifecycle.publication_trace import PublicationTrace

__all__ = ["MAP_UNIT_INDEX_FORMAT_VERSION", "replace_document_map_units"]

_BULK_INSERT_BATCH_SIZE = 1_000
_TOKEN_ID_PREFIX_LENGTH = 12
_TOKEN_ID_SEQUENCE_WIDTH = 19


def replace_document_map_units(
    db: Session,
    *,
    scope: DocumentPublicationScope,
    trace: PublicationTrace | None = None,
    clear_existing: bool = True,
) -> None:
    """Build the derived index through the authoritative map-unit constructor."""
    corpusStorage: CorpusStorage = CorpusStorage.resolve_namespace(scope.namespace)
    if clear_existing:
        with trace_publication_stage(trace, "tokens_persist"):
            db.execute(
                delete(corpusStorage.DocumentMapUnitToken).where(
                    corpusStorage.DocumentMapUnitToken.map_unit_id.in_(
                        select(corpusStorage.DocumentMapUnit.id)
                        .where(corpusStorage.DocumentMapUnit.document_id == scope.document_id)
                        .where(corpusStorage.DocumentMapUnit.job_result_id == scope.job_result_id)
                    )
                )
            )
        with trace_publication_stage(trace, "map_units_persist"):
            db.execute(
                delete(corpusStorage.DocumentMapUnit)
                .where(corpusStorage.DocumentMapUnit.document_id == scope.document_id)
                .where(corpusStorage.DocumentMapUnit.job_result_id == scope.job_result_id)
            )
            db.execute(
                delete(corpusStorage.DocumentMapUnitIndex)
                .where(corpusStorage.DocumentMapUnitIndex.document_id == scope.document_id)
                .where(corpusStorage.DocumentMapUnitIndex.job_result_id == scope.job_result_id)
            )
    with trace_publication_stage(trace, "serving_index_prepare"):
        source: CompilerInput = CompilerInput.readRevision(
            db, storage=corpusStorage, documentId=scope.document_id, revisionId=scope.job_result_id
        )
    statistics = MapUnitStatistics()
    map_unit_rows: list[dict[str, object]] = []
    token_hash_cache: dict[str, str] = {}
    candidate_token_rows: list[TokenCopyRow] = []
    with trace_publication_stage(trace, "serving_index_prepare"):
        for unit in iterate_map_units(
            document_id=scope.document_id, sections=source.sections, chunks=source.chunks
        ):
            statistics.add(unit)
            map_unit_id = f"dmu_{uuid4().hex}"
            map_unit_rows.append(
                {
                    "id": map_unit_id,
                    "document_id": scope.document_id,
                    "job_result_id": scope.job_result_id,
                    "unit_id": unit.unit_id,
                    "section_id": unit.section_id,
                    "unit_kind": unit.kind,
                    "path_token_count": unit.path_token_count,
                    "content_token_count": unit.content_token_count,
                    "has_image": unit.has_image,
                    "has_table": unit.has_table,
                    "sort_order": unit.sort_order,
                }
            )
            for channel, frequencies in (
                ("path", unit.path_frequencies),
                ("content", unit.content_frequencies),
            ):
                for token, frequency in frequencies.items():
                    token_hash = token_hash_cache.get(token)
                    if token_hash is None:
                        token_hash = sha256(token.encode("utf-8")).hexdigest()
                        token_hash_cache[token] = token_hash
                    # Keep candidate rows as compact mutable records. Their
                    # IDs are assigned after locality sorting, so creating a
                    # dictionary here would only add memory and GC pressure.
                    candidate_token_rows.append(
                        [
                            "dmut_candidate",
                            map_unit_id,
                            channel,
                            token,
                            token_hash,
                            frequency,
                        ]
                    )
    if trace is not None:
        trace.record_count("map_units", statistics.unit_count)
        trace.record_count("tokens", statistics.token_count)
    with trace_publication_stage(trace, "map_units_persist"):
        _execute_bulk_insert(db, corpusStorage.DocumentMapUnit, map_unit_rows)
    with trace_publication_stage(trace, "tokens_persist"):
        _prepare_candidate_token_rows(
            candidate_token_rows,
            job_result_id=scope.job_result_id,
        )
        insert_token_records_with_copy(db, candidate_token_rows, corpus_storage=corpusStorage)
    with trace_publication_stage(trace, "statistics_prepare"):
        index = corpusStorage.DocumentMapUnitIndex(
            id=f"dmui_{uuid4().hex}",
            document_id=scope.document_id,
            job_result_id=scope.job_result_id,
            format_version=MAP_UNIT_INDEX_FORMAT_VERSION,
            unit_count=statistics.unit_count,
            token_count=statistics.token_count,
            average_idf_path=statistics.path.average_idf(statistics.unit_count),
            average_idf_content=statistics.content.average_idf(statistics.unit_count),
            path_document_count=statistics.path.document_count,
            path_total_length=statistics.path.total_length,
            content_document_count=statistics.content.document_count,
            content_total_length=statistics.content.total_length,
        )
    with trace_publication_stage(trace, "statistics_persist"):
        db.add(index)
        db.flush()


def _execute_bulk_insert(
    db: Session,
    model: type[DocumentMapUnit] | type[DocumentMapUnitToken],
    rows: list[dict[str, object]],
) -> None:
    """Insert derived index rows in bounded Core batches."""
    if not rows:
        return
    table: Table = model.__table__
    for start in range(0, len(rows), _BULK_INSERT_BATCH_SIZE):
        db.execute(insert(table), rows[start : start + _BULK_INSERT_BATCH_SIZE])


def _prepare_candidate_token_rows(
    rows: list[TokenCopyRow],
    *,
    job_result_id: str,
) -> None:
    """Order COPY rows for locality in the token lookup and primary indexes.

    Token rows used to receive unrelated random UUIDs and were emitted in
    score-unit order. That makes one COPY update several large B-tree indexes
    at random locations. The candidate path can give one publication a stable
    key range and emit rows in lookup-key order, preserving semantic state
    while reducing random index page writes.
    """
    rows.sort(
        key=lambda row: (
            str(row[2]),
            str(row[4]),
            str(row[1]),
            str(row[3]),
        )
    )
    prefix = sha256(job_result_id.encode("utf-8")).hexdigest()[
        :_TOKEN_ID_PREFIX_LENGTH
    ]
    for sequence, row in enumerate(rows):
        row[0] = f"dmut_{prefix}{sequence:0{_TOKEN_ID_SEQUENCE_WIDTH}d}"
