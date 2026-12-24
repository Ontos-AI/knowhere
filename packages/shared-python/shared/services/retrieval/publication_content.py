from __future__ import annotations

from shared.services.retrieval.corpus_storage import CorpusStorage

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, cast
from uuid import uuid4, uuid5

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from shared.models.database.document import (
    DocumentChunk,
    DocumentSection,
)
from shared.services.chunks.document_path import split_document_path
from shared.services.chunks.path_segments import join_document_path
from shared.services.chunks.time_ranges import widen_time_span
from shared.services.jobs.parse_checkpoint import check_parse_ownership
from shared.services.retrieval.lexical.compilation_checkpoint import CompilationCheckpoint
from shared.services.retrieval.map_unit_index import replace_document_map_units
from shared.services.retrieval.page_embedding_index import (
    extract_and_strip_page_embeddings,
    replace_document_page_embeddings,
)
from shared.services.retrieval.publication_models import DocumentPublicationScope
from shared.services.retrieval.publication_trace_stage import trace_publication_stage
from shared.services.retrieval.serving_manifest import persist_revision_serving_state
from shared.services.retrieval.search.lexical_text import (
    build_content_lexical_text,
    build_content_search_text,
    build_path_lexical_text,
    build_path_search_text,
    build_term_search_text,
    section_parts_from_chunk_path,
)
from shared.utils.json_utils import remove_nul_characters

if TYPE_CHECKING:
    from shared.services.jobs.lifecycle.publication_trace import PublicationTrace


