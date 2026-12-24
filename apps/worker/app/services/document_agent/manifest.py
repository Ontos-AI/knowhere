"""Contracts for the hierarchy-first document profile workflow."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Literal, Protocol

from app.services.document_agent.title_search_session import TitleSearchSession


PageKind = Literal["portrait", "landscape"]
TocFailureKind = Literal["none", "confirm_failed", "rejected_all", "degraded"]


@dataclass
class PageFeature:
    page: int
    raw_text_length: int
    """Visible extractable text length (excludes PDF ``3 Tr`` / invisible ink)."""
    text_density: float
    image_coverage: float | None
    image_count: int | None
    table_count: int | None
    drawings_count: int | None
    orientation: Literal["portrait", "landscape"]
    width: float
    height: float
    has_asset: bool | None
    """Unknown until the detailed asset probe has completed for this page."""
    is_blank_like: bool
    invisible_text_length: int = 0
    """Text drawn with invisible rendering mode (``3 Tr``); not used by probe gates."""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PageLabel:
    page: int
    kind: PageKind
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class DocumentProfile:
    is_scanned: bool
    category: list[str]
    """IPTC Media Topic codes picked from the domain taxonomy (e.g. ``["04000000"]``)."""
    category_label: str
    routing_category: str = "generic"
    language: str = "unknown"
    # Content-band margins as fractions of page height (top origin, y down).
    # header_y: lowest header line among sample pages; footer_y: highest footer.
    header_y: float | None = None
    footer_y: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TocAnchorPage:
    """A candidate TOC start page identified by keyword scan, pending VLM confirmation."""

    page: int  # 1-based page number
    png_path: str  # local PNG path for VLM inspection
    source: Literal["text_scan", "visual", "hybrid"] = "text_scan"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TocEvidence:
    page_index: int
    source: str
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TocResult:
    toc_pages: list[int] = field(default_factory=list)
    candidates: list[TocAnchorPage] = field(default_factory=list)
    evidence: list[TocEvidence] = field(default_factory=list)
    method: Literal["vlm_batch", "pdf_outline", "slide_structure", "none"] = "none"
    notes: str = ""
    failure_kind: TocFailureKind = "none"

    @property
    def profile_source(self) -> str:
        """Honest profile ``source`` label derived from ``method``."""
        if self.method in ("pdf_outline", "slide_structure"):
            return self.method
        if self.method == "vlm_batch":
            return "pdf_vlm"
        return "none"

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["candidates"] = [candidate.to_dict() for candidate in self.candidates]
        data["evidence"] = [item.to_dict() for item in self.evidence]
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TocResult":
        """Read back what ``to_dict`` wrote."""
        return cls(
            toc_pages=[int(page) for page in data.get("toc_pages") or []],
            candidates=[TocAnchorPage(**item) for item in data.get("candidates") or []],
            evidence=[TocEvidence(**item) for item in data.get("evidence") or []],
            method=data.get("method") or "none",
            notes=str(data.get("notes") or ""),
            failure_kind=data.get("failure_kind") or "none",
        )


@dataclass
class PageScreen:
    """Structural pages found by the page-image screen, before TOC profiling.

    A page that opens a section and lists its sub-sections is in both lists.
    """

    toc_pages: list[int] = field(default_factory=list)
    """Pages that list sections: a table of contents or agenda."""
    divider_pages: list[int] = field(default_factory=list)
    """Pages that open a chapter or sub-chapter."""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PageAnatomyMap:
    job_id: str
    file_path: str
    page_count: int
    page_features: list[PageFeature]
    page_labels: list[PageLabel]
    toc_result: TocResult
    document_profile: DocumentProfile | None = None
    toc_hierarchies: list[dict[str, Any]] | None = None
    skeleton_anchor: dict[str, Any] | None = None
    skeleton_nodes: list[dict[str, Any]] | None = None
    pending_skeleton_anchors: list[dict[str, Any]] = field(default_factory=list)
    global_signals: dict[str, Any] = field(default_factory=dict)
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    version: str = "1.0"

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "toc_hierarchies": self.toc_hierarchies,
            "job_id": self.job_id,
            "file_path": self.file_path,
            "page_count": self.page_count,
            "page_features": [feature.to_dict() for feature in self.page_features],
            "page_labels": [label.to_dict() for label in self.page_labels],
            "toc_result": self.toc_result.to_dict(),
            "document_profile": self.document_profile.to_dict()
            if self.document_profile
            else None,
            "skeleton_anchor": self.skeleton_anchor,
            "skeleton_nodes": self.skeleton_nodes,
            "pending_skeleton_anchors": list(self.pending_skeleton_anchors),
            "global_signals": dict(self.global_signals),
            "created_at": self.created_at.isoformat(),
        }


@dataclass
class ToolResult:
    status: str
    payload: dict[str, Any] = field(default_factory=dict)
    latency_ms: int = 0
    error: str | None = None
    tokens_used: int = 0
    input_summary: dict[str, Any] | None = None
    output_summary: dict[str, Any] | None = None
    warnings: list[str] = field(default_factory=list)
    debug: dict[str, Any] | None = None

# ``ToolContext.settings`` key of the page-image vector search for this document.
# Set on the progressive structure stage, or from the builder below when the
# TOC runs before publication; the query returns no pages when the document
# has no page-image vectors, and tools skip the visual channel when the key is
# absent.
VISUAL_PAGE_QUERY_SETTING = "visual_page_query"
# ``ToolContext.settings`` key set to True when that search embeds the pages it
# is asked about on demand (an electronic PDF stores no page vectors). Each
# caller then asks only for the pages it needs: TOC anchor search its front
# window, title locating its scope once its text candidates are exhausted.
PAGE_VECTORS_ON_DEMAND_SETTING = "page_vectors_on_demand"
# ``ToolContext.settings`` key: keep the TOC tree without calibrating it; pages
# are found later for the nodes a caller names (``toc_on_request``).
TOC_PAGES_ON_REQUEST_SETTING = "toc_pages_on_request"
# ``ToolContext.settings`` key of a builder that embeds this document's page
# images right before TOC profiling and returns their search. Set when the
# TOC runs before the document is published, so no stored vectors exist yet;
# used only for scanned or text-less documents, whose baseline waits for
# page vectors anyway.
VISUAL_PAGE_QUERY_BUILDER_SETTING = "visual_page_query_builder"


class VisualPageQuery(Protocol):
    def __call__(
        self,
        queries: list[str],
        *,
        start_page: int | None = None,
        end_page: int | None = None,
    ) -> set[int]:
        """Return the nearest pages per query, optionally within a page range."""
        ...


class VisualPageQueryBuilder(Protocol):
    def __call__(self, page_count: int) -> VisualPageQuery | None:
        """Embed the page images; return their search, or None without vectors."""
        ...


@dataclass
class ToolContext:
    pdf_path: str
    job_id: str
    blackboard: Any
    trace: Any
    output_dir: str | None = None
    settings: dict[str, Any] = field(default_factory=dict)
    title_search: TitleSearchSession = field(default_factory=TitleSearchSession)


# Title-locate jobs run at once in one pool: pending TOC calibrations, or
# independent null-page probes within one TOC.
TITLE_LOCATE_CONCURRENCY = 10


def fork_tool_context(ctx: ToolContext) -> ToolContext:
    """Shallow-fork ``ctx`` for one concurrent title-locate job.

    Shares ``page_full_text_cache`` and other blackboard fields by reference;
    isolates ``page_text_search_view`` so concurrent strip/grep cannot race.
    ``title_search`` is shared: its budget and page images belong to the document.
    """
    return ToolContext(
        pdf_path=ctx.pdf_path,
        job_id=ctx.job_id,
        blackboard=replace(ctx.blackboard, page_text_search_view=None),
        trace=ctx.trace,
        output_dir=ctx.output_dir,
        settings=ctx.settings,
        title_search=ctx.title_search,
    )
