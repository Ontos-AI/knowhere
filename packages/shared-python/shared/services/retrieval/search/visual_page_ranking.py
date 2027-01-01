"""Nearest-page SQL for the visual channel.

Full page vectors are large and stored out of line, so a search ranks its scope
by the short in-row prefix and reads full vectors only for the best candidates.
The final order always comes from the full vectors.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from shared.models.database.document import PAGE_EMBEDDING_PREFIX_DIMENSIONS

__all__ = [
    "VisualPageFilters",
    "build_section_page_search_sql",
    "build_visual_page_search_sql",
    "count_candidate_pages",
    "count_nearest_pages",
]

# On production vectors (scopes of 1,720 to 39,843 pages) the 200 nearest
# prefixes held every exact top-5 page and at least 99.8% of the top 20; the
# deepest top-20 page ranked 399th.
_MIN_CANDIDATE_PAGES: int = 200
_CANDIDATE_PAGES_PER_RESULT: int = 20
# Spare pages for the few whose chunk is not visible to this read.
_NEAREST_PAGES_PER_RESULT: int = 2


def count_candidate_pages(top_k: int) -> int:
    """Pages kept by the prefix ranking and re-ranked by their full vectors."""
    return max(_MIN_CANDIDATE_PAGES, top_k * _CANDIDATE_PAGES_PER_RESULT)


def count_nearest_pages(top_k: int) -> int:
    """Re-ranked pages whose chunks are checked for visibility."""
    return top_k * _NEAREST_PAGES_PER_RESULT


@dataclass(frozen=True)
class VisualPageFilters:
    """SQL fragments of one search. Chunk filters use ``dc``, vector filters ``dpe``."""

    document_clause: str
    chunk_revision_clause: str
    vector_revision_clause: str
    section_clauses: str
    attempt_join: str
    attempt_clause: str
    attempt_columns: str
    visual_build: str
    chunk_key: str


def _build_scoped_chunk_pages(filters: VisualPageFilters, *, only_nearest: bool) -> str:
    """Visible (chunk, page) pairs.

    ``chunk_metadata`` is large json, so ``page_nums`` is extracted once per
    chunk behind an OFFSET 0 fence; otherwise the planner inlines it and parses
    the document twice.
    """
    # Join once per revision. A join per hit can parse the same large JSON
    # chapter once for every matched page. Keep the full visible-first fallback.
    nearest_join: str = (
        """JOIN (
                SELECT document_id, job_result_id, array_agg(page_num) AS pages
                FROM nearest_pages
                GROUP BY document_id, job_result_id
            ) matched
                ON matched.document_id = dc.document_id
                AND matched.job_result_id = dc.job_result_id"""
        if only_nearest
        else ""
    )
    page_clause: str = (
        "AND CASE WHEN p.val ~ '^[0-9]+$' THEN CAST(p.val AS integer) END = ANY(matched.pages)"
        if only_nearest
        else "AND p.val ~ '^[0-9]+$'"
    )
    return f"""
        scoped_chunk_pages AS MATERIALIZED (
            SELECT
                dc.id AS row_id,
                {filters.chunk_key} AS chunk_key,
                dc.sort_order,
                dc.document_id,
                dc.job_result_id,
                CAST(p.val AS integer) AS page_num
            FROM documents d
            JOIN document_chunks dc
                ON dc.document_id = d.document_id
                AND dc.chunk_type = 'page'
            {filters.attempt_join}
            LEFT JOIN document_sections ds
                ON ds.section_id = dc.section_id
            {nearest_join}
            CROSS JOIN LATERAL (
                SELECT dc.chunk_metadata -> 'page_nums' AS page_nums
                OFFSET 0
            ) pn
            CROSS JOIN LATERAL json_array_elements_text(
                CASE
                    WHEN json_typeof(pn.page_nums) = 'array'
                    THEN pn.page_nums
                    ELSE '[]'::json
                END
            ) AS p(val)
            WHERE d.user_id = :user_id
                AND d.namespace = :namespace
                AND d.status = 'active'
                {filters.chunk_revision_clause}
                {filters.attempt_clause}
                {filters.document_clause}
                {filters.section_clauses}
                {page_clause}
        )"""


def _prefix_ranking() -> str:
    dimensions: int = PAGE_EMBEDDING_PREFIX_DIMENSIONS
    return f"""
            ORDER BY
                COALESCE(
                    dpe.embedding_prefix,
                    CAST(subvector(dpe.embedding, 1, {dimensions}) AS halfvec({dimensions}))
                ) <=> CAST(:query_embedding_prefix AS halfvec({dimensions})) ASC,
                dpe.page_num ASC
            LIMIT :candidate_pages"""


def _build_candidate_pages(
    filters: VisualPageFilters, *, visible_pages_only: bool
) -> str:
    visible_clause: str = (
        """AND EXISTS (
                    SELECT 1
                    FROM scoped_chunk_pages scp
                    WHERE scp.document_id = dpe.document_id
                        AND scp.job_result_id = dpe.job_result_id
                        AND scp.page_num = dpe.page_num
                )"""
        if visible_pages_only
        else ""
    )
    return f"""
        candidate_pages AS MATERIALIZED (
            SELECT dpe.id
            FROM documents d
            JOIN document_page_embeddings dpe
                ON dpe.document_id = d.document_id
            WHERE d.user_id = :user_id
                AND d.namespace = :namespace
                AND d.status = 'active'
                {filters.vector_revision_clause}
                {filters.document_clause}
                {visible_clause}
            {_prefix_ranking()}
        )"""


_NEAREST_PAGES: str = """
        nearest_pages AS MATERIALIZED (
            SELECT
                dpe.document_id,
                dpe.job_result_id,
                dpe.page_num,
                (dpe.embedding <=> CAST(:query_embedding AS halfvec)) AS distance
            FROM candidate_pages cp
            JOIN document_page_embeddings dpe
                ON dpe.id = cp.id
            ORDER BY distance ASC,
                     dpe.page_num ASC
            LIMIT :nearest_pages
        )"""

_TOP_PAGES: str = """
        top_pages AS MATERIALIZED (
            SELECT
                np.document_id,
                np.job_result_id,
                np.page_num,
                np.distance
            FROM nearest_pages np
            WHERE EXISTS (
                SELECT 1
                FROM scoped_chunk_pages scp
                WHERE scp.document_id = np.document_id
                    AND scp.job_result_id = np.job_result_id
                    AND scp.page_num = np.page_num
            )
            ORDER BY np.distance ASC,
                     np.page_num ASC
            LIMIT :top_k
        )"""


def build_section_page_search_sql(filters: VisualPageFilters) -> str:
    """Rank each section independently, looking up only its visible page keys.

    A page can belong to multiple chunks. Rank it once per target, then return
    all its chunks in the same order as separate searches. The caller already
    has their content, so only the identities and page matches travel back.
    """
    section_filters: VisualPageFilters = replace(filters, section_clauses="""
        AND dc.document_id = target.document_id
        AND (ds.section_path = target.section_path
             OR ds.section_path LIKE target.section_path || ' / %')
    """)
    return f"""
        SELECT target.position, hit.*
        FROM unnest(
            CAST(:section_documents AS varchar[]), CAST(:section_paths AS text[])
        ) WITH ORDINALITY AS target(document_id, section_path, position)
        CROSS JOIN LATERAL (
            WITH {_build_scoped_chunk_pages(section_filters, only_nearest=False)},
            candidate_pages AS MATERIALIZED (
                SELECT dpe.id
                FROM (
                    SELECT DISTINCT document_id, job_result_id, page_num
                    FROM scoped_chunk_pages
                ) visible
                JOIN document_page_embeddings dpe
                    ON dpe.document_id = visible.document_id
                    AND dpe.job_result_id = visible.job_result_id
                    AND dpe.page_num = visible.page_num
                {_prefix_ranking()}
            ),
            {_NEAREST_PAGES},
            {_TOP_PAGES}
            SELECT tp.page_num, tp.distance, 1.0 - tp.distance AS similarity,
                   {filters.attempt_columns}
                   dc.document_id, dc.chunk_id, dc.sort_order,
                   {filters.visual_build} AS visual_build_id
            FROM top_pages tp
            JOIN scoped_chunk_pages scp USING (document_id, job_result_id, page_num)
            JOIN document_chunks dc ON dc.id = scp.row_id
            JOIN documents d ON d.document_id = dc.document_id
        ) hit
        ORDER BY target.position, hit.distance, hit.page_num, hit.sort_order, hit.chunk_id
    """


def build_visual_page_search_sql(
    filters: VisualPageFilters, *, visible_pages_first: bool
) -> str:
    """Fetch each visible chunk once, with its matched pages in ranking order.

    ``visible_pages_first`` reads every chunk's page list in scope before
    ranking. Section filters need it, because only chunks know their section.
    Without it, whole documents are ranked and chunk visibility is checked only
    for the nearest pages, so hidden pages can leave fewer than ``top_k``.
    ``nearest_page_count`` tells the caller whether more pages existed.
    """
    scoped_chunk_pages: str = _build_scoped_chunk_pages(
        filters, only_nearest=not visible_pages_first
    )
    candidate_pages: str = _build_candidate_pages(
        filters, visible_pages_only=visible_pages_first
    )
    steps: tuple[str, ...] = (
        (scoped_chunk_pages, candidate_pages, _NEAREST_PAGES, _TOP_PAGES)
        if visible_pages_first
        else (candidate_pages, _NEAREST_PAGES, scoped_chunk_pages, _TOP_PAGES)
    )
    # Group only narrow keys after the page limit. A multi-page chunk can carry
    # megabytes of text and metadata. Keep its first row in the original hit order.
    return f"""
        WITH {",".join(steps)},
        matched_chunks AS MATERIALIZED (
            SELECT
                (array_agg(scp.row_id ORDER BY tp.distance, tp.page_num, scp.sort_order))[1] AS row_id,
                array_agg(tp.page_num ORDER BY tp.distance, tp.page_num) AS matched_page_nums,
                min(tp.distance) AS distance
            FROM top_pages tp
            JOIN scoped_chunk_pages scp USING (document_id, job_result_id, page_num)
            GROUP BY scp.document_id, scp.chunk_key
        )
        SELECT
            mc.matched_page_nums,
            1.0 - mc.distance AS similarity,
            (SELECT count(*) FROM nearest_pages) AS nearest_page_count,
            {filters.attempt_columns}
            dc.chunk_id,
            dc.document_id,
            dc.section_id,
            dc.chunk_type,
            dc.content,
            dc.source_chunk_path,
            dc.file_path,
            dc.chunk_metadata,
            dc.job_result_id,
            dc.sort_order,
            {filters.visual_build} AS visual_build_id,
            ds.section_path,
            d.source_file_name,
            jr.job_id,
            jr.document_metadata ->> 'result_raw_prefix' AS result_raw_prefix
        FROM matched_chunks mc
        JOIN document_chunks dc
            ON dc.id = mc.row_id
        JOIN documents d
            ON d.document_id = dc.document_id
        {filters.attempt_join}
        LEFT JOIN document_sections ds
            ON ds.section_id = dc.section_id
        LEFT JOIN job_results jr
            ON jr.id = dc.job_result_id
        ORDER BY mc.distance ASC,
                 mc.matched_page_nums[1] ASC,
                 dc.sort_order ASC,
                 dc.chunk_id ASC
    """
