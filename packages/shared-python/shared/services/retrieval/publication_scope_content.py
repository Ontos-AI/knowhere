"""Scope-granular retrieval content replacement for Phase B page-memory enrichment."""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from uuid import uuid4
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import and_, delete, event, not_, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from shared.models.database.document import (
    SHEET_GROUP_SCOPE_PREFIX,
    DocumentChunk,
    DocumentSection,
)
from shared.services.chunks.asset_descriptor import (
    EXTRACTED_ASSET_KEY,
    PAGE_MEDIA_ASSETS_KEY,
    PAGE_MEDIA_KINDS,
    PageMedia,
)
from shared.services.chunks.chunk_connections import (
    RELATION_EMBEDDED_BY,
    RELATION_EMBEDS,
    merge_connections,
)
from shared.services.chunks.dataframe_chunk_converter import parse_connect_to
from shared.services.jobs.lifecycle.directory_titles import is_directory_title
from shared.services.jobs.page_units import is_text_page_row, text_page_rows_of, unit_text_pages
from shared.services.retrieval.cache_service import (
    bump_retrieval_namespace_cache_version_sync,
)
from shared.services.retrieval.corpus_storage import CorpusStorage
from shared.services.retrieval.hydration.row_utils import iter_connected_target_ids
from shared.services.retrieval.map_unit_index import replace_document_map_units
from shared.services.retrieval.namespace_map_snapshot import (
    patch_namespace_map_snapshot,
)
from shared.services.retrieval.page_embedding_index import (
    extract_and_strip_page_embeddings,
    inherit_missing_page_assets,
    inherit_missing_page_media,
    load_revision_page_metadatas,
    page_assets_by_page,
    replace_document_page_embeddings,
    upsert_document_page_embeddings,
)
from shared.services.retrieval.publication_chunk_copy import insert_chunks_with_copy
from shared.services.retrieval.publication_content import (
    DocumentSectionPublisher,
    _build_document_chunk,
    _get_chunk_metadata,
    _get_source_path,
    _resolve_section_title,
    deduplicate_chunks_by_source_path,
)
from shared.services.retrieval.publication_models import DocumentPublicationScope
from shared.services.retrieval.publication_trace_stage import trace_publication_stage
from shared.services.retrieval.search.lexical_text import (
    section_parts_from_chunk_path,
)
from shared.services.retrieval.serving_generation import (
    advance_namespace_generation,
    lock_namespace_generation,
)
from shared.services.retrieval.serving_manifest import persist_revision_serving_state
from shared.utils.json_utils import remove_nul_characters

if TYPE_CHECKING:
    from shared.services.jobs.lifecycle.publication_trace import PublicationTrace

_SCOPE_ID_RE = re.compile(r"^p([1-9]\d*)-([1-9]\d*)$")
_SHEET_GROUP_SCOPE_ID_RE = re.compile(
    rf"^{re.escape(SHEET_GROUP_SCOPE_PREFIX)}([1-9]\d*)$"
)
_REFINED_ENRICHMENT_STATE = "refined"


