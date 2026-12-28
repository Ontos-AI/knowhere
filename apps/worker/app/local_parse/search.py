"""Read-only keyword search over local parse result folders.

Uses the cloud's map-unit BM25 scorer (``score_persisted_corpus_many``) and
path-deduplicating ranker (``rank_candidates_by_path``) on each result's
``published/map_units.json`` and ``published/chunks.json``, without a database
or a long-lived process.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from shared.services.chunks.page_lines import strip_page_markers
from shared.services.retrieval.scoring.knowhere_hybrid import (
    PersistedScoreCorpus,
    PersistedScoreUnit,
    score_persisted_corpus_many,
    tokenize_query_for_ranker,
)
from shared.services.retrieval.scoring.knowhere_provider import (
    UnitRow,
    asset_display_text,
    is_root_section_path,
)
from shared.services.retrieval.scoring.persisted_score_load import (
    build_channel_bm25_stats,
    combine_average_idf,
)
from shared.services.retrieval.search.path_ranking import rank_candidates_by_path
from shared.services.retrieval.search.scoring import normalize_row_scores
from shared.services.retrieval.settings import (
    HOSTED_ASSET_CHUNK_TYPES,
    INTERNAL_RECALL_K_MULTIPLIER,
    normalize_chunk_type,
)
from shared.utils.text_utils import truncate_content_preview

from app.local_parse.result_files import (
    DOCUMENT_FILE,
    PUBLISHED_DIR,
    load_published_chunks,
    row_section_parts,
    write_json,
)
from app.local_parse.search_index import SEARCH_INDEX_FILE, load_search_index

_ASSET_CHUNK_TYPES = frozenset(("image", "table"))


def run_search(*, request: Path, out: Path) -> None:
    payload: dict[str, Any] = json.loads(request.read_text(encoding="utf-8"))
    query = str(payload.get("query") or "")
    limit = int(payload.get("limit") or 0)
    documents = [
        (str(entry["id"]), Path(str(entry["result"])))
        for entry in (payload.get("documents") or ())
    ]
    result = search_local_documents(query=query, limit=limit, documents=documents)
    out.parent.mkdir(parents=True, exist_ok=True)
    write_json(out, result)


def search_local_documents(
    *,
    query: str,
    limit: int,
    documents: Sequence[tuple[str, Path]],
) -> dict[str, Any]:
    """Score and rank hits across local result folders.

    Returns ``hits`` in rank order, ``unindexed`` ids (missing or outdated
    ``map_units.json``), and ``unreadable`` ids (result folder missing or
    changed mid-read).
    """
    unindexed: list[str] = []
    unreadable: list[str] = []
    loaded_indexes: list[tuple[str, Path, dict[str, Any]]] = []

    for doc_id, result_path in documents:
        published = result_path / PUBLISHED_DIR
        if not (published / DOCUMENT_FILE).is_file():
            unreadable.append(doc_id)
            continue
        if not (published / SEARCH_INDEX_FILE).is_file():
            unindexed.append(doc_id)
            continue
        try:
            index = load_search_index(published)
        except (OSError, ValueError, KeyError, TypeError):
            unreadable.append(doc_id)
            continue
        if index is None:
            unindexed.append(doc_id)
            continue
        loaded_indexes.append((doc_id, result_path, index))

    query_tokens = tokenize_query_for_ranker(query)
    if not query_tokens or limit <= 0 or not loaded_indexes:
        return {"hits": [], "unindexed": unindexed, "unreadable": unreadable}

    query_token_set = set(query_tokens)
    unit_rows: list[dict[str, Any]] = []
    frequencies: dict[tuple[str, str], dict[str, int]] = {}
    path_idf_parts: list[tuple[float, int]] = []
    content_idf_parts: list[tuple[float, int]] = []
    path_doc_count = 0
    path_total_length = 0
    content_doc_count = 0
    content_total_length = 0

    for doc_index, (doc_id, result_path, index) in enumerate(loaded_indexes):
        unit_count = int(index["unit_count"])
        path_summary = index["path"]
        content_summary = index["content"]
        path_idf_parts.append((float(path_summary["average_idf"]), unit_count))
        content_idf_parts.append((float(content_summary["average_idf"]), unit_count))
        path_doc_count += int(path_summary["document_count"])
        path_total_length += int(path_summary["total_length"])
        content_doc_count += int(content_summary["document_count"])
        content_total_length += int(content_summary["total_length"])

        for unit_index, unit in enumerate(index["units"]):
            map_unit_id = f"{doc_index}:{unit_index}"
            raw_path_freqs: Mapping[str, Any] = unit["path_frequencies"]
            raw_content_freqs: Mapping[str, Any] = unit["content_frequencies"]
            path_len = sum(int(count) for count in raw_path_freqs.values())
            content_len = sum(int(count) for count in raw_content_freqs.values())
            unit_rows.append(
                {
                    "map_unit_id": map_unit_id,
                    "document_id": doc_id,
                    "result_path": result_path,
                    "section_path": str(unit["section_path"]),
                    "path_token_count": path_len,
                    "content_token_count": content_len,
                }
            )
            matched_path = {
                token: int(raw_path_freqs[token])
                for token in query_token_set
                if token in raw_path_freqs
            }
            if matched_path:
                frequencies[(map_unit_id, "path")] = matched_path
            matched_content = {
                token: int(raw_content_freqs[token])
                for token in query_token_set
                if token in raw_content_freqs
            }
            if matched_content:
                frequencies[(map_unit_id, "content")] = matched_content

    if not unit_rows:
        return {"hits": [], "unindexed": unindexed, "unreadable": unreadable}

    path_stats = build_channel_bm25_stats(
        unit_rows=unit_rows,
        map_unit_id_field="map_unit_id",
        length_field="path_token_count",
        channel="path",
        query_tokens=query_tokens,
        frequencies=frequencies,
        average_idf=combine_average_idf(path_idf_parts),
        document_count_override=path_doc_count,
        total_length_override=path_total_length,
    )
    content_stats = build_channel_bm25_stats(
        unit_rows=unit_rows,
        map_unit_id_field="map_unit_id",
        length_field="content_token_count",
        channel="content",
        query_tokens=query_tokens,
        frequencies=frequencies,
        average_idf=combine_average_idf(content_idf_parts),
        document_count_override=content_doc_count,
        total_length_override=content_total_length,
    )
    corpus = PersistedScoreCorpus(
        units=[
            PersistedScoreUnit(
                unit_id=row["map_unit_id"],
                path_length=int(row["path_token_count"]),
                content_length=int(row["content_token_count"]),
                path_frequencies=frequencies.get((row["map_unit_id"], "path"), {}),
                content_frequencies=frequencies.get((row["map_unit_id"], "content"), {}),
            )
            for row in unit_rows
        ],
        path_stats=path_stats,
        content_stats=content_stats,
    )
    scores_by_unit = score_persisted_corpus_many(corpus, [query]).get(query, {})

    rows_by_unit_id = {row["map_unit_id"]: row for row in unit_rows}
    internal_recall_k = limit * INTERNAL_RECALL_K_MULTIPLIER
    ranked_unit_ids = sorted(
        (unit_id for unit_id, score in scores_by_unit.items() if score > 0.0),
        key=lambda unit_id: scores_by_unit[unit_id],
        reverse=True,
    )[:internal_recall_k]
    if not ranked_unit_ids:
        return {"hits": [], "unindexed": unindexed, "unreadable": unreadable}

    fused_rows = _hydrate_winning_units(
        ranked_unit_ids=ranked_unit_ids,
        rows_by_unit_id=rows_by_unit_id,
        scores_by_unit=scores_by_unit,
        unreadable=unreadable,
    )
    if not fused_rows:
        return {"hits": [], "unindexed": unindexed, "unreadable": unreadable}

    normalize_row_scores(
        fused_rows,
        source_field="score",
        target_field="discovery_score",
        default=0.5,
    )
    ranked_rows = rank_candidates_by_path(fused_rows, [], limit)

    hits: list[dict[str, Any]] = []
    for row in ranked_rows:
        metadata: Mapping[str, Any] = row.get("chunk_metadata") or {}
        pages = _read_pages(metadata)
        snippet = _build_snippet(row)
        if not snippet and not pages:
            continue
        hits.append(
            {
                "id": str(row["document_id"]),
                "rank": len(hits) + 1,
                "section_path": str(row.get("section_path") or ""),
                "source_chunk_path": str(row.get("source_chunk_path") or ""),
                "page": pages[0] if pages else None,
                "pages": pages,
                "chunk_id": str(row.get("chunk_id") or ""),
                "chunk_type": str(row.get("chunk_type") or ""),
                "snippet": snippet,
            }
        )
    return {"hits": hits, "unindexed": unindexed, "unreadable": unreadable}


def _hydrate_winning_units(
    *,
    ranked_unit_ids: Sequence[str],
    rows_by_unit_id: Mapping[str, Mapping[str, Any]],
    scores_by_unit: Mapping[str, float],
    unreadable: list[str],
) -> list[dict[str, Any]]:
    chunks_by_doc_section: dict[str, dict[str, list[dict[str, Any]]] | None] = {}
    fused_rows: list[dict[str, Any]] = []
    unreadable_set = set(unreadable)

    for unit_id in ranked_unit_ids:
        unit_row = rows_by_unit_id[unit_id]
        doc_id = str(unit_row["document_id"])
        if doc_id not in chunks_by_doc_section:
            chunks_by_doc_section[doc_id] = _load_doc_sections(unit_row["result_path"])
            if chunks_by_doc_section[doc_id] is None and doc_id not in unreadable_set:
                unreadable.append(doc_id)
                unreadable_set.add(doc_id)
        sections = chunks_by_doc_section[doc_id]
        if sections is None:
            continue
        section_path = str(unit_row["section_path"])
        score = float(scores_by_unit.get(unit_id, 0.0))
        for row in sections.get(section_path, ()):
            fused_rows.append(
                {
                    "document_id": doc_id,
                    "chunk_id": str(row["chunk_id"]),
                    "chunk_type": str(row["type"]),
                    "content": str(row["content"] or ""),
                    "section_path": section_path,
                    "source_chunk_path": str(row["path"] or ""),
                    "chunk_metadata": dict(row["metadata"]),
                    "score": score,
                }
            )
    return fused_rows


def _load_doc_sections(result_path: Path) -> dict[str, list[dict[str, Any]]] | None:
    try:
        source_file_name, rows = load_published_chunks(result_path)
    except (OSError, ValueError, KeyError, TypeError):
        return None
    rows.sort(key=lambda row: (int(row["order"]), str(row["chunk_id"])))
    by_section: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        section_path = " / ".join(row_section_parts(row, source_file_name))
        if is_root_section_path(section_path) and (
            normalize_chunk_type(row.get("type")) in HOSTED_ASSET_CHUNK_TYPES
        ):
            continue
        by_section.setdefault(section_path, []).append(row)
    return by_section


def _build_snippet(row: Mapping[str, Any]) -> str:
    chunk_type = normalize_chunk_type(row.get("chunk_type"))
    content = str(row.get("content") or "")
    metadata = dict(row.get("chunk_metadata") or {})
    if chunk_type in _ASSET_CHUNK_TYPES:
        text = asset_display_text(
            UnitRow(
                chunk_id=str(row.get("chunk_id") or ""),
                section_id=None,
                chunk_type=chunk_type,
                content=content,
                sort_order=0,
                source_chunk_path=str(row.get("source_chunk_path") or ""),
                file_path=str(metadata.get("file_path") or ""),
                metadata=metadata,
            )
        )
    else:
        text = strip_page_markers(content)
    return truncate_content_preview(text).strip()


def _read_pages(metadata: Mapping[str, Any]) -> list[int]:
    pages: list[int] = []
    seen: set[int] = set()
    raw_list = metadata.get("page_nums")
    if isinstance(raw_list, list):
        for value in raw_list:
            if isinstance(value, int) and not isinstance(value, bool) and value > 0 and value not in seen:
                seen.add(value)
                pages.append(value)
    if not pages:
        single = metadata.get("page_num")
        if isinstance(single, int) and not isinstance(single, bool) and single > 0:
            pages.append(single)
    return pages
