"""Visual page embedding discovery (pgvector cosine) and RRF hybrid fusion."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import partial
from itertools import groupby
from typing import Any

from loguru import logger
from pgvector import HalfVector
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from shared.core.retrieval_timing import measure_stage
from shared.core.config import settings
from shared.models.database.document import PAGE_EMBEDDING_PREFIX_DIMENSIONS
from shared.services.ai.embedding import embed_query
from shared.services.retrieval.corpus_storage import CorpusStorage
from shared.services.retrieval.document_scope import DocumentScope
from shared.services.retrieval.hydration.connected import hydrate_connected_target_rows
from shared.services.retrieval.hydration.row_utils import (
    apply_matched_page_nums,
    coerce_page_nums,
    extract_matched_page_nums,
    is_unrefined_page,
    iter_connected_target_ids,
    normalize_chunk_type,
)
from shared.services.retrieval.lexical.scope import LexicalScope
from shared.services.retrieval.read_connection import own_read_session, release_read_connection
from shared.services.retrieval.search.map_unit_discovery import (
    DiscoveryResult,
    _as_metadata_dict,
    _build_signal_clause,
    map_unit_discovery,
)
from shared.services.retrieval.search.rank_fusion import (
    aggregate_page_hits,
    fuse_by_reciprocal_rank,
)
from shared.services.retrieval.search.scoring import normalize_row_scores
from shared.services.retrieval.search.visual_page_ranking import (
    VisualPageFilters,
    build_section_page_search_sql,
    build_visual_page_search_sql,
    count_candidate_pages,
    count_nearest_pages,
)
from shared.services.retrieval.section_target import SectionTarget, section_targets_sql
from shared.services.retrieval.settings import ASSET_CHUNK_TYPES, DEFAULT_TOP_K
from shared.services.retrieval.required_query_embedding import RequiredQueryEmbeddingException

__all__ = [
    "hybrid_discovery",
    "light_unrefined_section_pages",
    "visual_page_discovery",
]


def _build_visual_revision_scope(
    revision_pins: Mapping[str, str] | None,
) -> tuple[str, str, dict[str, Any]]:
    if revision_pins is None:
        return ("AND d.current_job_result_id = dpe.job_result_id", "", {})
    pairs = [
        (str(document_id).strip(), str(job_result_id).strip())
        for document_id, job_result_id in revision_pins.items()
        if str(document_id).strip() and str(job_result_id).strip()
    ]
    if not pairs:
        return "", "AND FALSE", {}
    params: dict[str, Any] = {}
    placeholders: list[str] = []
    for index, (document_id, job_result_id) in enumerate(pairs):
        document_key = f"_vpin_document_{index}"
        revision_key = f"_vpin_revision_{index}"
        placeholders.append(f"(:{document_key}, :{revision_key})")
        params[document_key] = document_id
        params[revision_key] = job_result_id
    return (
        "",
        f"AND (dpe.document_id, dpe.job_result_id) IN ({', '.join(placeholders)})",
        params,
    )


def _build_visual_exclude_sections_clause(
    exclude_sections: list[dict[str, str]],
) -> tuple[str, dict[str, Any]]:
    parts: list[str] = []
    params: dict[str, Any] = {}
    for index, item in enumerate(exclude_sections):
        if not isinstance(item, dict):
            continue
        document_id = str(item.get("document_id") or "").strip()
        section_path = str(item.get("section_path") or "").strip()
        if not document_id or not section_path:
            continue
        doc_key = f"_vexc_doc_{index}"
        path_key = f"_vexc_path_{index}"
        like_key = f"_vexc_pathlike_{index}"
        params[doc_key] = document_id
        params[path_key] = section_path
        params[like_key] = f"{section_path} / %"
        parts.append(
            f"(dc.document_id = :{doc_key} AND "
            f"(ds.section_path = :{path_key} OR ds.section_path LIKE :{like_key}))"
        )
    if not parts:
        return "", {}
    return f"AND NOT ({' OR '.join(parts)})", params


def _aggregate_visual_page_hits(raw_rows: Sequence[Any]) -> list[dict[str, Any]]:
    primaries = aggregate_page_hits(raw_row._mapping for raw_row in raw_rows)
    for primary in primaries:
        primary.pop("nearest_page_count", None)
        primary["chunk_metadata"] = _as_metadata_dict(primary.get("chunk_metadata"))
    return primaries


class VisualQueryEmbedding:
    """Encode the full vector and its prefix once for all searches in this request."""

    def __init__(self, query: str) -> None:
        self._query: str = query
        self._parameters: dict[str, str] | None = None
        self._is_shared: bool = False
        self._encoding: asyncio.Task[dict[str, str]] | None = None

    @staticmethod
    @asynccontextmanager
    async def share_for_batch(query: str) -> AsyncIterator[VisualQueryEmbedding]:
        """Only the batch owns cancellation. A failed provider attempt stays failed for peers."""
        embedding = VisualQueryEmbedding(query.strip())
        embedding._is_shared = True
        try:
            yield embedding
        finally:
            if embedding._encoding is not None:
                embedding._encoding.cancel()
                await asyncio.gather(embedding._encoding, return_exceptions=True)

    @property
    def has_vector(self) -> bool:
        return self._parameters is not None

    @property
    def is_shared(self) -> bool:
        return self._is_shared

    def start_shared_encoding(self) -> None:
        """Overlap the provider call with releasing the first eligible group's connection."""
        if self._is_shared and self._encoding is None:
            self._encoding = asyncio.create_task(asyncio.to_thread(self._encode))

    def _encode(self) -> dict[str, str]:
        vector: list[float] = embed_query(self._query, usage_task="retrieval.query_embed")
        return {
            "query_embedding": HalfVector(vector).to_text(),
            "query_embedding_prefix": HalfVector(
                vector[:PAGE_EMBEDDING_PREFIX_DIMENSIONS]
            ).to_text(),
        }

    @measure_stage("query_embedding")
    async def get(self) -> Mapping[str, str]:
        if self._parameters is not None:
            return self._parameters
        try:
            self.start_shared_encoding()
            if self._encoding is not None:
                parameters = await asyncio.shield(self._encoding)
            else:
                parameters = await asyncio.to_thread(self._encode)
        except Exception as exc:
            raise RequiredQueryEmbeddingException(
                internal_message="Required retrieval query embedding failed",
                provider="query_embedding", original_exception=exc,
            ) from exc
        self._parameters = parameters
        return parameters


