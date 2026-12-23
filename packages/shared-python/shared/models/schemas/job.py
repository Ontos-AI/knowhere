"""Unified job schemas."""

from datetime import datetime
from typing import Any, Dict, Literal, Optional, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from shared.models.schemas.llm_config import LLMConfig
from shared.models.schemas.progressive_ingestion import (
    EnhancementProgress,
    ProgressiveLevels,
    PublishedSnapshot,
)
from shared.models.schemas.source_integrity import SourceIntegrity

IngestionMode = Literal["full", "progressive"]
WebhookEventType = Literal[
    "job.parsed",
    "job.completed",
    "job.failed",
    "job.enrichment.completed",
    "job.enrichment.failed",
    "job.document.directory_ready",
]


class WebhookConfig(BaseModel):
    """Webhook configuration."""

    url: str = Field(..., description="Webhook callback URL")
    events: list[WebhookEventType] | None = Field(
        default=None, min_length=1, description="Omit for the existing notifications"
    )

    @field_validator("events", mode="before")
    @classmethod
    def validateEvents(cls, value: object) -> object:
        if not isinstance(value, list):
            raise ValueError("events must be a nonempty event list when provided")
        return value

    @field_validator("events")
    @classmethod
    def normalizeEvents(
        cls, value: list[WebhookEventType] | None
    ) -> list[WebhookEventType] | None:
        return list(dict.fromkeys(value)) if value is not None else None


class ParsingParams(BaseModel):
    """Parsing parameters."""

    model: Literal["base", "advanced"] = Field("base", description="Parsing model")
    ocr_enabled: bool = Field(False, description="Enable OCR")
    doc_type: Literal["auto", "pdf", "docx", "txt", "md"] = Field(
        "auto", description="Document type"
    )
    smart_title_parse: bool = Field(True, description="Enable smart heading parsing")
    summary_image: bool = Field(True, description="Generate image summaries")
    summary_table: bool = Field(True, description="Generate table summaries")
    summary_txt: bool = Field(True, description="Generate text summaries")
    add_frag_desc: Optional[str] = Field(
        "", description="Additional fragment description"
    )
    summary_use_llm: bool = Field(
        False,
        description=(
            "Use LLM to generate coherent hierarchical section summaries. "
            "When True, intermediate (non-leaf) sections get a real semantic "
            "summary instead of a plain title enumeration. "
            "Increases parse time and API token cost."
        ),
    )
    top_summary_use_llm: bool = Field(
        True,
        description=(
            "Use LLM for the document-level top_summary written to doc_nav. "
            "Defaults to True because agentic document selection consumes this "
            "field. Section-level summaries remain controlled by summary_use_llm."
        ),
    )


class JobCreateBase(BaseModel):
    """Common public request payload for creating a job."""

    # Allow extras only so the API layer can inspect and reject legacy selector
    # fields that are intentionally absent from the public OpenAPI schema.
    model_config = ConfigDict(
        extra="allow",
        json_schema_extra={"additionalProperties": False},
    )

    namespace: Optional[str] = Field(
        None,
        max_length=255,
        description="Retrieval namespace; defaults to default",
    )
    document_id: Optional[str] = Field(
        None, description="Optional demo document ID matching the demo data_id"
    )
    reparse: bool = Field(
        False,
        description="Legacy selector for reparsing the specified demo document",
    )
    replaces_document_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=36,
        description="On OpenSearch, allow the original bytes of one authorized private document in a new job",
    )

    @model_validator(mode="after")
    def validate_reparse_target(self) -> Self:
        if self.reparse and not str(self.document_id or "").strip():
            raise ValueError("reparse requires an existing document_id")
        if self.replaces_document_id is not None and (
            self.document_id is not None or self.reparse
        ):
            raise ValueError("replaces_document_id requires a new document")
        return self

    source_type: Literal["file", "url"] = Field(..., description="Document source type")
    source_url: Optional[str] = Field(
        None, description="Source URL; required when source_type=url"
    )
    file_name: Optional[str] = Field(
        None,
        description="File name; required when source_type=file and must include the extension",
    )
    data_id: Optional[str] = Field(None, max_length=128, description="User-defined ID")
    demo_category_id: Optional[str] = Field(
        None,
        max_length=64,
        description=(
            "Demo maintainers only, with namespace __knowhere_demo__: the Official "
            "Library category to file the demo source under, or other"
        ),
    )
    parsing_params: Optional[ParsingParams] = Field(
        None, description="Parsing parameters"
    )
    document_metadata: Optional[Dict[str, Any]] = Field(
        None,
        description=(
            "Display metadata copied to the published document, such as "
            "created_by_client and client_version."
        ),
    )
    webhook: Optional[WebhookConfig] = Field(None, description="Webhook configuration")


class JobCreate(JobCreateBase):
    """Public v1 request payload for creating a job."""


class JobCreateV2(JobCreateBase):
    """Public v2 request payload for creating a job."""

    source_integrity: SourceIntegrity | None = Field(
        None, description="Bind a file upload to its exact original bytes on S3"
    )

    @model_validator(mode="after")
    def validate_source_integrity(self) -> Self:
        if self.source_integrity is not None and self.source_type != "file":
            raise ValueError("source_integrity requires source_type='file'")
        return self

    ingestion_mode: IngestionMode = Field(
        "full",
        description=(
            "Ingestion mode for page-memory documents. 'full' runs the "
            "complete C1-C7 pipeline synchronously before publishing; "
            "'progressive' publishes an askable per-page baseline first, "
            "finds the chapter tree in the background, locates a chapter's "
            "pages on request, and refines a chapter on demand when its "
            "pages are read. For audio "
            "and video, 'progressive' publishes the timestamped transcript "
            "first and adds chapters and summaries when it is first read."
        ),
    )
    llm_config: Optional[LLMConfig] = Field(
        None,
        description=(
            "Optional bring-your-own-key OpenAI-compatible LLM credentials. "
            "Flat {api_key, model, base_url} applies to both channels. "
            "Use models.{text,vision} for different model ids on the same "
            "endpoint, or text/vision objects for different endpoints. "
            "When omitted, server defaults are used."
        ),
    )


