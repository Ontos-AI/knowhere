"""The committed directory of a parsed document revision."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class DocumentDirectorySection(BaseModel):
    model_config = ConfigDict(frozen=True)

    section_id: str
    parent_section_id: str | None
    section_path: str
    section_title: str | None
    section_level: int
    sort_order: int
    page_nums: list[int] = Field(default_factory=list)
    # A title of the chapter tree whose first page is located while the title
    # its range ends at is not: ``page_nums`` is that first page alone, and
    # the range is still to be settled.
    page_range_open: bool = False
    # A title of the chapter tree without a page that is no longer searched:
    # a locate request that names it finds nothing.
    page_search_ended: bool = False


class DocumentDirectoryResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    document_id: str
    job_id: str
    job_result_id: str
    namespace: str
    directory_version: int = Field(ge=0, strict=True)
    directory_committed_at: str | None
    sections: list[DocumentDirectorySection] = Field(default_factory=list)


class DocumentDirectoryLocateRequest(BaseModel):
    """Ask for the pages of chapters of a document's directory."""

    # Sections of the directory to locate; every chapter without a page when omitted.
    section_ids: list[str] | None = Field(default=None, min_length=1)


class DocumentDirectoryLocateResponse(BaseModel):
    document_id: str
    job_result_id: str
    # ``running`` while the pages asked for are being located, else ``idle``.
    status: Literal["running", "idle"]