@dataclass(frozen=True)
class _VisualDocumentScope:
    storage: CorpusStorage
    documents: DocumentScope
    revision_join: str
    revision_clause: str
    document_clause: str
    parameters: dict[str, Any]
    has_inline_build_pins: bool


def _resolve_visual_document_scope(
    *,
    user_id: str,
    namespace: str,
    exclude_document_ids: list[str],
    document_scope: DocumentScope,
    revision_pins: Mapping[str, str] | None,
) -> _VisualDocumentScope:
    from shared.services.retrieval.lexical.reader import PublishedLexicalRead

    storage: CorpusStorage = CorpusStorage.resolve_namespace(namespace)
    documents: DocumentScope = document_scope.excluding(exclude_document_ids)
    revision_join, revision_clause, revision_parameters = _build_visual_revision_scope(
        revision_pins
    )
    document_clause, document_parameters = documents.sql()
    native_read = PublishedLexicalRead.current()
    has_inline_build_pins: bool = False
    if (
        native_read is not None
        and native_read.scope.namespace == namespace
        and native_read.scope.ownerId == storage.resolve_owner(user_id)
        and native_read.manifestId is None
        and not CorpusStorage.resolve_namespace(namespace).usesAdditivePublication()
    ):
        has_inline_build_pins = True
        # Inline native builds can still be searched after PostgreSQL publishes
        # a replacement. Score visual pages only while their build is current.
        document_clause += """
            AND (d.document_id, d.current_indexing_build_id) IN (
                SELECT * FROM unnest(
                    CAST(:visual_document_ids AS varchar[]),
                    CAST(:visual_build_ids AS varchar[])
                )
            )
        """
        build_pins: dict[str, str] = {
            document_id: build_id
            for document_id, build_id in native_read.builds.items()
            if documents.allows(document_id)
        }
        document_parameters = {
            **document_parameters,
            "visual_document_ids": list(build_pins),
            "visual_build_ids": list(build_pins.values()),
        }
    return _VisualDocumentScope(
        storage=storage,
        documents=documents,
        revision_join=revision_join,
        revision_clause=revision_clause,
        document_clause=document_clause,
        parameters={
            "user_id": storage.resolve_owner(user_id),
            "namespace": namespace,
            **revision_parameters,
            **document_parameters,
        },
        has_inline_build_pins=has_inline_build_pins,
    )


