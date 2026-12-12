"""Publication must give pending renewals time during both preparation stages."""

from unittest.mock import Mock, patch

import gevent
from sqlalchemy.orm import Session

from shared.services.retrieval.publication_content import replace_document_revision_content
from shared.services.retrieval.publication_models import DocumentPublicationScope


def test_publication_runs_renewals_before_each_persistence_step() -> None:
    scope = DocumentPublicationScope("owner", "default", "doc", "result", "doc.pdf")
    db = Mock(spec=Session)
    events: list[str] = []

    def persist_sections() -> None:
        events.append("persist sections")
        gevent.spawn(events.append, "renew during chunks")

    db.flush.side_effect = persist_sections
    gevent.spawn(events.append, "renew during sections")
    with patch(
        "shared.services.retrieval.publication_chunk_copy.insert_chunks_with_copy"
    ) as insert:
        insert.side_effect = lambda *_: events.append("persist chunks")
        replace_document_revision_content(
            db,
            scope=scope,
            chunks=[
                {
                    "path": f"doc.pdf/Page {page}",
                    "type": "page",
                    "content": f"Searchable text on page {page}",
                    "metadata": {"page_nums": [page]},
                }
                for page in range(1, 129)
            ],
            prepare_index=False,
        )

    assert events == [
        "renew during sections",
        "persist sections",
        "renew during chunks",
        "persist chunks",
    ]
