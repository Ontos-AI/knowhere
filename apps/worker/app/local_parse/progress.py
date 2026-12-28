"""``progress.json``: a local document's stages, chapter tree, scopes and levels.

It holds the digest of the parsed file and the cloud's own records: the progressive state the cloud keeps on a
revision (stages, page vector plan, levels), the chapter tree of a PDF or
presentation, and one entry per scope with the fields the cloud's scope rows
carry. Levels are derived with the cloud's ``derive_progressive_levels``, so
a local document and a cloud one read alike.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from shared.models.schemas.parse_track import ParseTrack
from shared.models.schemas.progressive_ingestion import ProgressiveIngestionState
from shared.services.jobs.progressive_levels import (
    ScopeLevelRow,
    derive_progressive_levels,
)

PROGRESS_FILE_NAME = "progress.json"


class LocalScope(BaseModel):
    """One scope of the document: a chapter's pages or a sheet group's sheets."""

    scope_id: str
    scope_kind: str
    state: str
    page_start: int | None = None
    page_end: int | None = None
    sheet_names: list[str] | None = None


class LocalDirectorySection(BaseModel):
    """One title of the chapter tree (``DirectorySection``); its pages are null until they are located."""

    path: str
    title: str
    level: int
    page_start: int | None = None
    page_end: int | None = None
    # Without a page and no longer searched (``DirectorySection.searched_out``).
    searched_out: bool = False
    # The scope to refine for the chapter, once the range that holds it is settled.
    scope_id: str | None = None


class LocalProgress(BaseModel):
    track: ParseTrack
    # SHA-256 of the file the baseline parsed: a later stage takes no other content.
    source_sha256: str
    progressive: ProgressiveIngestionState
    # The chapter tree in reading order; empty until it is found, and for a file without a TOC.
    directory: list[LocalDirectorySection] = Field(default_factory=list)
    # The parts refined one at a time. A chapter is one once its page range is settled.
    scopes: list[LocalScope] = Field(default_factory=list)

    def with_levels(self) -> LocalProgress:
        """This record with its levels derived from its stages and scopes."""
        levels = derive_progressive_levels(
            state=self.progressive,
            scopes=[
                ScopeLevelRow(
                    scope_kind=scope.scope_kind,
                    state=scope.state,
                    page_start=scope.page_start,
                    page_end=scope.page_end,
                    sheet_names=scope.sheet_names,
                )
                for scope in self.scopes
            ],
            parse_track=self.track,
        )
        progressive = self.progressive.model_copy(update={"levels": levels})
        return self.model_copy(update={"progressive": progressive})
