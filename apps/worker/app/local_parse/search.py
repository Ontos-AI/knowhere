"""Read-only search over local parse result folders.

Uses the cloud's map-unit BM25 scorer (``score_persisted_corpus_many``) and
path-deduplicating ranker (``rank_candidates_by_path``) on each result's
``published/map_units.json`` and ``published/chunks.json``, without a database
or a long-lived process. When asked to, it also ranks the page images by the
vectors in ``published/page_vectors.json`` and fuses the two channels as the
cloud's ``hybrid_discovery`` does.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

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
from shared.services.retrieval.hydration.row_utils import coerce_page_nums
from shared.services.retrieval.search.path_ranking import rank_candidates_by_path
from shared.services.retrieval.search.rank_fusion import (
    aggregate_page_hits,
    fuse_by_reciprocal_rank,
)
from shared.services.retrieval.search.scoring import normalize_row_scores
from shared.services.retrieval.settings import (
    ASSET_CHUNK_TYPES,
    HOSTED_ASSET_CHUNK_TYPES,
    INTERNAL_RECALL_K_MULTIPLIER,
    normalize_chunk_type,
)
from shared.utils.text_utils import truncate_content_preview

from app.local_parse.result_files import (
    DOCUMENT_FILE,
    PAGE_VECTORS_FILE,
    PUBLISHED_DIR,
    PageVectorModel,
    load_published_chunks,
    read_json,
    read_page_vector_model,
    row_section_parts,
    write_json,
)
from app.local_parse.search_index import SEARCH_INDEX_FILE, load_search_index


# What became of the page-image channel: not run (not asked for, no embedding
# key, or no document with page vectors of this model), still running when the
# result was written, done, or failed.
VisualStatus = Literal["not_run", "pending", "done", "failed"]


def run_search(*, request: Path, out: Path) -> None:
    payload: dict[str, Any] = json.loads(request.read_text(encoding="utf-8"))
    query = str(payload.get("query") or "")
    limit = int(payload.get("limit") or 0)
    documents = [
        (str(entry["id"]), Path(str(entry["result"])))
        for entry in (payload.get("documents") or ())
    ]
    out.parent.mkdir(parents=True, exist_ok=True)

    def write(result: dict[str, Any]) -> None:
        # ``out`` is replaced in one step: the caller may stop this process
        # while the page-image channel runs, and then reads what is there.
        partial = out.with_name(f"{out.name}.partial")
        write_json(partial, result)
        os.replace(partial, out)

    write(
        search_local_documents(
            query=query,
            limit=limit,
            documents=documents,
            visual=bool(payload.get("visual")),
            keep_keyword_result=write,
        )
    )


def search_local_documents(
    *,
    query: str,
    limit: int,
    documents: Sequence[tuple[str, Path]],
    visual: bool = False,
    keep_keyword_result: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Score and rank hits across local result folders.

    Returns ``hits`` in rank order, ``unindexed`` ids (missing or outdated
    ``map_units.json``), ``unreadable`` ids (result folder missing or changed
    mid-read), ``visual``, what became of the page-image channel, and
    ``visual_other_model``, the ids whose page vectors another embedding model
    made. With ``visual``, the query is embedded and the page images are
    ranked too; ``keep_keyword_result`` then gets the keyword hits before the
    query is sent for embedding, which can take longer than the caller waits.
    """
    chunks = _PublishedChunks()
    readable: list[tuple[str, Path]] = []
    for doc_id, result_path in documents:
        if (result_path / PUBLISHED_DIR / DOCUMENT_FILE).is_file():
            readable.append((doc_id, result_path))
        else:
            chunks.unreadable.add(doc_id)
    internal_recall_k = limit * INTERNAL_RECALL_K_MULTIPLIER
    unindexed, lexical_rows = _lexical_rows(
        query=query, top_k=internal_recall_k, documents=readable, chunks=chunks
    )

    def result(
        rows: list[dict[str, Any]], status: VisualStatus, other_model: Sequence[str] = ()
    ) -> dict[str, Any]:
        return {
            "hits": _ranked_hits(rows, limit),
            "unindexed": unindexed,
            "unreadable": [doc_id for doc_id, _path in documents if doc_id in chunks.unreadable],
            "visual": status,
            "visual_other_model": list(other_model),
        }

    if not visual or not query.strip() or limit <= 0:
        return result(lexical_rows, "not_run")

    # Loading these reads the settings, which a keyword search does without.
    from shared.services.ai.embedding import embed_query
    from shared.services.retrieval.page_embedding_index import page_vectors_available

    if not page_vectors_available():
        return result(lexical_rows, "not_run")
    pages, other_model = _load_page_vectors(readable, chunks=chunks)
    if not pages:
        return result(lexical_rows, "not_run", other_model)
    if keep_keyword_result is not None:
        keep_keyword_result(result(lexical_rows, "pending", other_model))
    try:
        query_vector = embed_query(query.strip())
    except Exception as error:  # noqa: BLE001 - the keyword hits stand without the page images
        from loguru import logger

        logger.warning("Embedding the query of a local page-image search failed: {}", error)
        return result(lexical_rows, "failed", other_model)
    visual_rows = _visual_rows(query_vector=query_vector, top_k=internal_recall_k, pages=pages)

    if not visual_rows:
        rows = lexical_rows
    elif not lexical_rows:
        rows = visual_rows
    else:
        rows = fuse_by_reciprocal_rank(lexical_rows, visual_rows, internal_recall_k)
    return result(rows, "done", other_model)