def append_document_scope_content(
    db: Session,
    *,
    scope: DocumentPublicationScope,
    scope_id: str,
    attempt_id: str,
    chunks: list[dict[str, Any]],
    section_summaries: dict[str, str] | None,
) -> None:
    """Append an attempt's body without editing any earlier representation."""
    prepared: list[tuple[str, dict[str, Any], dict[str, Any], str | None, list[str]]] = []
    identities: dict[str, str] = {}
    paths: dict[str, list[str]] = {}
    titles: dict[str, str] = {}
    for chunk in deduplicate_chunks_by_source_path(chunks):
        safe_chunk = cast(dict[str, Any], remove_nul_characters(chunk))
        metadata = dict(_get_chunk_metadata(safe_chunk))
        metadata["scope_id"] = scope_id
        if (safe_chunk.get("type") or safe_chunk.get("chunk_type")) == "page":
            metadata["enrichment_state"] = _REFINED_ENRICHMENT_STATE
        extract_and_strip_page_embeddings(metadata)
        source_path = _get_source_path(chunk=safe_chunk, chunk_metadata=metadata)
        parts = section_parts_from_chunk_path(source_path, source_file_name=scope.source_file_name) or ["Root"]
        identity = f"dchk_{uuid4().hex[:30]}"
        original_id = str(safe_chunk.get("chunk_id") or "")
        if original_id:
            identities.setdefault(original_id, identity)
        prepared.append((identity, safe_chunk, metadata, source_path, parts))
        for depth, label in enumerate(parts, start=1):
            path: str = " / ".join(parts[:depth])
            paths[path] = parts[:depth]
            titles[path] = _resolve_section_title(label, metadata.get("section_title_overrides"))
    if not prepared:
        return

    sections: dict[str, DocumentSection] = {}
    ordered_paths = sorted(paths, key=lambda path: (len(paths[path]), path))
    # Read only this attempt's paths. Insert missing paths by depth so concurrent
    # writers reuse shared ancestors and preserve existing section metadata.
    for depth in sorted({len(parts) for parts in paths.values()}):
        group = [path for path in ordered_paths if len(paths[path]) == depth]
        statement = select(DocumentSection).where(
            DocumentSection.document_id == scope.document_id,
            DocumentSection.job_result_id == scope.job_result_id,
            DocumentSection.section_path.in_(group),
        )
        sections.update((section.section_path, section) for section in db.scalars(statement))
        missing = [path for path in group if path not in sections]
        if missing:
            db.execute(insert(DocumentSection).values([
                {
                    "section_id": f"sec_{uuid4().hex[:12]}",
                    "user_id": scope.user_id,
                    "namespace": scope.namespace,
                    "document_id": scope.document_id,
                    "job_result_id": scope.job_result_id,
                    "parent_section_id": sections[" / ".join(paths[path][:-1])].section_id if depth > 1 else None,
                    "section_path": path,
                    "section_title": titles[path],
                    "section_level": depth,
                    "sort_order": order,
                    "summary": None,
                    "section_metadata": {},
                }
                for order, path in enumerate(missing)
            ]).on_conflict_do_nothing(index_elements=[
                DocumentSection.document_id, DocumentSection.job_result_id, DocumentSection.section_path,
            ]))
            sections.update((section.section_path, section) for section in db.scalars(statement))

    page_metadata: list[object] = []
    if any((chunk.get("type") or chunk.get("chunk_type")) == "page" for _, chunk, _, _, _ in prepared):
        # Pages inherit images and media markers from the rows published now,
        # which this attempt's completion may delete.
        page_metadata = load_revision_page_metadatas(db, scope=scope)
    retained_assets = page_assets_by_page(page_metadata)
    retained_media = PageMedia.from_page_metadatas(page_metadata)

    for order, (identity, chunk, metadata, source_path, parts) in enumerate(prepared):
        if (chunk.get("type") or chunk.get("chunk_type")) == "page":
            inherit_missing_page_assets(metadata, retained_assets)
            inherit_missing_page_media(chunk, metadata, retained_media)
        path = " / ".join(parts)
        if not metadata.get("summary") and (summary := (section_summaries or {}).get(path)):
            metadata["summary"] = summary
        connections = parse_connect_to(metadata.get("connect_to"))
        if connections:
            for connection in connections:
                if isinstance(connection, dict):
                    target = str(connection.get("target") or "")
                    if target in identities:
                        connection["target"] = identities[target]
            metadata["connect_to"] = connections
        descriptor = metadata.get(EXTRACTED_ASSET_KEY)
        if isinstance(descriptor, dict) and descriptor.get("asset_id") == chunk.get("chunk_id"):
            descriptor["asset_id"] = identity
        page_media = metadata.get(PAGE_MEDIA_ASSETS_KEY)
        if isinstance(page_media, list):
            for asset in page_media:
                if isinstance(asset, dict):
                    asset_id = str(asset.get("asset_id") or "")
                    if remapped_id := identities.get(asset_id):
                        asset["asset_id"] = remapped_id
                        if isinstance(content := chunk.get("content"), str):
                            chunk["content"] = content.replace(f"asset:{asset_id}", f"asset:{remapped_id}")
        row = _build_document_chunk(
            chunk=chunk, chunk_metadata=metadata, source_path=source_path,
            section=sections[path], scope=scope, fallback_sort_order=order,
        )
        row.id = identity
        row.chunk_id = identity
        row.enrichment_attempt_id = attempt_id
        db.add(row)
    db.flush()


