"""Page-image vector search over vectors embedded in the current job.

TOC profiling can run before a document is published, when its page vectors
exist only in memory. This search mirrors ``query_visual_candidate_pages``,
which reads the published vectors: the union of each keyword's nearest pages
by cosine distance, optionally within a page range.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

import numpy as np

from app.services.document_agent.manifest import VisualPageQuery
from shared.services.ai.embedding import embed_query
from shared.services.retrieval.page_embedding_index import (
    TOC_VISUAL_QUERY_USAGE_TASK,
    VISUAL_CANDIDATES_PER_KEYWORD,
)


def in_memory_visual_page_query(
    embeddings_by_page: Mapping[int, Sequence[float]],
) -> VisualPageQuery:
    """Search ``embeddings_by_page`` the way TOC tools search published vectors."""
    pages: list[int] = sorted(embeddings_by_page)
    matrix = np.asarray([embeddings_by_page[page] for page in pages], dtype=np.float32)
    norms = np.linalg.norm(matrix, axis=1)

    def query(
        queries: list[str],
        *,
        start_page: int | None = None,
        end_page: int | None = None,
    ) -> set[int]:
        in_range = [
            index
            for index, page in enumerate(pages)
            if (start_page is None or page >= start_page)
            and (end_page is None or page <= end_page)
        ]
        if not queries or not in_range:
            return set()
        found: set[int] = set()
        for text in queries:
            vector = np.asarray(
                embed_query(text, usage_task=TOC_VISUAL_QUERY_USAGE_TASK),
                dtype=np.float32,
            )
            similarity = (matrix[in_range] @ vector) / (
                norms[in_range] * np.linalg.norm(vector)
            )
            nearest = np.argsort(-similarity, kind="stable")[
                :VISUAL_CANDIDATES_PER_KEYWORD
            ]
            found.update(pages[in_range[int(index)]] for index in nearest)
        return found

    return query