def _ranked_hits(rows: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    if not rows:
        return []
    normalize_row_scores(
        rows,
        source_field="score",
        target_field="discovery_score",
        default=0.5,
    )
    hits: list[dict[str, Any]] = []
    for row in rank_candidates_by_path(rows, [], limit):
        metadata: Mapping[str, Any] = row.get("chunk_metadata") or {}
        pages = _read_pages(metadata)
        snippet = _build_snippet(row)
        # Hipo leaves the same results out of the cloud's: a title without text
        # gives the Agent nothing to read.
        if not snippet and not pages:
            continue
        hit: dict[str, Any] = {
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
        # The query's cosine similarity with the nearest page image of the
        # chunk; absent when only the keywords found it.
        if "page_similarity" in row:
            hit["page_similarity"] = row["page_similarity"]
        hits.append(hit)
    return hits


def _lexical_rows(
    *,
    query: str,
    top_k: int,
    documents: Sequence[tuple[str, Path]],
    chunks: _PublishedChunks,
) -> tuple[list[str], list[dict[str, Any]]]:
    """The ids without a current keyword index, and the chunk rows of the ``top_k`` best units."""
    unindexed: list[str] = []
    loaded_indexes: list[tuple[str, Path, dict[str, Any]]] = []

    for doc_id, result_path in documents:
        published = result_path / PUBLISHED_DIR
        if not (published / SEARCH_INDEX_FILE).is_file():
            unindexed.append(doc_id)
            continue
        try:
            index = load_search_index(published)
        except (OSError, ValueError, KeyError, TypeError):
            chunks.unreadable.add(doc_id)
            continue
        if index is None:
            unindexed.append(doc_id)
            continue
        loaded_indexes.append((doc_id, result_path, index))

    query_tokens = tokenize_query_for_ranker(query)
    if not query_tokens or top_k <= 0 or not loaded_indexes:
        return unindexed, []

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
        return unindexed, []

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
    ranked_unit_ids = sorted(
        (unit_id for unit_id, score in scores_by_unit.items() if score > 0.0),
        key=lambda unit_id: scores_by_unit[unit_id],
        reverse=True,
    )[:top_k]
    return unindexed, _hydrate_winning_units(
        ranked_unit_ids=ranked_unit_ids,
        rows_by_unit_id=rows_by_unit_id,
        scores_by_unit=scores_by_unit,
        chunks=chunks,
    )


class _PublishedChunks:
    """The chunk rows of each result folder by section path, read once, and the ids that could not be read."""

    def __init__(self) -> None:
        self.unreadable: set[str] = set()
        self._sections: dict[str, dict[str, list[dict[str, Any]]] | None] = {}

    def sections(self, doc_id: str, result_path: Path) -> dict[str, list[dict[str, Any]]] | None:
        if doc_id not in self._sections:
            self._sections[doc_id] = _load_doc_sections(result_path)
            if self._sections[doc_id] is None:
                self.unreadable.add(doc_id)
        return self._sections[doc_id]


def _chunk_row(doc_id: str, section_path: str, row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "document_id": doc_id,
        "chunk_id": str(row["chunk_id"]),
        "chunk_type": str(row["type"]),
        "content": str(row["content"] or ""),
        "section_path": section_path,
        "source_chunk_path": str(row["path"] or ""),
        "chunk_metadata": dict(row["metadata"]),
    }


def _hydrate_winning_units(
    *,
    ranked_unit_ids: Sequence[str],
    rows_by_unit_id: Mapping[str, Mapping[str, Any]],
    scores_by_unit: Mapping[str, float],
    chunks: _PublishedChunks,
) -> list[dict[str, Any]]:
    fused_rows: list[dict[str, Any]] = []
    for unit_id in ranked_unit_ids:
        unit_row = rows_by_unit_id[unit_id]
        doc_id = str(unit_row["document_id"])
        sections = chunks.sections(doc_id, unit_row["result_path"])
        if sections is None:
            continue
        section_path = str(unit_row["section_path"])
        score = float(scores_by_unit.get(unit_id, 0.0))
        for row in sections.get(section_path, ()):
            fused_rows.append({**_chunk_row(doc_id, section_path, row), "score": score})
    return fused_rows


@dataclass(frozen=True)
class _DocumentPages:
    """The page vectors of one document and, for each page, the page chunks that hold it."""

    vectors: Mapping[int, Sequence[float]]
    chunks_by_page: Mapping[int, list[dict[str, Any]]]


def _load_page_vectors(
    documents: Sequence[tuple[str, Path]], *, chunks: _PublishedChunks
) -> tuple[list[_DocumentPages], list[str]]:
    """The documents with page vectors of this process's embedding model, and the ids of another model's."""
    embedding_model = PageVectorModel.embedding()
    pages: list[_DocumentPages] = []
    other_model: list[str] = []
    for doc_id, result_path in documents:
        published = result_path / PUBLISHED_DIR
        try:
            vectors = {
                int(page): vector
                for page, vector in read_json(published / PAGE_VECTORS_FILE).items()
            }
            if not vectors:
                continue
            if read_page_vector_model(published) != embedding_model:
                other_model.append(doc_id)
                continue
            if any(len(vector) != embedding_model.dimensions for vector in vectors.values()):
                raise ValueError("a page vector has another length than its record")
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            chunks.unreadable.add(doc_id)
            continue
        sections = chunks.sections(doc_id, result_path)
        if sections is None:
            continue
        # A page is found through the page chunks that hold it, as the cloud's
        # ``scoped_chunk_pages`` reads them.
        page_chunks = sorted(
            (
                (int(row["order"]), str(row["chunk_id"]), section_path, row)
                for section_path, rows in sections.items()
                for row in rows
                if row["type"] == "page"
            ),
            key=lambda item: item[:2],
        )
        chunks_by_page: dict[int, list[dict[str, Any]]] = {}
        for _order, _chunk_id, section_path, row in page_chunks:
            raw_pages = row["metadata"].get("page_nums")
            for page in coerce_page_nums(raw_pages) if isinstance(raw_pages, list) else ():
                if page in vectors:
                    chunks_by_page.setdefault(page, []).append(
                        _chunk_row(doc_id, section_path, row)
                    )
        if chunks_by_page:
            pages.append(_DocumentPages(vectors=vectors, chunks_by_page=chunks_by_page))
    return pages, other_model


def _visual_rows(
    *, query_vector: Sequence[float], top_k: int, pages: Sequence[_DocumentPages]
) -> list[dict[str, Any]]:
    """The page chunks of the ``top_k`` pages nearest to the query, one row per chunk, nearest first.

    The cloud's ``visual_page_discovery`` over the vectors in files: the pages
    of every document are ranked together by cosine similarity, and each page
    gives the page chunks that hold it.
    """
    import numpy as np

    from app.services.page_memory.page_similarity import page_similarities

    nearest: list[tuple[float, int, int]] = []
    for document_index, document in enumerate(pages):
        document_pages = sorted(document.chunks_by_page)
        similarities = page_similarities(
            np.asarray([document.vectors[page] for page in document_pages], dtype=np.float32),
            query_vector,
        )
        nearest.extend(
            (float(similarity), page, document_index)
            for page, similarity in zip(document_pages, similarities, strict=True)
        )
    nearest.sort(key=lambda item: (-item[0], item[1], item[2]))
    return aggregate_page_hits(
        {**row, "page_num": page, "similarity": similarity}
        for similarity, page, document_index in nearest[:top_k]
        for row in pages[document_index].chunks_by_page[page]
    )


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
    if chunk_type in ASSET_CHUNK_TYPES:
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