def replace_document_scope_content(
    db: Session,
    *,
    scope: DocumentPublicationScope,
    scope_id: str,
    chunks: list[dict[str, Any]],
    section_summaries: dict[str, str] | None = None,
    trace: PublicationTrace | None = None,
) -> dict[str, Any]:
    """Replace one scope's sections/chunks, rebuild map units, and bump cache version."""
    corpusStorage: CorpusStorage = CorpusStorage.resolve_namespace(scope.namespace)
    with trace_publication_stage(trace, "chunks_prepare"):
        deduped_chunks = deduplicate_chunks_by_source_path(chunks)
        prior_page_metadatas = load_revision_page_metadatas(db, scope=scope)
        prior_page_assets_by_page = page_assets_by_page(prior_page_metadatas)
        prior_page_media = PageMedia.from_page_metadatas(prior_page_metadatas)

    with trace_publication_stage(trace, "chunks_persist"):
        if scope_id == "*":
            # Video/audio chunks come only from the first build, so a whole-
            # document republish keeps them unless it carries its own copy.
            incoming_chunk_ids = sorted(
                {str(chunk.get("chunk_id") or "") for chunk in deduped_chunks} - {""}
            )
            db.execute(
                delete(corpusStorage.DocumentChunk)
                .where(corpusStorage.DocumentChunk.document_id == scope.document_id)
                .where(corpusStorage.DocumentChunk.job_result_id == scope.job_result_id)
                .where(
                    or_(
                        corpusStorage.DocumentChunk.chunk_type.not_in(
                            sorted(PAGE_MEDIA_KINDS)
                        ),
                        corpusStorage.DocumentChunk.chunk_id.in_(incoming_chunk_ids),
                    )
                )
            )
        else:
            _delete_or_transfer_scope_chunks(
                db,
                corpus_storage=corpusStorage,
                scope=scope,
                scope_id=scope_id,
            )
        deduped_chunks = _reuse_existing_revision_source_paths(
            db,
            corpus_storage=corpusStorage,
            scope=scope,
            incoming_chunks=deduped_chunks,
        )

    with trace_publication_stage(trace, "sections_persist"):
        _delete_scope_exclusive_leaf_sections(
            db,
            scope=scope,
            incoming_chunks=deduped_chunks,
        )

    section_publisher = DocumentSectionPublisher(
        db=db,
        scope=scope,
        section_summaries=section_summaries,
        preload_existing=True,
    )
    prepared_chunks: list[
        tuple[int, dict[str, Any], dict[str, Any], str | None, DocumentSection]
    ] = []
    incoming_embeddings_by_page: dict[int, list[float]] = {}
    with trace_publication_stage(trace, "sections_prepare"):
        for index, chunk in enumerate(deduped_chunks):
            safe_chunk, chunk_metadata, page_embeddings = prepare_scope_chunk(
                chunk,
                scope_id=scope_id,
                prior_page_assets_by_page=prior_page_assets_by_page,
                prior_page_media=prior_page_media,
            )
            incoming_embeddings_by_page.update(page_embeddings)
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
    with trace_publication_stage(trace, "sections_persist"):
        db.flush()

    chunk_rows: list[DocumentChunk] = []
    with trace_publication_stage(trace, "chunks_prepare"):
        for index, safe_chunk, chunk_metadata, source_path, section in prepared_chunks:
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
        if chunk_rows:
            insert_chunks_with_copy(db, chunk_rows)
        _normalize_revision_sort_orders(db, scope=scope)
        _reconnect_media_chunks(db, corpus_storage=corpusStorage, scope=scope)

    if scope.prepare_pg_tokens:
        replace_document_map_units(
            db,
            scope=scope,
            trace=trace,
            clear_existing=True,
        )
    if incoming_embeddings_by_page:
        upsert_document_page_embeddings(
            db, scope=scope, incoming_embeddings_by_page=incoming_embeddings_by_page
        )
    else:
        replace_document_page_embeddings(db, scope=scope)

    manifest_payload = persist_revision_serving_state(db, scope=scope, trace=trace)
    with trace_publication_stage(trace, "namespace_generation_lock_wait"):
        generation = lock_namespace_generation(
            db,
            user_id=scope.user_id,
            namespace=scope.namespace,
        )
    patch_namespace_map_snapshot(
        db,
        scope=scope,
        manifest_payload=manifest_payload,
        current_generation=generation,
        trace=trace,
    )
    with trace_publication_stage(trace, "namespace_generation_lock_wait"):
        advance_namespace_generation(
            db,
            user_id=scope.user_id,
            namespace=scope.namespace,
            locked_generation=generation,
        )
    _invalidate_namespace_after_commit(
        db,
        user_id=scope.user_id,
        namespace=scope.namespace,
    )
    return manifest_payload


