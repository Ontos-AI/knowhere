"""A local document's published state: what the cloud keeps in its database, kept in files.

The cloud publishes every stage into chunk, section and page-vector rows and
serves the document from them; its final package is built from those rows
(``load_published_package_chunks``). The local edition keeps the same records
in ``published/`` of the result folder:

- ``chunks.json``: one entry per chunk row, with the fields that loader reads
  (``chunk_id``, ``type``, ``content``, ``path``, ``metadata``, ``order``);
  ``metadata`` keeps ``scope_id`` and ``enrichment_state`` as the rows do;
- ``sections.json``: the summary of each section row, by section path;
- ``page_vectors.json``: the page vector rows, by page number;
- ``page_vectors_model.json``: the embedding model that made those vectors;
- ``document.json``: the file name, the job metadata and the document's top
  summary.

Each stage changes them with the cloud's publication rules
(``publication_content``, ``publication_scope_content``,
``page_embedding_index``).
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, cast

from shared.services.chunks.asset_descriptor import PAGE_MEDIA_KINDS, PageMedia
from shared.services.chunks.chunk_connections import merge_connections
from shared.services.jobs.page_units import TEXT_ENRICHMENT_STATE
from shared.services.retrieval.page_embedding_index import (
    extract_and_strip_page_embeddings,
    owner_chunk_by_page,
    page_assets_by_page,
)
from shared.services.retrieval.publication_content import (
    _get_chunk_metadata,
    _get_source_path,
    _resolve_section_title,
    deduplicate_chunks_by_source_path,
    replaces_section_summary,
)
from shared.services.retrieval.publication_scope_content import (
    _self_and_ancestor_paths,
    _strict_ancestor_paths,
    media_owner_ids,
    prepare_scope_chunk,
    reconnected_media_metadata,
    reuse_existing_source_paths,
    scope_asset_transfers,
    scope_sort_key,
)
from shared.services.retrieval.scoring.knowhere_provider import SectionRow, UnitRow
from shared.services.retrieval.search.lexical_text import section_parts_from_chunk_path
from shared.utils.json_utils import remove_nul_characters

from app.local_parse.result_files import (
    CHUNKS_FILE,
    DOCUMENT_FILE,
    PAGE_VECTORS_FILE,
    PAGE_VECTORS_MODEL_FILE,
    PUBLISHED_DIR,
    SECTIONS_FILE,
    PageVectorModel,
    read_json,
    read_page_vector_model,
    row_section_parts,
    write_json,
)
from app.local_parse.search_index import SEARCH_INDEX_FILE, build_search_index

Row = dict[str, Any]
PageVectors = dict[int, list[float]]


@dataclass(frozen=True)
class PublishedDocument:
    source_file_name: str
    job_metadata: dict[str, Any]
    top_summary: str
    rows: list[Row]
    # Section path -> summary; "" for a section without one.
    sections: dict[str, str]
    page_vectors: PageVectors
    page_vector_model: PageVectorModel


def load_published(folder: Path) -> PublishedDocument:
    directory = folder / PUBLISHED_DIR
    document = read_json(directory / DOCUMENT_FILE)
    return PublishedDocument(
        source_file_name=str(document["source_file_name"]),
        job_metadata=dict(document["job_metadata"]),
        top_summary=str(document["top_summary"]),
        rows=list(read_json(directory / CHUNKS_FILE)),
        sections=dict(read_json(directory / SECTIONS_FILE)),
        page_vectors={
            int(page): vector for page, vector in read_json(directory / PAGE_VECTORS_FILE).items()
        },
        page_vector_model=read_page_vector_model(directory),
    )


def save_published(folder: Path, document: PublishedDocument) -> None:
    directory = folder / PUBLISHED_DIR
    directory.mkdir(parents=True, exist_ok=True)
    write_json(
        directory / DOCUMENT_FILE,
        {
            "source_file_name": document.source_file_name,
            "job_metadata": document.job_metadata,
            "top_summary": document.top_summary,
        },
    )
    write_json(directory / CHUNKS_FILE, document.rows)
    write_json(directory / SECTIONS_FILE, document.sections)
    write_json(
        directory / PAGE_VECTORS_FILE,
        {str(page): vector for page, vector in sorted(document.page_vectors.items())},
    )
    write_json(
        directory / PAGE_VECTORS_MODEL_FILE,
        {
            "model": document.page_vector_model.model,
            "dimensions": document.page_vector_model.dimensions,
        },
    )
    sections, chunks = published_map_unit_inputs(document)
    write_json(directory / SEARCH_INDEX_FILE, build_search_index(sections=sections, chunks=chunks))


def published_map_unit_inputs(
    document: PublishedDocument,
) -> tuple[list[SectionRow], list[UnitRow]]:
    """The section and chunk rows ``iterate_map_units`` expects, with section paths as ids.

    Reconstructs section hierarchy and resolved titles from each chunk row's
    parsed path parts and ``section_title_overrides``, matching
    ``DocumentSectionPublisher._ensure_section_rows`` so titles containing
    ``" / "`` are not split and disambiguated duplicate sections keep their
    original titles.
    """
    sections_by_path: dict[str, SectionRow] = {}
    chunks: list[UnitRow] = []

    for row in document.rows:
        parts = row_section_parts(row, document.source_file_name)
        metadata = dict(row["metadata"])
        title_overrides = metadata.get("section_title_overrides")
        for depth in range(1, len(parts) + 1):
            section_path = " / ".join(parts[:depth])
            if section_path in sections_by_path:
                continue
            parent_section_id = " / ".join(parts[: depth - 1]) if depth > 1 else None
            sections_by_path[section_path] = SectionRow(
                section_id=section_path,
                parent_section_id=parent_section_id,
                section_path=section_path,
                section_title=_resolve_section_title(parts[depth - 1], title_overrides),
                section_level=depth,
                summary=document.sections.get(section_path, ""),
                sort_order=len(sections_by_path),
            )
        chunks.append(
            UnitRow(
                chunk_id=str(row["chunk_id"]),
                section_id=" / ".join(parts),
                chunk_type=str(row["type"]),
                content=str(row["content"] or ""),
                sort_order=int(row["order"]),
                source_chunk_path=str(row["path"] or ""),
                file_path=str(metadata.get("file_path") or ""),
                metadata=metadata,
            )
        )

    return list(sections_by_path.values()), chunks


def publish_revision(
    *,
    source_file_name: str,
    job_metadata: dict[str, Any],
    chunks: list[dict[str, Any]],
    section_summaries: dict[str, str],
    top_summary: str,
) -> PublishedDocument:
    """A whole revision, as the cloud publishes one: deduplicated, then ``replace_document_revision_content``."""
    rows: list[Row] = []
    incoming_vectors: PageVectors = {}
    for index, chunk in enumerate(deduplicate_chunks_by_source_path(chunks)):
        safe_chunk = cast(dict[str, Any], remove_nul_characters(chunk))
        metadata = dict(_get_chunk_metadata(safe_chunk))
        incoming_vectors.update(extract_and_strip_page_embeddings(metadata))
        rows.append(_row(safe_chunk, metadata, index))
    summaries = _safe_summaries(section_summaries)
    sections: dict[str, str] = {}
    for row in rows:
        _ensure_section(
            sections,
            preexisting=set(),
            parts=row_section_parts(row, source_file_name),
            summaries=summaries,
        )
    owners = _owner_pages(rows)
    return PublishedDocument(
        source_file_name=source_file_name,
        job_metadata=job_metadata,
        top_summary=top_summary,
        rows=rows,
        sections=sections,
        page_vectors={
            page: vector for page, vector in incoming_vectors.items() if vector and page in owners
        },
        page_vector_model=PageVectorModel.embedding(),
    )


def publish_scope(
    document: PublishedDocument,
    *,
    scope_id: str,
    chunks: list[dict[str, Any]],
    section_summaries: dict[str, str],
    replaced_text_pages: Collection[int] = (),
) -> PublishedDocument:
    """Replace one chapter or sheet group, as ``replace_document_scope_content`` does.

    A chapter also replaces the page rows of ``replaced_text_pages``, the
    pages it owns (``scope_owned_pages``). The whole-file final parse
    publishes a revision instead (``publish_revision``).
    """
    rows = document.rows
    incoming = deduplicate_chunks_by_source_path(chunks)
    page_metadatas = [row["metadata"] for row in rows if row["type"] == "page"]
    prior_assets = page_assets_by_page(page_metadatas)
    prior_media = PageMedia.from_page_metadatas(page_metadatas)

    kept = _without_scope(rows, scope_id=scope_id, replaced_text_pages=replaced_text_pages)
    incoming = _reuse_kept_paths(kept, incoming)
    sections = _retained_sections(document, kept=kept, incoming=incoming)

    summaries = _safe_summaries(section_summaries)
    preexisting = set(sections)
    incoming_vectors: PageVectors = {}
    new_rows: list[Row] = []
    for index, chunk in enumerate(incoming):
        safe_chunk, metadata, page_vectors = prepare_scope_chunk(
            chunk,
            scope_id=scope_id,
            prior_page_assets_by_page=prior_assets,
            prior_page_media=prior_media,
        )
        incoming_vectors.update(page_vectors)
        row = _row(safe_chunk, metadata, index)
        _ensure_section(
            sections,
            preexisting=preexisting,
            parts=row_section_parts(row, document.source_file_name),
            summaries=summaries,
        )
        new_rows.append(row)
    rows = _reconnect_media(_normalize_order([*kept, *new_rows]))

    # Vectors of pages without an owner row go (``_remove_orphan_page_embeddings``);
    # incoming ones are added or replace the stored ones.
    owners = _owner_pages(rows)
    return with_page_vectors(
        replace(document, rows=rows, sections=sections),
        kept={page: vector for page, vector in document.page_vectors.items() if page in owners},
        embedded={
            page: vector for page, vector in incoming_vectors.items() if vector and page in owners
        },
    )


def with_page_vectors(
    document: PublishedDocument, *, kept: PageVectors, embedded: PageVectors
) -> PublishedDocument:
    """``document`` with the stored vectors it keeps and those this run embedded.

    The vectors are recorded as this run's embedding model once no stored
    vector is kept. While one is kept the record stays, so a document that
    another model embedded is never searched as this model's.
    """
    return replace(
        document,
        page_vectors={**kept, **embedded},
        page_vector_model=document.page_vector_model if kept else PageVectorModel.embedding(),
    )


def missing_vector_pages(document: PublishedDocument) -> list[int]:
    """Owned pages without a vector, as ``load_missing_document_page_embedding_pages`` finds them."""
    return sorted(_owner_pages(document.rows) - set(document.page_vectors))


def _owner_pages(rows: list[Row]) -> set[int]:
    return set(
        owner_chunk_by_page(
            (row["chunk_id"], row["metadata"]) for row in rows if row["type"] == "page"
        )
    )


def _row(chunk: dict[str, Any], metadata: dict[str, Any], index: int) -> Row:
    return {
        "chunk_id": str(chunk["chunk_id"]),
        "type": str(chunk.get("type") or chunk.get("chunk_type") or "text"),
        "content": chunk.get("content") or chunk.get("text") or "",
        "path": _get_source_path(chunk=chunk, chunk_metadata=metadata) or "",
        "metadata": metadata,
        "order": index,
    }


def _ensure_section(
    sections: dict[str, str],
    *,
    preexisting: set[str],
    parts: list[str],
    summaries: dict[str, str],
) -> None:
    """The section rows ``DocumentSectionPublisher._ensure_section_rows`` keeps for one chunk."""
    path = " / ".join(parts)
    paths = [path] if path in sections else [" / ".join(parts[:depth]) for depth in range(1, len(parts) + 1)]
    for section_path in paths:
        summary = summaries.get(section_path)
        if section_path not in sections:
            sections[section_path] = summary or ""
        elif replaces_section_summary(
            incoming=summary,
            existing=sections[section_path],
            preexisting=section_path in preexisting,
        ):
            sections[section_path] = summary or ""


def _retained_sections(
    document: PublishedDocument, *, kept: list[Row], incoming: list[dict[str, Any]]
) -> dict[str, str]:
    """The sections ``_delete_scope_exclusive_leaf_sections`` keeps when a scope is replaced."""
    retained: set[str] = set()
    for row in kept:
        retained.update(
            _self_and_ancestor_paths(" / ".join(row_section_parts(row, document.source_file_name)))
        )
    for chunk in incoming:
        safe_chunk = cast(dict[str, Any], remove_nul_characters(chunk))
        source_path = _get_source_path(chunk=safe_chunk, chunk_metadata=_get_chunk_metadata(safe_chunk))
        retained.update(
            _strict_ancestor_paths(
                section_parts_from_chunk_path(source_path, source_file_name=document.source_file_name)
            )
        )
    return {path: summary for path, summary in document.sections.items() if path in retained}


def _without_scope(
    rows: list[Row], *, scope_id: str, replaced_text_pages: Collection[int]
) -> list[Row]:
    """The rows left when a scope's rows go, its linked images and tables moving to their peers.

    The scope's rows are those it published before and the page rows of the
    pages it replaces. A page row is its own scope, so one of a page the
    scope does not own stays even when the two scope ids are equal.
    """
    in_scope_ids = {
        row["chunk_id"]
        for row in rows
        if (
            _text_page(row) in replaced_text_pages
            if row["metadata"].get("enrichment_state") == TEXT_ENRICHMENT_STATE
            else row["metadata"].get("scope_id") == scope_id
        )
    }
    if not in_scope_ids:
        return rows
    transfers = scope_asset_transfers(
        asset_chunk_ids={
            row["chunk_id"]
            for row in rows
            if row["chunk_id"] in in_scope_ids and row["type"] in ("image", "table")
        },
        peer_metadatas=[row["metadata"] for row in rows if row["chunk_id"] not in in_scope_ids],
    )
    kept: list[Row] = []
    for row in rows:
        if row["chunk_id"] not in in_scope_ids:
            kept.append(row)
        elif row["chunk_id"] in transfers:
            kept.append({**row, "metadata": {**row["metadata"], "scope_id": transfers[row["chunk_id"]]}})
    return kept


def _text_page(row: Row) -> int | None:
    """The page of a baseline page row (``build_coarse_text_dataframe``): the one page it holds."""
    pages = row["metadata"].get("page_nums")
    return int(pages[0]) if isinstance(pages, list) and len(pages) == 1 else None


def _reuse_kept_paths(kept: list[Row], incoming: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Incoming chunks whose path a kept row has give way to it and pass it their links."""
    incoming_paths = {
        source_path
        for chunk in incoming
        if (source_path := _get_source_path(chunk=chunk, chunk_metadata=_get_chunk_metadata(chunk)))
    }
    existing = {row["path"]: row for row in kept if row["path"] and row["path"] in incoming_paths}
    if not existing:
        return incoming
    retained, edges_by_id = reuse_existing_source_paths(
        existing_chunk_id_by_path={path: row["chunk_id"] for path, row in existing.items()},
        incoming_chunks=incoming,
    )
    for row in existing.values():
        extra = edges_by_id.get(row["chunk_id"])
        if extra:
            current = row["metadata"].get("connect_to")
            row["metadata"] = {
                **row["metadata"],
                "connect_to": merge_connections(current if isinstance(current, list) else [], extra),
            }
    return retained


def _normalize_order(rows: list[Row]) -> list[Row]:
    """Rows in the cloud's order (``_normalize_revision_sort_orders``), numbered again."""
    ordered = sorted(
        enumerate(rows),
        key=lambda item: (scope_sort_key(item[1]["metadata"]), int(item[1]["order"]), item[0]),
    )
    return [{**row, "order": new_order} for new_order, (_position, row) in enumerate(ordered)]


def _reconnect_media(rows: list[Row]) -> list[Row]:
    """Video and audio rows linked back to the rows that now embed them (``_reconnect_media_chunks``)."""
    owners = media_owner_ids(
        (row["chunk_id"], row["metadata"]) for row in rows if row["type"] not in PAGE_MEDIA_KINDS
    )
    return [
        {**row, "metadata": reconnected_media_metadata(row["metadata"], owners.get(row["chunk_id"], []))}
        if row["type"] in PAGE_MEDIA_KINDS
        else row
        for row in rows
    ]


def _safe_summaries(section_summaries: dict[str, str]) -> dict[str, str]:
    return cast(dict[str, str], remove_nul_characters(section_summaries))