def _can_search_visual_pages(
    query: str, top_k: int, chunk_types: set[str] | None,
    revision_pins: Mapping[str, str] | None,
) -> bool:
    return (
        bool(settings.VISUAL_RETRIEVAL_ENABLED)
        and bool(query.strip())
        and top_k > 0
        and (revision_pins is None or bool(revision_pins))
        and (
            chunk_types is None
            or "page" in chunk_types
            or chunk_types.issubset(ASSET_CHUNK_TYPES)
        )
    )


@measure_stage("visual_check")
async def _has_visual_embeddings(db: AsyncSession, scope: _VisualDocumentScope) -> bool:
    statement: str = f"""
        SELECT EXISTS (
            SELECT 1
            FROM document_page_embeddings dpe
            JOIN documents d
                ON d.document_id = dpe.document_id
                {scope.revision_join}
            WHERE d.user_id = :user_id
                AND d.namespace = :namespace
                AND d.status = 'active'
                {scope.revision_clause}
                {scope.document_clause}
        )
    """
    result = await db.execute(text(scope.storage.compile_sql(statement)), scope.parameters)
    return bool(result.scalar())


async def _has_page_mappings(
    db: AsyncSession, *, user_id: str, namespace: str, documents: DocumentScope,
) -> bool:
    """A page cannot match either ranking pass without an array of page numbers.

    This is only a necessary condition. When a mapping exists, ranking still
    checks revisions, attempts, section filters and every individual page.
    """
    storage = CorpusStorage.resolve_namespace(namespace)
    clause, parameters = documents.sql()
    statement = f"""
        SELECT EXISTS (
            SELECT 1 FROM documents d
            JOIN document_chunks dc ON dc.document_id = d.document_id
                AND dc.job_result_id = d.current_job_result_id
            WHERE d.user_id = :user_id AND d.namespace = :namespace AND d.status = 'active'
                {clause}
                AND dc.chunk_type = 'page'
                AND json_typeof(dc.chunk_metadata -> 'page_nums') = 'array'
        )
    """
    return bool(await db.scalar(text(storage.compile_sql(statement)), {
        **parameters, "user_id": storage.resolve_owner(user_id), "namespace": namespace,
    }))


async def has_visual_query_embeddings(
    db: AsyncSession,
    *,
    user_id: str,
    namespace: str,
    query: str,
    top_k: int,
    exclude_document_ids: list[str],
    document_scope: DocumentScope,
    chunk_types: set[str] | None,
    revision_pins: Mapping[str, str] | None,
) -> bool:
    """Check whether the visual channel needs a query vector in this read view."""
    if not _can_search_visual_pages(query, top_k, chunk_types, revision_pins):
        return False
    return await _has_visual_embeddings(
        db,
        _resolve_visual_document_scope(
            user_id=user_id,
            namespace=namespace,
            exclude_document_ids=exclude_document_ids,
            document_scope=document_scope,
            revision_pins=revision_pins,
        ),
    )


def _build_visual_page_filters(
    scope: _VisualDocumentScope,
    *,
    additive: bool,
    uses_current_revision: bool,
    section_clauses: str,
) -> VisualPageFilters:
    def restrict_revision(table: str) -> str:
        current: str = (
            f"AND d.current_job_result_id = {table}.job_result_id"
            if uses_current_revision
            else ""
        )
        return f"{current} {scope.revision_clause.replace('dpe.', f'{table}.')}"

    return VisualPageFilters(
        document_clause=scope.document_clause,
        chunk_revision_clause=restrict_revision("dc"),
        vector_revision_clause=restrict_revision("dpe"),
        section_clauses=section_clauses,
        attempt_join=(
            "LEFT JOIN document_enrichment_publications ep ON ep.id = dc.enrichment_attempt_id"
            if additive
            else ""
        ),
        attempt_clause=(
            "AND (dc.enrichment_attempt_id IS NULL OR ep.state IN ('writing', 'published'))"
            if additive
            else ""
        ),
        attempt_columns=(
            "dc.id AS source_row_id, dc.enrichment_attempt_id," if additive else ""
        ),
        # Match stored_chunk_key, including distinct additive publication rows.
        chunk_key="dc.id" if additive else "dc.chunk_id",
        visual_build=(
            "COALESCE(dc.enrichment_attempt_id, d.current_indexing_build_id)"
            if additive
            else "d.current_indexing_build_id"
        ),
    )


