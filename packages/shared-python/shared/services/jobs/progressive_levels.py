"""Derive the level record of a progressive revision from its stages and scopes."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal, NamedTuple

from sqlalchemy import select
from sqlalchemy.orm import Session

from shared.models.database.document import (
    SCOPE_KIND_SHEET_GROUP,
    DocumentScopeEnrichment,
)
from shared.models.database.job_result import JobResult
from shared.models.schemas.progressive_ingestion import (
    FineLevel,
    ProgressiveIngestionState,
    ProgressiveLevels,
)
from shared.services.jobs.progressive_ingestion import (
    read_progressive_state,
    write_progressive_state,
)
from shared.services.jobs.progressive_stages import WHOLE_FILE_FINAL_PARSE_TRACKS

_REFINED_SCOPE_STATE = "refined"


def refresh_progressive_levels(
    db: Session, *, job_result: JobResult, parse_track: str
) -> None:
    """Rewrite ``progressive.levels`` from the current stages and scope rows.

    Call it with the revision row locked, after the stage or scope change that
    moves a level is written in the same transaction.
    """
    state: ProgressiveIngestionState | None = read_progressive_state(
        job_result.document_metadata
    )
    if state is None:
        return
    state.levels = _derive_levels(db, state=state, job_result_id=job_result.id, parse_track=parse_track)
    job_result.document_metadata = write_progressive_state(
        job_result.document_metadata, state
    )


class ScopeLevelRow(NamedTuple):
    """The fields of one scope that its revision's levels depend on.

    As the scope table's check constraint requires, a sheet group has sheet
    names and no pages, and every other scope has pages and no sheet names.
    """

    scope_kind: str
    state: str
    page_start: int | None
    page_end: int | None
    sheet_names: Sequence[str] | None


def _derive_levels(
    db: Session,
    *,
    state: ProgressiveIngestionState,
    job_result_id: str,
    parse_track: str,
) -> ProgressiveLevels:
    if parse_track in WHOLE_FILE_FINAL_PARSE_TRACKS:
        return derive_progressive_levels(state=state, scopes=[], parse_track=parse_track)
    scopes = db.execute(
        select(
            DocumentScopeEnrichment.scope_kind,
            DocumentScopeEnrichment.state,
            DocumentScopeEnrichment.page_start,
            DocumentScopeEnrichment.page_end,
            DocumentScopeEnrichment.sheet_names,
        ).where(DocumentScopeEnrichment.job_result_id == job_result_id)
    ).all()
    return derive_progressive_levels(
        state=state,
        scopes=[ScopeLevelRow(*row) for row in scopes],
        parse_track=parse_track,
    )


def derive_progressive_levels(
    *,
    state: ProgressiveIngestionState,
    scopes: Sequence[ScopeLevelRow],
    parse_track: str,
) -> ProgressiveLevels:
    """The levels of a revision from its stages and scopes, wherever they are kept."""
    if parse_track in WHOLE_FILE_FINAL_PARSE_TRACKS:
        refined: bool = state.stages.get("finalization", {}).get("status") == "complete"
        return ProgressiveLevels(
            vector="not_applicable",
            coarse="not_applicable",
            fine=FineLevel(refined_units=int(refined), total_units=1, unit="file"),
            complete=refined,
        )
    if parse_track == "sheet":
        all_sheets: set[str] = set()
        refined_sheets: set[str] = set()
        for scope_kind, scope_state, _start, _end, sheet_names in scopes:
            if scope_kind != SCOPE_KIND_SHEET_GROUP:
                continue
            assert sheet_names is not None
            all_sheets.update(sheet_names)
            if scope_state == _REFINED_SCOPE_STATE:
                refined_sheets.update(sheet_names)
        return ProgressiveLevels(
            vector="not_applicable",
            coarse="ready",
            fine=FineLevel(
                refined_units=len(refined_sheets),
                total_units=len(all_sheets),
                unit="sheet",
            ),
            complete=refined_sheets == all_sheets,
        )
    # page_memory: Fine counts the pages inside chapter ranges.
    all_pages: set[int] = set()
    refined_pages: set[int] = set()
    for scope_kind, scope_state, page_start, page_end, _sheets in scopes:
        if scope_kind == SCOPE_KIND_SHEET_GROUP:
            continue
        assert page_start is not None and page_end is not None
        pages = range(page_start, page_end + 1)
        all_pages.update(pages)
        if scope_state == _REFINED_SCOPE_STATE:
            refined_pages.update(pages)
    # Chapters located on request: Coarse is ready only once no title waits
    # for a page, which is also when the scopes cover the whole document.
    structure = state.stages.get("structure", {})
    coarse: Literal["ready", "pending", "not_applicable"] = (
        "pending"
        if structure.get("status") != "complete"
        else "not_applicable"
        if structure.get("unlocated_titles")
        else "ready"
    )
    vector: Literal["ready", "pending", "not_applicable"] = (
        "not_applicable"
        if state.page_vectors == "on_demand"
        else "ready"
        if state.stages.get("vector_repair", {}).get("status") == "complete"
        else "pending"
    )
    return ProgressiveLevels(
        vector=vector,
        coarse=coarse,
        fine=FineLevel(
            refined_units=len(refined_pages),
            total_units=len(all_pages),
            unit="page",
        ),
        complete=coarse == "ready" and refined_pages == all_pages,
    )