def _delete_or_transfer_scope_chunks(
    db: Session,
    *,
    corpus_storage: CorpusStorage,
    scope: DocumentPublicationScope,
    scope_id: str,
) -> None:
    """Delete this scope's chunks, transferring shared boundary assets to live peers.

    Its chunks are the rows published for it before and the text baseline's
    page rows of the pages it owns (``unit_text_pages``). A page row is its
    own scope: one of a page the scope does not own stays even when the two
    scope ids are equal.
    """
    scope_chunks = list(
        db.scalars(
            select(corpus_storage.DocumentChunk)
            .where(corpus_storage.DocumentChunk.document_id == scope.document_id)
            .where(corpus_storage.DocumentChunk.job_result_id == scope.job_result_id)
            .where(
                or_(
                    and_(
                        corpus_storage.DocumentChunk.chunk_metadata["scope_id"].as_string()
                        == scope_id,
                        not_(is_text_page_row(corpus_storage.DocumentChunk)),
                    ),
                    text_page_rows_of(
                        unit_text_pages(
                            db, job_result_id=scope.job_result_id, scope_id=scope_id
                        ),
                        corpus_storage.DocumentChunk,
                    ),
                )
            )
        ).all()
    )
    if not scope_chunks:
        return

    scope_assets_by_id = {
        str(chunk.chunk_id): chunk
        for chunk in scope_chunks
        if chunk.chunk_type in ("image", "table") and chunk.chunk_id
    }
    transferred_asset_pks: set[str] = set()
    if scope_assets_by_id:
        peer_chunks = list(
            db.scalars(
                select(corpus_storage.DocumentChunk)
                .where(corpus_storage.DocumentChunk.document_id == scope.document_id)
                .where(corpus_storage.DocumentChunk.job_result_id == scope.job_result_id)
                .where(
                    corpus_storage.DocumentChunk.chunk_metadata["scope_id"].as_string()
                    != scope_id
                )
            ).all()
        )
        transfers = scope_asset_transfers(
            asset_chunk_ids=set(scope_assets_by_id),
            peer_metadatas=[peer.chunk_metadata for peer in peer_chunks],
        )
        for asset_chunk_id, peer_scope_id in transfers.items():
            asset_row = scope_assets_by_id[asset_chunk_id]
            asset_meta = dict(asset_row.chunk_metadata or {})
            asset_meta["scope_id"] = peer_scope_id
            asset_row.chunk_metadata = asset_meta
            transferred_asset_pks.add(str(asset_row.id))

    delete_pks = [
        str(chunk.id)
        for chunk in scope_chunks
        if str(chunk.id) not in transferred_asset_pks
    ]
    if delete_pks:
        db.execute(
            delete(corpus_storage.DocumentChunk)
            .where(corpus_storage.DocumentChunk.document_id == scope.document_id)
            .where(corpus_storage.DocumentChunk.job_result_id == scope.job_result_id)
            .where(corpus_storage.DocumentChunk.id.in_(delete_pks))
        )
    db.flush()


