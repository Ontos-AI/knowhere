"""Publication must give pending renewals time during both preparation stages."""

from unittest.mock import Mock, patch

import gevent
import pytest
from gevent.event import Event
from sqlalchemy.orm import Session

from shared.services.jobs.parse_checkpoint import lost_parse_ownership
from shared.services.jobs.parsing_error import ParsingOwnerError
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


def test_publication_stops_when_renewal_reports_lost_ownership() -> None:
    db = Mock(spec=Session)
    lost = Event()
    token = lost_parse_ownership.set(lost)
    try:
        gevent.spawn(lost.set)
        with pytest.raises(ParsingOwnerError):
            replace_document_revision_content(
                db,
                scope=DocumentPublicationScope("owner", "default", "doc", "result", "doc.pdf"),
                chunks=[{"path": "doc.pdf/Page 1", "type": "page", "content": "Page one"}],
                prepare_index=False,
            )
        db.flush.assert_not_called()
    finally:
        lost_parse_ownership.reset(token)