def _has_hidden_shortfall(rows: Sequence[Any], top_k: int) -> bool:
    """Whether hidden pages took result places while further pages were left unread."""
    if not rows:
        return True
    if rows[0].nearest_page_count < count_nearest_pages(top_k):
        return False
    pages: set[tuple[str, str, int]] = {
        (row.document_id, row.job_result_id, page)
        for row in rows
        for page in row.matched_page_nums
    }
    return len(pages) < top_k


@measure_stage("nearest_pages")
async def _search_nearest_pages(
    db: AsyncSession,
    *,
    scope: _VisualDocumentScope,
    filters: VisualPageFilters,
    filter_params: Mapping[str, Any],
    embedding_parameters: Mapping[str, str],
    top_k: int,
    visible_pages_first: bool,
    section_batch: Sequence[tuple[str, str]] = (),
) -> Sequence[Any]:
    """Run the nearest-page search, repeating it over visible pages only when needed."""
    params: dict[str, Any] = {
        **scope.parameters,
        **filter_params,
        **embedding_parameters,
        "candidate_pages": count_candidate_pages(top_k),
        "nearest_pages": count_nearest_pages(top_k),
        "top_k": top_k,
    }

    if section_batch:
        params["section_documents"] = [document for document, _ in section_batch]
        params["section_paths"] = [path for _, path in section_batch]
        statement = build_section_page_search_sql(filters)
        result = await db.execute(text(scope.storage.compile_sql(statement)), params)
        return result.all()

    async def run(*, visible_first: bool) -> Sequence[Any]:
        statement: str = build_visual_page_search_sql(
            filters, visible_pages_first=visible_first
        )
        result = await db.execute(text(scope.storage.compile_sql(statement)), params)
        return result.all()

    rows: Sequence[Any] = await run(visible_first=visible_pages_first)
    if visible_pages_first or not _has_hidden_shortfall(rows, top_k):
        return rows
    logger.info(
        "search.visual_page_discovery: {} rows left by hidden pages, "
        "ranking visible pages only",
        len(rows),
    )
    return await run(visible_first=True)


