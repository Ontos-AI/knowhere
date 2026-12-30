"""Progressive-enrichment state queries for ``corpus.*`` tools."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import Result, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.models.database.job import Job
from shared.models.database.job_result import JobResult
from shared.models.schemas.progressive_ingestion import ProgressiveLevels
from shared.services.jobs.progressive_ingestion import read_progressive_state
from shared.services.retrieval.corpus_storage import CorpusStorage
from shared.services.retrieval.hydration.row_utils import (
    UNREFINED_PAGE_STATES,
    extract_page_nums,
    page_enrichment_state,
)

STATUS_TEXT = "text"
STATUS_COARSE = "coarse"
STATUS_COMPLETE = "complete"
_STATUS_BATCH_SIZE: int = 1_000


@dataclass(frozen=True)
class ScopePageStateSummary:
    states: frozenset[str]
    page_min: int | None
    page_max: int | None
    page_rows: tuple[dict[str, Any], ...]

    @property
    def has_unrefined_pages(self) -> bool:
        return bool(self.states & UNREFINED_PAGE_STATES)

    @property
    def page_range_label(self) -> str:
        if self.page_min is not None and self.page_max is not None:
            if self.page_min == self.page_max:
                return f"page {self.page_min}"
            return f"pages {self.page_min}-{self.page_max}"
        return "the requested scope"


async def load_revision_enrichment_status(
    db: AsyncSession,
    job_result_ids: list[str] | set[str],
) -> dict[str, str]:
    """Return ``job_result_id -> status`` ('text' | 'coarse' | 'complete').

    Absent keys on full-mode or legacy revisions resolve to ``'complete'``.
    """
    ids: list[str] = sorted({str(item).strip() for item in job_result_ids if str(item).strip()})
    out: dict[str, str] = {rev_id: STATUS_COMPLETE for rev_id in ids}
    # A namespace can contain more revisions than asyncpg allows as bind
    # parameters. Read only the two status keys, never the full job metadata.
    for start in range(0, len(ids), _STATUS_BATCH_SIZE):
        rows: Result[tuple[str, object, object]] = await db.execute(
            select(
                JobResult.id,
                JobResult.document_metadata["enrichment_status"],
                Job.job_metadata["enrichment_status"],
            )
            .select_from(JobResult)
            .outerjoin(Job, Job.job_id == JobResult.job_id)
            .where(JobResult.id.in_(ids[start:start + _STATUS_BATCH_SIZE]))
        )
        for revision, documentStatus, jobStatus in rows.all():
            normalized: str = str(documentStatus or jobStatus or "").strip().lower()
            if normalized in (STATUS_TEXT, STATUS_COARSE, STATUS_COMPLETE):
                out[str(revision)] = normalized
    return out


async def load_revision_levels(
    db: AsyncSession,
    job_result_ids: list[str],
) -> dict[str, ProgressiveLevels]:
    """Return ``job_result_id -> levels`` for progressive revisions that record them."""
    ids = sorted({item for item in job_result_ids if item})
    if not ids:
        return {}
    levels: dict[str, ProgressiveLevels] = {}
    for rev_id, doc_meta in await db.execute(
        select(JobResult.id, JobResult.document_metadata).where(JobResult.id.in_(ids))
    ):
        state = read_progressive_state(doc_meta)
        if state is not None and state.levels is not None:
            levels[str(rev_id)] = state.levels
    return levels


async def inspect_scope_page_states(
    db: AsyncSession,
    *,
    namespace: str,
    document_id: str,
    job_result_id: str,
    section_path: str | None = None,
    with_descendants: bool = True,
    page_paths: frozenset[str] = frozenset(),
) -> ScopePageStateSummary:
    """Inspect page chunks at ``(document_id, job_result_id, section_path?)`` and at ``page_paths``.

    With ``with_descendants`` also those under ``section_path``.
    """
    corpus_storage = CorpusStorage.resolve_namespace(namespace)
    stmt = (
        select(
            corpus_storage.DocumentChunk.chunk_id,
            corpus_storage.DocumentChunk.chunk_type,
            corpus_storage.DocumentChunk.chunk_metadata,
            corpus_storage.DocumentSection.section_path,
        )
        .select_from(corpus_storage.DocumentChunk)
        .outerjoin(
            corpus_storage.DocumentSection,
            corpus_storage.DocumentSection.section_id
            == corpus_storage.DocumentChunk.section_id,
        )
        .where(corpus_storage.DocumentChunk.document_id == document_id)
        .where(corpus_storage.DocumentChunk.job_result_id == job_result_id)
        .where(corpus_storage.DocumentChunk.chunk_type == "page")
    )
    if section_path is not None:
        path_column = corpus_storage.DocumentSection.section_path
        paths = [path_column.in_([section_path, *page_paths])]
        if with_descendants:
            paths.append(path_column.like(f"{section_path} / %"))
        stmt = stmt.where(or_(*paths))
    rows = (await db.execute(stmt)).all()
    states: set[str] = set()
    page_nums_all: list[int] = []
    page_rows: list[dict[str, Any]] = []
    for chunk_id, chunk_type, metadata, resolved_path in rows:
        meta_dict = metadata if isinstance(metadata, dict) else {}
        row_dict: dict[str, Any] = {
            "document_id": document_id,
            "job_result_id": job_result_id,
            "chunk_id": str(chunk_id or ""),
            "chunk_type": str(chunk_type or "page"),
            "chunk_metadata": meta_dict,
            "section_path": resolved_path,
        }
        state = page_enrichment_state(row_dict)
        if state:
            states.add(state)
        nums = extract_page_nums(row_dict) or []
        for num in nums:
            try:
                page_nums_all.append(int(num))
            except (TypeError, ValueError):
                continue
        page_rows.append(row_dict)
    return ScopePageStateSummary(
        states=frozenset(states),
        page_min=min(page_nums_all) if page_nums_all else None,
        page_max=max(page_nums_all) if page_nums_all else None,
        page_rows=tuple(page_rows),
    )


def format_no_outline_note(file_names: list[str]) -> str:
    joined = ", ".join(file_names) if file_names else "document"
    return (
        f"{joined} has no section outline yet (state=text): outline, node_filter "
        "and assets have nothing to return for it. Use corpus.recall (hybrid text "
        "and visual semantic recall), corpus.grep, and corpus.read on pages directly."
    )


def format_no_sections_note() -> str:
    """What to do with documents whose outline lists no section."""
    return (
        "no chapter directory here: find pages with corpus.recall or corpus.grep "
        "and read them with corpus.read."
    )


def format_assets_not_refined_note(page_range_label: str, state: str = "coarse") -> str:
    return (
        f"assets for {page_range_label} are not extracted yet (state={state}); "
        "read the matching pages with corpus.read. A chapter is refined once its "
        "pages are located and most of them have been read; until then corpus.assets "
        "and corpus.query_table have nothing for this range — use page text via "
        "corpus.read, corpus.grep, or corpus.recall."
    )


def format_scanned_pages_pending_ocr_note(file_names: list[str]) -> str:
    joined = ", ".join(file_names) if file_names else "document"
    return (
        f"{joined} has scanned pages whose text is not recognized yet, so exact "
        "string search misses them. A chapter's text is recognized once its pages "
        "are located and most of them have been read. Use corpus.recall (visual "
        "semantic search over page images) and corpus.read to inspect page images."
    )
