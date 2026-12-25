"""Page-image vector search over vectors embedded in the current job.

TOC profiling can run before a document is published, when its page vectors
exist only in memory, and an electronic PDF publishes no page vectors at all,
so title locating embeds the pages it asks about on demand and keeps them in a
working file for its next runs. Both searches mirror
``query_visual_candidate_pages``, which reads the published vectors: the
union of each keyword's nearest pages by cosine distance, optionally within a
page range.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

import numpy as np
from gevent.lock import BoundedSemaphore
from loguru import logger

from app.services.document_agent.manifest import VisualPageQuery
from shared.services.ai.embedding import (
    embed_query,
    resolve_embedding_dim,
    resolve_embedding_model,
)
from shared.services.retrieval.page_embedding_index import (
    TOC_VISUAL_QUERY_USAGE_TASK,
    VISUAL_CANDIDATES_PER_KEYWORD,
)


def _nearest_pages(
    pages: Sequence[int],
    matrix: np.ndarray,
    queries: list[str],
) -> set[int]:
    """Union over ``queries`` of the pages whose rows of ``matrix`` are nearest."""
    if not queries or not pages:
        return set()
    norms = np.linalg.norm(matrix, axis=1)
    found: set[int] = set()
    for text in queries:
        vector = np.asarray(
            embed_query(text, usage_task=TOC_VISUAL_QUERY_USAGE_TASK),
            dtype=np.float32,
        )
        similarity = (matrix @ vector) / (norms * np.linalg.norm(vector))
        nearest = np.argsort(-similarity, kind="stable")[:VISUAL_CANDIDATES_PER_KEYWORD]
        found.update(pages[int(index)] for index in nearest)
    return found


def _within(page: int, start_page: int | None, end_page: int | None) -> bool:
    return (start_page is None or page >= start_page) and (
        end_page is None or page <= end_page
    )


def in_memory_visual_page_query(
    embeddings_by_page: Mapping[int, Sequence[float]],
) -> VisualPageQuery:
    """Search ``embeddings_by_page`` the way TOC tools search published vectors."""
    pages: list[int] = sorted(embeddings_by_page)
    matrix = np.asarray([embeddings_by_page[page] for page in pages], dtype=np.float32)

    def query(
        queries: list[str],
        *,
        start_page: int | None = None,
        end_page: int | None = None,
    ) -> set[int]:
        in_range = [
            index
            for index, page in enumerate(pages)
            if _within(page, start_page, end_page)
        ]
        if not in_range:
            return set()
        return _nearest_pages([pages[index] for index in in_range], matrix[in_range], queries)

    return query


def _load_kept_vectors(path: Path) -> dict[int, np.ndarray]:
    """The page vectors kept in ``path``; none when another model made them.

    They only save embedding a page again, so a file that cannot be read is
    left out and its pages are embedded anew.
    """
    if not path.is_file():
        return {}
    try:
        with np.load(path, allow_pickle=False) as kept:
            model = str(kept["model"])
            pages = [int(page) for page in kept["pages"]]
            matrix = np.asarray(kept["vectors"], dtype=np.float32)
        if (
            model != resolve_embedding_model()
            or matrix.shape != (len(pages), resolve_embedding_dim())
        ):
            return {}
    except Exception as exc:  # noqa: BLE001 - a damaged file costs embeddings, not the search
        logger.warning("[page_memory] kept title page vectors cannot be read: {}", exc)
        return {}
    return dict(zip(pages, matrix, strict=True))


def _keep_vectors(path: Path, vectors: Mapping[int, np.ndarray]) -> None:
    pages = sorted(vectors)
    path.parent.mkdir(parents=True, exist_ok=True)
    np.savez(
        path,
        model=np.asarray(resolve_embedding_model()),
        pages=np.asarray(pages, dtype=np.int64),
        vectors=np.stack([vectors[page] for page in pages]),
    )


def on_demand_visual_page_query(
    *,
    image_pages: Sequence[int],
    load_image: Callable[[int], str],
    filename: str | None,
    vectors_path: Path,
) -> VisualPageQuery:
    """Search page images, embedding each asked-for page the first time it is asked.

    ``image_pages`` are the pages with a stored image; ``load_image`` returns
    a local path to one of them. ``vectors_path`` holds the vectors earlier
    runs embedded and gets the ones embedded here. One lock per document
    serializes the embedding batches, so concurrent searches embed a page once
    and never stack their embedding concurrency; ranking runs outside the lock. A page whose embedding failed after the provider's
    retries is not embedded again in this run and is left out of the ranking.
    """
    from app.services.page_memory.memory_service import embed_rendered_pages

    available: list[int] = sorted(set(image_pages))
    vectors: dict[int, np.ndarray] = _load_kept_vectors(vectors_path)
    tried: set[int] = set(vectors)
    embed_lock = BoundedSemaphore(1)

    def embed_missing(pages: list[int]) -> None:
        with embed_lock:
            missing = [page for page in pages if page not in tried]
            if not missing:
                return
            embedded = embed_rendered_pages(
                image_path_by_page={page: load_image(page) for page in missing},
                pages=missing,
                filename=filename,
            )
            vectors.update(
                (page, np.asarray(vector, dtype=np.float32))
                for page, vector in embedded.items()
            )
            tried.update(missing)
            if embedded:
                _keep_vectors(vectors_path, vectors)

    def query(
        queries: list[str],
        *,
        start_page: int | None = None,
        end_page: int | None = None,
    ) -> set[int]:
        in_range = [page for page in available if _within(page, start_page, end_page)]
        if not queries or not in_range:
            return set()
        embed_missing(in_range)
        ranked = [page for page in in_range if page in vectors]
        if not ranked:
            return set()
        return _nearest_pages(
            ranked, np.stack([vectors[page] for page in ranked]), queries
        )

    return query
