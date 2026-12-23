"""The page rows a page-range Fine unit replaces.

A document located on request keeps one row per page until a chapter is
refined. A unit's refined rows then replace the page rows of the pages it
owns (``scope_owned_pages``): a page two chapters share belongs to the
earlier one. The refinement names those pages once; they are recorded with
the revision when its body is stored, so every publication path and a
recovered publication read the same answer.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from sqlalchemy import ColumnElement, and_, func, select
from sqlalchemy.orm import Session

from shared.models.database.document import DocumentChunk
from shared.models.database.job_result import JobResult

UNIT_TEXT_PAGES_KEY = "page_memory_unit_text_pages"
TEXT_ENRICHMENT_STATE = "text"


def unit_text_pages(db: Session, *, job_result_id: str, scope_id: str) -> frozenset[int]:
    """The pages whose page rows the unit ``scope_id`` replaces; none for a unit that recorded none."""
    recorded: object = db.scalar(
        select(JobResult.document_metadata[UNIT_TEXT_PAGES_KEY][scope_id]).where(
            JobResult.id == job_result_id
        )
    )
    return frozenset(recorded) if isinstance(recorded, list) else frozenset()


def with_unit_text_pages(
    metadata: Mapping[str, object] | None, *, scope_id: str, pages: frozenset[int]
) -> dict[str, object]:
    """``metadata`` recording ``pages`` as the page rows the unit ``scope_id`` replaces."""
    current: dict[str, object] = dict(metadata or {})
    recorded: object = current.get(UNIT_TEXT_PAGES_KEY)
    return {
        **current,
        UNIT_TEXT_PAGES_KEY: {
            **(recorded if isinstance(recorded, dict) else {}),
            scope_id: sorted(pages),
        },
    }


def is_text_page_row(chunk: type[Any] = DocumentChunk) -> ColumnElement[bool]:
    """A page row of the text baseline, which holds one page and is its own scope.

    ``chunk`` is the chunk model of the document's corpus storage.
    """
    return and_(
        chunk.chunk_type == "page",
        func.coalesce(chunk.chunk_metadata["enrichment_state"].as_string(), "")
        == TEXT_ENRICHMENT_STATE,
    )


def text_page_rows_of(
    pages: frozenset[int], chunk: type[Any] = DocumentChunk
) -> ColumnElement[bool]:
    """The text baseline's page rows of ``pages``."""
    return and_(
        is_text_page_row(chunk),
        chunk.chunk_metadata["page_nums"][0].as_integer().in_(sorted(pages)),
    )