@measure_stage("visual")
async def visual_page_discovery(
    db: AsyncSession | None,
    *,
    user_id: str,
    namespace: str,
    query: str,
    top_k: int,
    exclude_document_ids: list[str] | None = None,
    exclude_sections: list[dict[str, str]] | None = None,
    document_scope: DocumentScope = DocumentScope(),
    chunk_types: set[str] | None = None,
    signal_paths: list[str] | None = None,
    filter_mode: str = "delete",
    revision_pins: Mapping[str, str] | None = None,
    section_targets: list[SectionTarget] | None = None,
    query_embedding: VisualQueryEmbedding | None = None,
    has_confirmed_embeddings: bool = False,
) -> DiscoveryResult:
    """Return the chunks on the pages whose images are nearest to the query."""
    if db is None:
        raise ValueError("database session required for visual_page_discovery")
    normalized_query = str(query or "").strip()
    if not _can_search_visual_pages(normalized_query, top_k, chunk_types, revision_pins):
        return DiscoveryResult(status="discovery_done", payload={"fused_rows": []})

    t0 = time.monotonic()
    exclude_doc_list = list(exclude_document_ids or [])
    exclude_sec_list = list(exclude_sections or [])
    scope: _VisualDocumentScope = _resolve_visual_document_scope(
        user_id=user_id,
        namespace=namespace,
        exclude_document_ids=exclude_doc_list,
        document_scope=document_scope,
        revision_pins=revision_pins,
    )
    # The parallel path already probed this scope before starting both channels.
    # Ranking still enforces document visibility and the current revision in SQL.
    if not has_confirmed_embeddings and not await _has_visual_embeddings(db, scope):
        return DiscoveryResult(status="discovery_done", payload={"fused_rows": []})

    await release_read_connection(db)
    embedding = query_embedding or VisualQueryEmbedding(normalized_query)
    embedding_parameters = await embedding.get()

    signal_clause, signal_params = _build_signal_clause(
        signal_paths or [], filter_mode
    )
    section_clause, section_params = section_targets_sql(
        section_targets, document_column="dc.document_id"
    )
    exclude_clause, exclude_params = _build_visual_exclude_sections_clause(
        exclude_sec_list
    )
    additive = CorpusStorage.resolve_namespace(namespace).usesAdditivePublication()
    raw_rows: Sequence[Any] = await _search_nearest_pages(
        db,
        scope=scope,
        filters=_build_visual_page_filters(
            scope,
            additive=additive,
            uses_current_revision=revision_pins is None or additive,
            section_clauses=f"{signal_clause} {section_clause} {exclude_clause}",
        ),
        filter_params={**signal_params, **section_params, **exclude_params},
        embedding_parameters=embedding_parameters,
        top_k=int(top_k),
        visible_pages_first=bool(signal_clause or section_clause or exclude_clause),
    )

    primaries = _aggregate_visual_page_hits(raw_rows)
    if scope.has_inline_build_pins or additive:
        for primary in primaries:
            primary["build_id"] = primary["visual_build_id"]
            if additive:
                primary["uses_additive_visibility"] = True
            else:
                primary["uses_inline_build"] = True

    if chunk_types is not None and chunk_types.issubset(ASSET_CHUNK_TYPES):
        connected = await hydrate_connected_target_rows(
            db=db,
            rows=primaries,
            exclude_document_ids=exclude_doc_list,
            exclude_sections=exclude_sec_list,
            document_scope=scope.documents,
            revision_pins=revision_pins,
            lexicalScope=LexicalScope(ownerId=scope.storage.resolve_owner(user_id), namespace=namespace) if additive else None,
        )
        connected_by_id = {
            (row.get("build_id"), str(row["chunk_id"])): row
            for row in connected
            if row.get("chunk_id")
        }
        asset_rows: list[dict[str, Any]] = []
        seen_ids: set[tuple[str | None, str]] = set()
        for primary in primaries:
            score = float(primary.get("score") or 0.0)
            for target_id in iter_connected_target_ids(primary):
                key: tuple[str | None, str] = (primary.get("build_id"), target_id)
                target = connected_by_id.get(key)
                if target is None:
                    continue
                if (
                    key in seen_ids
                    or normalize_chunk_type(target.get("chunk_type")) not in chunk_types
                ):
                    continue
                seen_ids.add(key)
                item = dict(target)
                item["score"] = score
                item["page_similarity"] = primary["page_similarity"]
                if scope.has_inline_build_pins:
                    item["visual_build_id"] = primary["build_id"]
                    item["uses_inline_build"] = True
                asset_rows.append(item)
        fused_rows = asset_rows[:top_k]
    else:
        fused_rows = primaries

    if fused_rows:
        normalize_row_scores(
            fused_rows,
            source_field="score",
            target_field="discovery_score",
            default=0.5,
        )
    latency = int((time.monotonic() - t0) * 1000)
    logger.debug(
        "search.visual_page_discovery: {} fused rows, {}ms",
        len(fused_rows),
        latency,
    )
    return DiscoveryResult(
        status="discovery_done",
        payload={"fused_rows": fused_rows},
        latency_ms=latency,
    )


@measure_stage("visual")
async def _search_section_pages(
    db: AsyncSession,
    scope: _VisualDocumentScope,
    targets: Sequence[tuple[str, str]],
    embedding: VisualQueryEmbedding,
    *,
    uses_current_revision: bool,
) -> Sequence[Any]:
    # The probe avoids an embedding call on empty scopes. Once we have a vector,
    # the section query itself checks scope, revision and publication visibility.
    if not embedding.has_vector and not await _has_visual_embeddings(db, scope):
        return ()
    await release_read_connection(db)
    additive = scope.storage.usesAdditivePublication()
    return await _search_nearest_pages(
        db,
        scope=scope,
        filters=_build_visual_page_filters(
            scope,
            additive=additive,
            uses_current_revision=uses_current_revision or additive,
            section_clauses="",
        ),
        filter_params={},
        embedding_parameters=await embedding.get(),
        top_k=DEFAULT_TOP_K,
        visible_pages_first=True,
        section_batch=targets,
    )