def _reuse_existing_revision_source_paths(
    db: Session,
    *,
    corpus_storage: CorpusStorage,
    scope: DocumentPublicationScope,
    incoming_chunks: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Reuse existing peer chunks on overlapping boundary pages instead of colliding."""
    incoming_paths = [
        source_path
        for chunk in incoming_chunks
        if (
            source_path := _get_source_path(
                chunk=chunk,
                chunk_metadata=_get_chunk_metadata(chunk),
            )
        )
    ]
    if not incoming_paths:
        return incoming_chunks

    existing_by_path = {
        str(row.source_chunk_path): row
        for row in db.scalars(
            select(corpus_storage.DocumentChunk)
            .where(corpus_storage.DocumentChunk.document_id == scope.document_id)
            .where(corpus_storage.DocumentChunk.job_result_id == scope.job_result_id)
            .where(corpus_storage.DocumentChunk.source_chunk_path.in_(incoming_paths))
        ).all()
        if row.source_chunk_path
    }
    if not existing_by_path:
        return incoming_chunks

    retained_chunks, incoming_edges_by_existing_id = reuse_existing_source_paths(
        existing_chunk_id_by_path={
            path: str(row.chunk_id or "") for path, row in existing_by_path.items()
        },
        incoming_chunks=incoming_chunks,
    )
    for row in existing_by_path.values():
        extra_edges = incoming_edges_by_existing_id.get(str(row.chunk_id or ""))
        if not extra_edges:
            continue
        row_meta = dict(row.chunk_metadata or {})
        existing_edges = row_meta.get("connect_to")
        row_meta["connect_to"] = merge_connections(
            existing_edges if isinstance(existing_edges, list) else [],
            extra_edges,
        )
        row.chunk_metadata = row_meta

    return retained_chunks


def _delete_scope_exclusive_leaf_sections(
    db: Session,
    *,
    scope: DocumentPublicationScope,
    incoming_chunks: list[dict[str, Any]],
) -> None:
    corpusStorage: CorpusStorage = CorpusStorage.resolve_namespace(scope.namespace)
    other_section_ids = set(
        db.scalars(
            select(corpusStorage.DocumentChunk.section_id)
            .where(corpusStorage.DocumentChunk.document_id == scope.document_id)
            .where(corpusStorage.DocumentChunk.job_result_id == scope.job_result_id)
            .where(corpusStorage.DocumentChunk.section_id.is_not(None))
            .distinct()
        ).all()
    )
    existing_sections = list(
        db.scalars(
            select(corpusStorage.DocumentSection)
            .where(corpusStorage.DocumentSection.document_id == scope.document_id)
            .where(corpusStorage.DocumentSection.job_result_id == scope.job_result_id)
        ).all()
    )
    if not existing_sections:
        return

    retained_paths: set[str] = set()
    for section in existing_sections:
        # A title of the chapter tree stays while it has no rows of its own.
        if section.section_id in other_section_ids or is_directory_title(
            section.section_metadata
        ):
            retained_paths.update(_self_and_ancestor_paths(section.section_path))

    for chunk in incoming_chunks:
        safe_chunk = cast(dict[str, Any], remove_nul_characters(chunk))
        chunk_metadata = _get_chunk_metadata(safe_chunk)
        source_path = _get_source_path(
            chunk=safe_chunk,
            chunk_metadata=chunk_metadata,
        )
        retained_paths.update(
            _strict_ancestor_paths(
                section_parts_from_chunk_path(
                    source_path,
                    source_file_name=scope.source_file_name,
                )
            )
        )

    stale_section_ids = [
        section.section_id
        for section in existing_sections
        if section.section_path not in retained_paths
    ]
    if stale_section_ids:
        db.execute(
            delete(corpusStorage.DocumentSection)
            .where(corpusStorage.DocumentSection.document_id == scope.document_id)
            .where(corpusStorage.DocumentSection.job_result_id == scope.job_result_id)
            .where(corpusStorage.DocumentSection.section_id.in_(stale_section_ids))
        )


def _reconnect_media_chunks(
    db: Session,
    *,
    corpus_storage: CorpusStorage,
    scope: DocumentPublicationScope,
) -> None:
    """Point kept video/audio chunks' ``embedded_by`` edges at the rows that now embed them."""
    media_chunks = list(
        db.scalars(
            select(corpus_storage.DocumentChunk)
            .where(corpus_storage.DocumentChunk.document_id == scope.document_id)
            .where(corpus_storage.DocumentChunk.job_result_id == scope.job_result_id)
            .where(corpus_storage.DocumentChunk.chunk_type.in_(sorted(PAGE_MEDIA_KINDS)))
        ).all()
    )
    if not media_chunks:
        return
    owners_by_media_id = media_owner_ids(db.execute(
        select(
            corpus_storage.DocumentChunk.chunk_id,
            corpus_storage.DocumentChunk.chunk_metadata,
        )
        .where(corpus_storage.DocumentChunk.document_id == scope.document_id)
        .where(corpus_storage.DocumentChunk.job_result_id == scope.job_result_id)
        .where(corpus_storage.DocumentChunk.chunk_type.not_in(sorted(PAGE_MEDIA_KINDS)))
        .order_by(
            corpus_storage.DocumentChunk.sort_order, corpus_storage.DocumentChunk.id
        )
    ).all())
    for media_chunk in media_chunks:
        media_chunk.chunk_metadata = reconnected_media_metadata(
            media_chunk.chunk_metadata,
            owners_by_media_id.get(str(media_chunk.chunk_id), []),
        )
    db.flush()


def _normalize_revision_sort_orders(
    db: Session,
    *,
    scope: DocumentPublicationScope,
) -> None:
    corpusStorage: CorpusStorage = CorpusStorage.resolve_namespace(scope.namespace)
    chunks = list(
        db.scalars(
            select(corpusStorage.DocumentChunk)
            .where(corpusStorage.DocumentChunk.document_id == scope.document_id)
            .where(corpusStorage.DocumentChunk.job_result_id == scope.job_result_id)
            .order_by(
                corpusStorage.DocumentChunk.sort_order,
                corpusStorage.DocumentChunk.id,
            )
        ).all()
    )
    if not chunks:
        return

    ordered_chunks = sorted(
        chunks,
        key=lambda row: (
            scope_sort_key(row.chunk_metadata),
            int(row.sort_order or 0),
            str(row.id or ""),
        ),
    )
    for new_order, chunk in enumerate(ordered_chunks):
        if chunk.sort_order != new_order:
            chunk.sort_order = new_order

    sections = list(
        db.scalars(
            select(corpusStorage.DocumentSection)
            .where(corpusStorage.DocumentSection.document_id == scope.document_id)
            .where(corpusStorage.DocumentSection.job_result_id == scope.job_result_id)
            .order_by(
                corpusStorage.DocumentSection.sort_order,
                corpusStorage.DocumentSection.section_id,
            )
        ).all()
    )
    sections_by_id = {section.section_id: section for section in sections}
    sections_by_path = {section.section_path: section for section in sections}
    visited_paths: list[str] = []
    seen_paths: set[str] = set()
    for chunk in ordered_chunks:
        section = sections_by_id.get(chunk.section_id or "")
        if section is None:
            continue
        for ancestor_path in _self_and_ancestor_paths(section.section_path):
            if ancestor_path not in seen_paths and ancestor_path in sections_by_path:
                seen_paths.add(ancestor_path)
                visited_paths.append(ancestor_path)
    for section in sections:
        if section.section_path not in seen_paths:
            seen_paths.add(section.section_path)
            visited_paths.append(section.section_path)
    for new_order, path in enumerate(visited_paths):
        section = sections_by_path[path]
        if section.sort_order != new_order:
            section.sort_order = new_order

    db.flush()


def scope_sort_key(metadata: Any) -> tuple[int, int, int]:
    """Chapters by page range and sheet groups by number first, other chunks after."""
    if isinstance(metadata, dict):
        scope_id = str(metadata.get("scope_id") or "").strip()
        matched = _SCOPE_ID_RE.fullmatch(scope_id)
        if matched is not None:
            return (0, int(matched.group(1)), int(matched.group(2)))
        sheet_group = _SHEET_GROUP_SCOPE_ID_RE.fullmatch(scope_id)
        if sheet_group is not None:
            return (0, int(sheet_group.group(1)), 0)
    return (1, 0, 0)


def prepare_scope_chunk(
    chunk: dict[str, Any],
    *,
    scope_id: str,
    prior_page_assets_by_page: dict[int, dict[str, Any]],
    prior_page_media: PageMedia,
) -> tuple[dict[str, Any], dict[str, Any], dict[int, list[float]]]:
    """One incoming chunk of a scope publication: the chunk, its metadata and its page vectors."""
    safe_chunk = cast(dict[str, Any], remove_nul_characters(chunk))
    chunk_metadata = dict(_get_chunk_metadata(safe_chunk))
    page_embeddings = extract_and_strip_page_embeddings(chunk_metadata)
    if scope_id != "*":
        chunk_metadata["scope_id"] = scope_id
    chunk_type = str(safe_chunk.get("type") or safe_chunk.get("chunk_type") or "text")
    if chunk_type == "page":
        if scope_id != "*":
            chunk_metadata["enrichment_state"] = _REFINED_ENRICHMENT_STATE
        else:
            chunk_metadata.setdefault("enrichment_state", _REFINED_ENRICHMENT_STATE)
        inherit_missing_page_assets(chunk_metadata, prior_page_assets_by_page)
        inherit_missing_page_media(safe_chunk, chunk_metadata, prior_page_media)
    return safe_chunk, chunk_metadata, page_embeddings


def scope_asset_transfers(
    *,
    asset_chunk_ids: set[str],
    peer_metadatas: Iterable[object],
) -> dict[str, str]:
    """The scope each asset chunk of a replaced scope moves to: the first peer scope linking to it."""
    transfers: dict[str, str] = {}
    for peer_metadata in peer_metadatas:
        peer_meta = peer_metadata if isinstance(peer_metadata, dict) else {}
        peer_scope_id = str(peer_meta.get("scope_id") or "").strip()
        if not peer_scope_id:
            continue
        for target_id in iter_connected_target_ids({"chunk_metadata": peer_meta}):
            if target_id in asset_chunk_ids and target_id not in transfers:
                transfers[target_id] = peer_scope_id
    return transfers


def reuse_existing_source_paths(
    *,
    existing_chunk_id_by_path: dict[str, str],
    incoming_chunks: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, list[Any]]]:
    """Drop incoming chunks whose path a kept chunk already has.

    Returns the incoming chunks that stay, with their links to dropped chunks
    pointed at the kept ones, and the dropped chunks' links to add to each
    kept chunk.
    """
    remapped_ids: dict[str, str] = {}
    incoming_edges_by_existing_id: dict[str, list[Any]] = {}
    retained_chunks: list[dict[str, Any]] = []
    for chunk in incoming_chunks:
        metadata = _get_chunk_metadata(chunk)
        source_path = _get_source_path(chunk=chunk, chunk_metadata=metadata)
        if (source_path or "") not in existing_chunk_id_by_path:
            retained_chunks.append(chunk)
            continue
        incoming_id = str(chunk.get("chunk_id") or "").strip()
        existing_id = existing_chunk_id_by_path[source_path or ""].strip()
        if incoming_id and existing_id and incoming_id != existing_id:
            remapped_ids[incoming_id] = existing_id
        incoming_edges = metadata.get("connect_to")
        if existing_id and isinstance(incoming_edges, list) and incoming_edges:
            incoming_edges_by_existing_id.setdefault(existing_id, []).extend(
                incoming_edges
            )

    if remapped_ids:
        for index, chunk in enumerate(retained_chunks):
            metadata = _get_chunk_metadata(chunk)
            connections = metadata.get("connect_to")
            if not isinstance(connections, list) or not connections:
                continue
            rewritten: list[Any] = []
            for item in connections:
                if not isinstance(item, dict):
                    rewritten.append(item)
                    continue
                target = str(item.get("target") or "").strip()
                mapped = remapped_ids.get(target)
                rewritten.append({**item, "target": mapped} if mapped else item)
            retained_chunks[index] = {
                **chunk,
                "metadata": {**metadata, "connect_to": merge_connections(rewritten)},
            }
    return retained_chunks, incoming_edges_by_existing_id


