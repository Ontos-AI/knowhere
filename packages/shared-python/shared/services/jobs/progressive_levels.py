"""Derive the level record of a progressive revision from its stages and scopes."""

from __future__ import annotations

from typing import Literal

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


def _derive_levels(
    db: Session,
    *,
    state: ProgressiveIngestionState,
    job_result_id: str,
    parse_track: str,
) -> ProgressiveLevels:
    if parse_track in WHOLE_FILE_FINAL_PARSE_TRACKS:
        refined: bool = state.stages.get("finalization", {}).get("status") == "complete"
        return ProgressiveLevels(
            vector="not_applicable",
            coarse="not_applicable",
            fine=FineLevel(refined_units=int(refined), total_units=1, unit="file"),
            complete=refined,
        )
    scopes = db.execute(
        select(
            DocumentScopeEnrichment.scope_kind,
            DocumentScopeEnrichment.state,
            DocumentScopeEnrichment.page_start,
            DocumentScopeEnrichment.page_end,
            DocumentScopeEnrichment.sheet_names,
        ).where(DocumentScopeEnrichment.job_result_id == job_result_id)
    ).all()
    if parse_track == "sheet":
        all_sheets: set[str] = set()
        refined_sheets: set[str] = set()
        for scope_kind, scope_state, _start, _end, sheet_names in scopes:
            if scope_kind != SCOPE_KIND_SHEET_GROUP:
                continue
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
        pages = range(page_start, page_end + 1)
        all_pages.update(pages)
        if scope_state == _REFINED_SCOPE_STATE:
            refined_pages.update(pages)
    coarse: Literal["ready", "pending"] = (
        "ready" if state.stages.get("structure", {}).get("status") == "complete" else "pending"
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