async def light_unrefined_section_pages(
    db: AsyncSession | None,
    *,
    user_id: str,
    namespace: str,
    query: str,
    rows: list[dict[str, Any]],
    document_scope: DocumentScope = DocumentScope(),
    revision_pins: Mapping[str, str] | None = None,
    query_embedding: VisualQueryEmbedding | None = None,
) -> None:
    """Populate ``matched_page_nums`` on unrefined page rows via section-scoped visual discovery."""
    if (
        db is None
        or not rows
        or not str(query or "").strip()
        or not bool(getattr(settings, "VISUAL_RETRIEVAL_ENABLED", True))
    ):
        return

    pending: list[dict[str, Any]] = []
    targets: list[tuple[str, str]] = []
    seen_targets: set[tuple[str, str]] = set()
    for row in rows:
        if normalize_chunk_type(row.get("chunk_type")) != "page":
            continue
        if not is_unrefined_page(row):
            continue
        if extract_matched_page_nums(row):
            continue
        document_id = str(row.get("document_id") or "").strip()
        section_path = str(row.get("section_path") or "").strip()
        if not document_id or not section_path:
            continue
        pending.append(row)
        target = (document_id, section_path)
        if target not in seen_targets:
            seen_targets.add(target)
            targets.append(target)

    if not pending or not targets:
        return

    scope = _resolve_visual_document_scope(
        user_id=user_id,
        namespace=namespace,
        exclude_document_ids=[],
        document_scope=document_scope,
        revision_pins=revision_pins,
    )
    embedding = query_embedding or VisualQueryEmbedding(str(query or '').strip())
    matches = await _search_section_pages(
        db, scope, targets, embedding, uses_current_revision=revision_pins is None
    )

    # Overlapping targets can return the same chunk. Preserve the original
    # target order and let the last matching section supply its page list.
    pages_by_chunk: dict[tuple[str, str], tuple[str | None, list[int]]] = {}
    for _, group in groupby(matches, key=lambda match: match.position):
        for vis_row in aggregate_page_hits(match._mapping for match in group):
            doc_id = str(vis_row.get("document_id") or "").strip()
            chunk_id = str(vis_row.get("chunk_id") or "").strip()
            pages = coerce_page_nums(vis_row.get("matched_page_nums"))
            if doc_id and chunk_id and pages:
                pages_by_chunk[(doc_id, chunk_id)] = (vis_row.get("visual_build_id"), pages)

    for row in pending:
        key = (
            str(row.get("document_id") or "").strip(),
            str(row.get("chunk_id") or "").strip(),
        )
        match = pages_by_chunk.get(key)
        if match is None:
            continue
        visual_build_id, pages = match
        if row.get("build_id") is None or row["build_id"] == visual_build_id:
            apply_matched_page_nums(row, pages)