def media_owner_ids(owners: Iterable[Sequence[object]]) -> dict[str, list[str]]:
    """The chunks, in order, that embed each video or audio chunk."""
    owners_by_media_id: dict[str, list[str]] = {}
    for owner_id, owner_metadata in owners:
        if not isinstance(owner_metadata, dict):
            continue
        for connection in parse_connect_to(owner_metadata.get("connect_to")):
            if isinstance(connection, dict) and connection.get("relation") == RELATION_EMBEDS:
                owners_by_media_id.setdefault(str(connection.get("target") or ""), []).append(
                    str(owner_id)
                )
    return owners_by_media_id


def reconnected_media_metadata(metadata: object, owner_ids: list[str]) -> dict[str, Any]:
    """A video or audio chunk's metadata with its ``embedded_by`` links set to ``owner_ids``."""
    updated = dict(metadata) if isinstance(metadata, dict) else {}
    kept = [
        connection
        for connection in parse_connect_to(updated.get("connect_to"))
        if not (
            isinstance(connection, dict)
            and connection.get("relation") == RELATION_EMBEDDED_BY
        )
    ]
    updated["connect_to"] = merge_connections(
        kept,
        [{"target": owner_id, "relation": RELATION_EMBEDDED_BY} for owner_id in owner_ids],
    )
    return updated


def _self_and_ancestor_paths(section_path: str) -> list[str]:
    parts = [part for part in section_path.split(" / ") if part]
    return [" / ".join(parts[:depth]) for depth in range(1, len(parts) + 1)]


def _strict_ancestor_paths(section_parts: list[str]) -> list[str]:
    parts = [part for part in section_parts if part]
    if len(parts) <= 1:
        return []
    return [" / ".join(parts[:depth]) for depth in range(1, len(parts))]


def _invalidate_namespace_after_commit(
    db: Session, *, user_id: str, namespace: str
) -> None:
    """Invalidate after SQL visibility; a rolled-back publication never advances Redis."""
    is_active: list[bool] = [True]

    def invalidate(session: Session) -> None:
        del session
        if is_active[0]:
            bump_retrieval_namespace_cache_version_sync(
                user_id=user_id, namespace=namespace
            )
        is_active[0] = False

    def cancel(session: Session) -> None:
        del session
        is_active[0] = False

    db.begin() if not db.in_transaction() else None
    event.listen(db, "after_commit", invalidate, once=True)
    event.listen(db, "after_rollback", cancel, once=True)