def deduplicate_chunks_by_source_path(
    chunks: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Keep the first chunk for each non-null source path.

    The revision-path uniqueness constraint applies to non-null
    ``source_chunk_path`` values. Text chunks without a source path are
    intentionally retained because PostgreSQL permits multiple NULL values
    for that constraint and those chunks can carry distinct content.
    """
    seen_source_paths: set[str] = set()
    deduplicated_chunks: list[dict[str, Any]] = []

    for chunk in chunks:
        safe_chunk = cast(dict[str, Any], remove_nul_characters(chunk))
        source_path = _get_source_path(
            chunk=safe_chunk,
            chunk_metadata=_get_chunk_metadata(safe_chunk),
        )
        if source_path is not None:
            if source_path in seen_source_paths:
                continue
            seen_source_paths.add(source_path)
        deduplicated_chunks.append(chunk)

    return deduplicated_chunks


def replace_document_revision_content(
    db: Session,
    *,
    scope: DocumentPublicationScope,
    chunks: list[dict[str, Any]],
    section_summaries: dict[str, str] | None = None,
    trace: PublicationTrace | None = None,
    prepare_index: bool = True,
) -> dict[str, Any]:
    """Replace retrieval sections and chunks for one published document revision."""
    _delete_existing_revision_content(db, scope=scope, trace=trace)
    section_publisher = DocumentSectionPublisher(
        db=db,
        scope=scope,
        section_summaries=section_summaries,
        preload_existing=False,
    )
    prepared_chunks: list[
        tuple[int, dict[str, Any], dict[str, Any], str | None, DocumentSection]
    ] = []
    incoming_embeddings_by_page: dict[int, list[float]] = {}
    checkpoint = CompilationCheckpoint(deadline=None)
    with trace_publication_stage(trace, "sections_prepare"):
        for index, chunk in enumerate(chunks):
            checkpoint.check()
            check_parse_ownership()
            safe_chunk = cast(dict[str, Any], remove_nul_characters(chunk))
            chunk_metadata = dict(_get_chunk_metadata(safe_chunk))
            incoming_embeddings_by_page.update(
                extract_and_strip_page_embeddings(chunk_metadata)
            )
            source_path = _get_source_path(
                chunk=safe_chunk,
                chunk_metadata=chunk_metadata,
            )
            section = section_publisher.ensure_section(
                section_parts_from_chunk_path(
                    source_path,
                    source_file_name=scope.source_file_name,
                ),
                title_overrides=chunk_metadata.get("section_title_overrides"),
                time_ranges=chunk_metadata.get("time_ranges"),
            )
            prepared_chunks.append(
                (index, safe_chunk, chunk_metadata, source_path, section)
            )
    if trace is not None:
        trace.record_count("sections", len(section_publisher._sections_by_path))
    with trace_publication_stage(trace, "sections_persist"):
        check_parse_ownership()
        db.flush()
    chunk_rows: list[DocumentChunk] = []
    with trace_publication_stage(trace, "chunks_prepare"):
        for index, safe_chunk, chunk_metadata, source_path, section in prepared_chunks:
            checkpoint.check()
            check_parse_ownership()
            chunk_rows.append(
                _build_document_chunk(
                    chunk=safe_chunk,
                    chunk_metadata=chunk_metadata,
                    source_path=source_path,
                    section=section,
                    scope=scope,
                    fallback_sort_order=index,
                )
            )
    with trace_publication_stage(trace, "chunks_persist"):
        check_parse_ownership()
        from shared.services.retrieval.publication_chunk_copy import (
            insert_chunks_with_copy,
        )

        insert_chunks_with_copy(db, chunk_rows)
    # The revision cleanup above already removed any derived rows for this
    # immutable job result. Skip the constructor's defensive DELETE pass on
    # the hot publication path; standalone backfills retain the default.
    if prepare_index and scope.prepare_pg_tokens:
        replace_document_map_units(db, scope=scope, trace=trace, clear_existing=False)
    if prepare_index or incoming_embeddings_by_page:
        # Visual embeddings are supplied by parsing and stripped from chunk metadata.
        replace_document_page_embeddings(
            db,
            scope=scope,
            incoming_embeddings_by_page=incoming_embeddings_by_page or None,
        )
    return persist_revision_serving_state(db, scope=scope, trace=trace) if prepare_index else {}


def _resolve_section_title(label: str, overrides: object) -> str:
    """Only parser-generated labels have a separate title, keyed after slash unescaping."""
    title: object = overrides.get(label) if isinstance(overrides, dict) else None
    return title if isinstance(title, str) and title.strip() else label


def replaces_section_summary(
    *, incoming: str | None, existing: str | None, preexisting: bool
) -> bool:
    """A publication's summary is set on a section it created, or on an earlier one without a summary."""
    return bool(incoming) and (not preexisting or not existing)


class DocumentSectionPublisher:
    def __init__(
        self,
        *,
        db: Session,
        scope: DocumentPublicationScope,
        section_summaries: dict[str, str] | None = None,
        preload_existing: bool = True,
    ) -> None:
        self._db = db
        self._scope = scope
        self._section_summaries = cast(
            dict[str, str],
            remove_nul_characters(section_summaries or {}),
        )
        self._sections_by_path: dict[str, DocumentSection] = {}
        self._preexisting_paths: set[str] = set()
        self._existing_loaded = not preload_existing

    def _ensure_existing_loaded(self) -> None:
        if self._existing_loaded:
            return
        self._existing_loaded = True
        corpusStorage: CorpusStorage = CorpusStorage.resolve_namespace(
            self._scope.namespace
        )
        existing_sections = self._db.scalars(
            select(corpusStorage.DocumentSection)
            .where(
                corpusStorage.DocumentSection.document_id
                == self._scope.document_id
            )
            .where(
                corpusStorage.DocumentSection.job_result_id
                == self._scope.job_result_id
            )
            .order_by(
                corpusStorage.DocumentSection.sort_order,
                corpusStorage.DocumentSection.section_id,
            )
        ).all()
        for existing in existing_sections:
            self._sections_by_path.setdefault(existing.section_path, existing)
            self._preexisting_paths.add(existing.section_path)

    def ensure_section(
        self,
        section_parts: Sequence[str],
        *,
        title_overrides: object = None,
        time_ranges: object = None,
    ) -> DocumentSection:
        """Return the section for ``section_parts``, creating it and its ancestors.

        A media chunk's ``time_ranges`` widen the ``time_ranges`` span in
        ``section_metadata`` of its section and every ancestor.
        """
        path_parts = [part for part in section_parts if part] or ["Root"]
        section = self._ensure_section_rows(path_parts, title_overrides)
        if time_ranges is not None:
            self._widen_time_spans(path_parts, time_ranges)
        return section

    def _widen_time_spans(self, path_parts: list[str], time_ranges: object) -> None:
        for depth in range(1, len(path_parts) + 1):
            section = self._sections_by_path[" / ".join(path_parts[:depth])]
            metadata = dict(section.section_metadata or {})
            span = widen_time_span(metadata.get("time_ranges"), time_ranges)
            if span:
                metadata["time_ranges"] = span
                section.section_metadata = metadata

    def _ensure_section_rows(self, path_parts: list[str], title_overrides: object) -> DocumentSection:
        self._ensure_existing_loaded()
        corpusStorage: CorpusStorage = CorpusStorage.resolve_namespace(self._scope.namespace)
        section_path = " / ".join(path_parts)
        existing_section = self._sections_by_path.get(section_path)
        if existing_section is not None:
            summary = self._section_summaries.get(section_path)
            if replaces_section_summary(
                incoming=summary,
                existing=existing_section.summary,
                preexisting=section_path in self._preexisting_paths,
            ):
                existing_section.summary = summary
            return existing_section

        for depth in range(1, len(path_parts) + 1):
            ancestor_path = " / ".join(path_parts[:depth])
            existing_ancestor = self._sections_by_path.get(ancestor_path)
            if existing_ancestor is not None:
                summary = self._section_summaries.get(ancestor_path)
                if replaces_section_summary(
                    incoming=summary,
                    existing=existing_ancestor.summary,
                    preexisting=ancestor_path in self._preexisting_paths,
                ):
                    existing_ancestor.summary = summary
                continue

            ancestor_section = corpusStorage.DocumentSection(
                section_id=_make_row_identity("sec", self._scope, ancestor_path),
                user_id=self._scope.user_id,
                namespace=self._scope.namespace,
                document_id=self._scope.document_id,
                job_result_id=self._scope.job_result_id,
                parent_section_id=self._get_parent_section_id(path_parts, depth),
                section_path=ancestor_path,
                section_title=_resolve_section_title(path_parts[depth - 1], title_overrides),
                section_level=depth,
                section_metadata={},
                sort_order=len(self._sections_by_path),
                summary=self._section_summaries.get(ancestor_path) or None,
            )
            self._db.add(ancestor_section)
            self._sections_by_path[ancestor_path] = ancestor_section

        return self._sections_by_path[section_path]

    def _get_parent_section_id(
        self,
        path_parts: list[str],
        depth: int,
    ) -> str | None:
        if depth <= 1:
            return None
        parent_path = " / ".join(path_parts[: depth - 1])
        parent = self._sections_by_path.get(parent_path)
        return parent.section_id if parent is not None else None


def _delete_existing_revision_content(
    db: Session,
    *,
    scope: DocumentPublicationScope,
    trace: PublicationTrace | None = None,
) -> None:
    corpusStorage: CorpusStorage = CorpusStorage.resolve_namespace(scope.namespace)
    if scope.prepare_pg_tokens:
        with trace_publication_stage(trace, "statistics_persist"):
            db.execute(
                delete(corpusStorage.DocumentMapUnitIndex)
                .where(corpusStorage.DocumentMapUnitIndex.document_id == scope.document_id)
                .where(corpusStorage.DocumentMapUnitIndex.job_result_id == scope.job_result_id)
            )
        with trace_publication_stage(trace, "map_units_persist"):
            db.execute(
                delete(corpusStorage.DocumentMapUnit)
                .where(corpusStorage.DocumentMapUnit.document_id == scope.document_id)
                .where(corpusStorage.DocumentMapUnit.job_result_id == scope.job_result_id)
            )
    with trace_publication_stage(trace, "chunks_persist"):
        db.execute(
            delete(corpusStorage.DocumentChunk)
            .where(corpusStorage.DocumentChunk.document_id == scope.document_id)
            .where(corpusStorage.DocumentChunk.job_result_id == scope.job_result_id)
        )
    with trace_publication_stage(trace, "sections_persist"):
        db.execute(
            delete(corpusStorage.DocumentSection)
            .where(corpusStorage.DocumentSection.document_id == scope.document_id)
            .where(corpusStorage.DocumentSection.job_result_id == scope.job_result_id)
        )


def _make_row_identity(prefix: str, scope: DocumentPublicationScope, identity: str) -> str:
    seed = scope.row_identity_seed
    value = uuid4() if seed is None else uuid5(seed, f"{prefix}:{identity}")
    return f"{prefix}_{value.hex[:12]}"


def _build_document_chunk(
    *,
    chunk: dict[str, Any],
    chunk_metadata: dict[str, Any],
    source_path: str | None,
    section: DocumentSection,
    scope: DocumentPublicationScope,
    fallback_sort_order: int,
) -> DocumentChunk:
    corpusStorage: CorpusStorage = CorpusStorage.resolve_namespace(scope.namespace)
    section_summary = section.summary
    section_path = section.section_path
    section_title = section.section_title
    # Search the original headings while retaining the occurrence address for navigation.
    search_source_path: str | None = source_path
    overrides: object = chunk_metadata.get("section_title_overrides")
    if isinstance(overrides, dict) and overrides:
        root, labels = split_document_path(source_path, source_file_name=scope.source_file_name)
        if labels:
            titles: list[str] = [_resolve_section_title(label, overrides) for label in labels]
            section_path = " / ".join(titles)
            search_source_path = join_document_path([*root, *titles])
    path_text = f"{scope.source_file_name or ''} {section_path}".strip()
    return corpusStorage.DocumentChunk(
        id=_make_row_identity("dchk", scope, str(fallback_sort_order)),
        chunk_id=str(chunk.get("chunk_id") or _make_row_identity("chunk", scope, str(fallback_sort_order))),
        user_id=scope.user_id,
        namespace=scope.namespace,
        document_id=scope.document_id,
        job_result_id=scope.job_result_id,
        section_id=section.section_id,
        chunk_type=chunk.get("type") or chunk.get("chunk_type") or "text",
        content=chunk.get("content") or chunk.get("text"),
        content_lexical_text=build_content_lexical_text(chunk),
        path_lexical_text=build_path_lexical_text(
            search_source_path,
            source_file_name=scope.source_file_name,
        ),
        content_search_text=build_content_search_text(
            chunk,
            section_summary=section_summary,
        ),
        path_search_text=build_path_search_text(
            source_file_name=scope.source_file_name,
            section_path=section_path,
            section_title=section_title,
            section_summary=section_summary,
        ),
        term_search_text=build_term_search_text(chunk, path_text=path_text),
        source_chunk_path=source_path,
        file_path=chunk_metadata.get("file_path") or chunk.get("file_path"),
        chunk_metadata=chunk_metadata,
        sort_order=_get_sort_order(chunk, fallback_sort_order),
    )


def _get_chunk_metadata(chunk: dict[str, Any]) -> dict[str, Any]:
    metadata = chunk.get("metadata")
    return metadata if isinstance(metadata, dict) else {}


def _get_source_path(
    *,
    chunk: dict[str, Any],
    chunk_metadata: dict[str, Any],
) -> str | None:
    source_path = chunk_metadata.get("path") or chunk.get("path")
    if source_path is None:
        return None

    normalized_source_path = str(source_path)
    return normalized_source_path or None


def _get_sort_order(chunk: dict[str, Any], fallback_sort_order: int) -> int:
    try:
        return int(chunk.get("order", fallback_sort_order))
    except (TypeError, ValueError):
        return fallback_sort_order