class JobResponse(BaseModel):
    """Job-creation response."""

    job_id: str = Field(..., description="Job ID")
    parsing_status: Literal["pending", "running", "completed", "failed"] = "pending"
    indexing_status: Literal["not_started", "pending", "running", "completed", "failed"] = "not_started"
    failure_stage: Literal["parsing", "indexing"] | None = None
    namespace: Optional[str] = Field(None, description="Effective namespace")
    document_id: Optional[str] = Field(None, description="Linked document ID")
    status: Literal[
        "pending", "waiting-file", "running", "converting", "done", "failed"
    ] = Field(..., description="Job status")
    source_type: str = Field(..., description="Document source type")
    data_id: Optional[str] = Field(None, description="User-defined ID")
    created_at: datetime = Field(..., description="Creation time")

    # Fields used only in waiting-file state.
    upload_url: Optional[str] = Field(None, description="Upload URL")
    upload_headers: Optional[Dict[str, str]] = Field(
        None, description="Upload request headers"
    )
    expires_in: Optional[int] = Field(None, description="URL expiration in seconds")


class StandardErrorObject(BaseModel):
    """
    Standard error object for embedded error pattern.

    Reuses the same structure as synchronous API errors,
    enabling clients to use the same error handling logic
    for both sync and async (job) errors.
    """

    code: str = Field(
        ..., description="Canonical error code (e.g., INVALID_ARGUMENT, INTERNAL_ERROR)"
    )
    message: str = Field(..., description="Human-readable error message")
    request_id: str = Field(..., description="Original request ID for tracing")
    details: Optional[Dict[str, Any]] = Field(
        None, description="Additional error details (violations, retry_after, etc.)"
    )


class JobResultResponse(BaseModel):
    """Job status query response (for GET /jobs/{job_id}/result)"""

    job_result_id: Optional[str] = Field(
        None, description="Parsed publication revision, when available"
    )
    enhancement: Optional[EnhancementProgress] = Field(
        default=None, exclude_if=lambda value: value is None
    )
    levels: Optional[ProgressiveLevels] = Field(
        default=None, exclude_if=lambda value: value is None
    )
    snapshots: Optional[list[PublishedSnapshot]] = Field(
        default=None, exclude_if=lambda value: value is None
    )
    current_snapshot_id: Optional[str] = Field(
        default=None, exclude_if=lambda value: value is None
    )
    page_count: Optional[int] = Field(
        default=None, ge=1, exclude_if=lambda value: value is None
    )
    source_size_bytes: int | None = Field(
        default=None,
        ge=0,
        description="Size in bytes of the uploaded or downloaded file before normalization, when recorded",
        exclude_if=lambda value: value is None,
    )

    job_id: str = Field(..., description="Job ID")
    parsing_status: Literal["pending", "running", "completed", "failed"] = "pending"
    indexing_status: Literal["not_started", "pending", "running", "completed", "failed"] = "not_started"
    failure_stage: Literal["parsing", "indexing"] | None = None
    namespace: Optional[str] = Field(None, description="Effective retrieval namespace")
    document_id: Optional[str] = Field(None, description="Linked document ID")
    status: Literal[
        "pending", "waiting-file", "running", "converting", "done", "failed"
    ] = Field(..., description="Job status")
    source_type: str = Field(..., description="File source type")
    data_id: Optional[str] = Field(None, description="User-defined ID")
    created_at: datetime = Field(..., description="Creation time")

    # Status-related fields
    progress: Optional[Dict[str, Any]] = Field(None, description="Progress information")

    # Error field - uses StandardErrorObject for embedded error pattern
    error: Optional[StandardErrorObject] = Field(
        None, description="Error information (only when status=failed)"
    )

    # Result-related fields
    result: Optional[Dict[str, Any]] = Field(
        None, description="Parsing result (contains checksum and statistics)"
    )
    result_url: Optional[str] = Field(
        None, description="Result file URL (ZIP download link)"
    )
    result_url_expires_at: datetime = Field(
        ..., description="Result URL expiration time"
    )

    # Extended fields
    file_name: Optional[str] = Field(None, description="Source file name")
    file_extension: Optional[str] = Field(None, description="File extension, uppercase")
    model: Optional[str] = Field(None, description="Parsing model used")
    ocr_enabled: Optional[bool] = Field(None, description="Whether OCR is enabled")
    duration_seconds: Optional[float] = Field(
        None, description="Job duration (updated_at - created_at, in seconds)"
    )
    credits_spent: Optional[float] = Field(None, description="Credits consumed")


class JobList(BaseModel):
    """Paginated job-list response."""

    jobs: list[JobResultResponse] = Field(..., description="Job list")
    total: int = Field(..., description="Total item count")
    page: int = Field(..., description="Current page number")
    page_size: int = Field(..., description="Items per page")
    total_pages: int = Field(..., description="Total page count")


class ConfirmUploadRequest(BaseModel):
    """Request payload for confirming a file upload."""

    pass  # No extra fields are required; job_id comes from the URL path.
