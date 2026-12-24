"""Visual page embedding discovery (pgvector cosine) and RRF hybrid fusion."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Any

from loguru import logger
from pgvector import HalfVector
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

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
from shared.services.retrieval.search.scoring import normalize_row_scores
from shared.services.retrieval.search.visual_page_ranking import (
    VisualPageFilters,
    build_visual_page_search_sql,
    count_candidate_pages,
    count_nearest_pages,
)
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


def _build_visual_section_subtree_clause(
    targets: list[tuple[str, str | None]] | None,
) -> tuple[str, dict[str, Any]]:
    if not targets or not any(section_path for _document_id, section_path in targets):
        return "", {}
    parts: list[str] = []
    params: dict[str, Any] = {}
    for index, (document_id, section_path) in enumerate(targets):
        doc_key = f"_vsec_doc_{index}"
        params[doc_key] = document_id
        if not section_path:
            parts.append(f"(dc.document_id = :{doc_key})")
            continue
        path_key = f"_vsec_path_{index}"
        like_key = f"_vsec_pathlike_{index}"
        params[path_key] = section_path
        params[like_key] = f"{section_path} / %"
        parts.append(
            f"(dc.document_id = :{doc_key} AND "
            f"(ds.section_path = :{path_key} OR ds.section_path LIKE :{like_key}))"
        )
    return f"AND ({' OR '.join(parts)})", params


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


def _stored_chunk_key(row: Mapping[str, Any]) -> tuple[str, str]:
    return (str(row.get("document_id") or ""), str(row.get("source_row_id") or row.get("chunk_id") or ""))


def _aggregate_visual_page_hits(raw_rows: Sequence[Any]) -> list[dict[str, Any]]:
    primaries: list[dict[str, Any]] = []
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for raw_row in raw_rows:
        row = dict(raw_row._mapping)
        similarity = max(0.0, float(row.pop("similarity", 0.0) or 0.0))
        row.pop("nearest_page_count", None)
        page_nums = coerce_page_nums([row.pop("page_num", None)])
        key = _stored_chunk_key(row)
        existing = groups.get(key)
        if existing is None:
            row["chunk_metadata"] = _as_metadata_dict(row.get("chunk_metadata"))
            row["score"] = similarity
            # Rows arrive nearest first, so the first page of a chunk is its best.
            # ``score`` is later rescaled within this call; this keeps the cosine
            # similarity itself so callers can compare it across calls.
            row["page_similarity"] = similarity
            row["matched_page_nums"] = list(page_nums)
            groups[key] = row
            primaries.append(row)
            continue
        for page in page_nums:
            if page not in existing["matched_page_nums"]:
                existing["matched_page_nums"].append(page)
    return primaries


def _copy_matched_page_nums(target: dict[str, Any], source: Mapping[str, Any]) -> None:
    pages = coerce_page_nums(source.get("matched_page_nums"))
    if pages:
        target["matched_page_nums"] = pages


class VisualQueryEmbedding:
    """Resolve one vector lazily for the visual searches in this request."""

    def __init__(self, query: str) -> None:
        self._query: str = query
        self._vector: list[float] | None = None

    async def get(self) -> list[float]:
        if self._vector is None:
            try:
                self._vector = await asyncio.to_thread(
                    embed_query, self._query, usage_task="retrieval.query_embed",
                )
            except Exception as exc:
                raise RequiredQueryEmbeddingException(
                    internal_message="Required retrieval query embedding failed",
                    provider="query_embedding", original_exception=exc,
                ) from exc
        return self._vector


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
    pages: set[tuple[str, str, int]] = {
        (row.document_id, row.job_result_id, row.page_num) for row in rows
    }
    return len(pages) < top_k and rows[0].nearest_page_count >= count_nearest_pages(
        top_k
    )


async def _search_nearest_pages(
    db: AsyncSession,
    *,
    scope: _VisualDocumentScope,
    filters: VisualPageFilters,
    filter_params: Mapping[str, Any],
    query_vector: list[float],
    top_k: int,
    visible_pages_first: bool,
) -> Sequence[Any]:
    """Run the nearest-page search, repeating it over visible pages only when needed."""
    params: dict[str, Any] = {
        **scope.parameters,
        **filter_params,
        "query_embedding": HalfVector(query_vector).to_text(),
        "query_embedding_prefix": HalfVector(
            query_vector[:PAGE_EMBEDDING_PREFIX_DIMENSIONS]
        ).to_text(),
        "candidate_pages": count_candidate_pages(top_k),
        "nearest_pages": count_nearest_pages(top_k),
        "top_k": top_k,
    }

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
    section_targets: list[tuple[str, str | None]] | None = None,
    query_embedding: VisualQueryEmbedding | None = None,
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
    if not await _has_visual_embeddings(db, scope):
        return DiscoveryResult(status="discovery_done", payload={"fused_rows": []})

    await release_read_connection(db)
    embedding = query_embedding or VisualQueryEmbedding(normalized_query)
    query_vector: list[float] = await embedding.get()

    signal_clause, signal_params = _build_signal_clause(
        signal_paths or [], filter_mode
    )
    section_clause, section_params = _build_visual_section_subtree_clause(
        section_targets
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
        query_vector=query_vector,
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

    embedding = query_embedding or VisualQueryEmbedding(str(query or '').strip())
    pages_by_chunk: dict[tuple[str, str], tuple[str | None, list[int]]] = {}
    for document_id, section_path in targets:
        discovery = await visual_page_discovery(
            db,
            user_id=user_id,
            namespace=namespace,
            query=query,
            top_k=DEFAULT_TOP_K,
            document_scope=document_scope,
            revision_pins=revision_pins,
            section_targets=[(document_id, section_path)],
            query_embedding=embedding,
        )
        for vis_row in discovery.payload.get("fused_rows") or []:
            if not isinstance(vis_row, dict):
                continue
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
    section_targets: list[tuple[str, str | None]] | None = None,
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
            result = await visualSearch(visualDb)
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

    # Reciprocal rank fusion: each channel adds 1 / rank (rank counted from 1),
    # the lexical and visual channels weighted equally.
    rrf_scores: dict[tuple[str, str], float] = {}
    rows_by_key: dict[tuple[str, str], dict[str, Any]] = {}

    for rank, row in enumerate(lexical_rows):
        key = _stored_chunk_key(row)
        rows_by_key[key] = dict(row)
        rrf_scores[key] = rrf_scores.get(key, 0.0) + 1.0 / (rank + 1)

    for rank, row in enumerate(visual_rows):
        key = _stored_chunk_key(row)
        if key not in rows_by_key:
            rows_by_key[key] = dict(row)
        else:
            _copy_matched_page_nums(rows_by_key[key], row)
            if "page_similarity" in row:
                rows_by_key[key]["page_similarity"] = row["page_similarity"]
        rrf_scores[key] = rrf_scores.get(key, 0.0) + 1.0 / (rank + 1)

    ranked_keys = sorted(
        rrf_scores,
        key=lambda key: rrf_scores[key],
        reverse=True,
    )[:top_k]

    fused_rows: list[dict[str, Any]] = []
    for key in ranked_keys:
        merged = dict(rows_by_key[key])
        merged["score"] = rrf_scores[key]
        fused_rows.append(merged)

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