@measure_stage("discovery")
async def hybrid_discovery(
    db: AsyncSession | None,
    *,
    user_id: str,
    namespace: str,
    query: str,
    top_k: int,
    exclude_document_ids: list[str] | None = None,
    exclude_sections: list[dict[str, str]] | None = None,
    document_scope: DocumentScope = DocumentScope(),
    chunk_types: set[str] | None = None,
    signal_paths: list[str] | None = None,
    filter_mode: str = "delete",
    revision_pins: Mapping[str, str] | None = None,
    publish_index_readiness: bool = True,
    section_targets: list[SectionTarget] | None = None,
    use_visual: bool = True,
    query_embedding: VisualQueryEmbedding | None = None,
) -> DiscoveryResult:
    """Fuse persisted lexical map-unit BM25 discovery with visual page discovery via RRF."""
    from shared.services.retrieval.lexical.reader import PublishedLexicalRead

    exclude_doc_list = list(exclude_document_ids or [])
    exclude_sec_list = list(exclude_sections or [])

    searchParameters = {
        "user_id": user_id,
        "namespace": namespace,
        "query": query,
        "top_k": top_k,
        "exclude_document_ids": exclude_doc_list,
        "exclude_sections": exclude_sec_list,
        "document_scope": document_scope,
        "chunk_types": chunk_types,
        "signal_paths": signal_paths,
        "filter_mode": filter_mode,
        "revision_pins": revision_pins,
        "section_targets": section_targets,
    }
    textSearch = partial(map_unit_discovery, db,
        publish_index_readiness=publish_index_readiness, **searchParameters)
    if (
        not use_visual
        or not settings.VISUAL_RETRIEVAL_ENABLED
        or getattr(PublishedLexicalRead.current(), "manifestId", None) is not None
    ):
        return await textSearch()

    embedding = query_embedding or VisualQueryEmbedding(str(query or '').strip())
    visualSearch = partial(visual_page_discovery, query_embedding=embedding, **searchParameters)
    additive = CorpusStorage.resolve_namespace(namespace).usesAdditivePublication()
    if additive:
        if db is None or db.bind is None:
            raise ValueError("parallel visual retrieval requires an asynchronous database bind")

        async def runVisual(visualDb: AsyncSession) -> DiscoveryResult:
            if not hasMappings:
                # A provider failure still fails every group that required it.
                await embedding.get()
                return DiscoveryResult(status="discovery_done", payload={"fused_rows": []})
            result = await visualSearch(visualDb, has_confirmed_embeddings=True)
            await release_read_connection(visualDb)
            return result

        engine = db.bind.engine if isinstance(db.bind, AsyncConnection) else db.bind
        async with AsyncSession(bind=engine) as visualDb:
            own_read_session(visualDb)
            hasVisual = await has_visual_query_embeddings(
                visualDb, user_id=user_id, namespace=namespace, query=query, top_k=top_k,
                exclude_document_ids=exclude_doc_list, document_scope=document_scope,
                chunk_types=chunk_types, revision_pins=revision_pins,
            )
            hasMappings = True
            if hasVisual and embedding.is_shared:
                embedding.start_shared_encoding()
                hasMappings = await _has_page_mappings(
                    visualDb, user_id=user_id, namespace=namespace,
                    documents=document_scope.excluding(exclude_doc_list),
                )
            await release_read_connection(visualDb)
            if not hasVisual:
                return await textSearch()
            tasks = (asyncio.create_task(textSearch()), asyncio.create_task(runVisual(visualDb)))
            try:
                lexical_result, visual_result = await asyncio.gather(*tasks)
            except BaseException:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise
    else:
        lexical_result = await textSearch()
        visual_result = await visualSearch(db)

    lexical_rows = list(lexical_result.payload.get("fused_rows") or [])
    lexical_builds: dict[str, str] = {
        row["document_id"]: row["build_id"]
        for row in lexical_rows
        if row.get("build_id")
    }
    visual_rows = [
        row for row in visual_result.payload.get("fused_rows") or []
        if additive or row.get("document_id") not in lexical_builds
        or row.get("visual_build_id") == lexical_builds[row["document_id"]]
    ]

    if not visual_rows:
        return lexical_result
    if not lexical_rows:
        visual_result.has_unhydrated_hits = lexical_result.has_unhydrated_hits
        return visual_result

    fused_rows = fuse_by_reciprocal_rank(lexical_rows, visual_rows, top_k)

    if fused_rows:
        await light_unrefined_section_pages(
            db,
            user_id=user_id,
            namespace=namespace,
            query=query,
            rows=fused_rows,
            document_scope=document_scope,
            revision_pins=revision_pins,
            query_embedding=embedding,
        )
        normalize_row_scores(
            fused_rows,
            source_field="score",
            target_field="discovery_score",
            default=0.5,
        )

    return DiscoveryResult(
        status="discovery_done",
        payload={"fused_rows": fused_rows},
        latency_ms=int(lexical_result.latency_ms or 0)
        + int(visual_result.latency_ms or 0),
        has_unhydrated_hits=lexical_result.has_unhydrated_hits,
    )
