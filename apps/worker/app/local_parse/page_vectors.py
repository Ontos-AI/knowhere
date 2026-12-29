"""Embedding a local document's pages, and the ``vectors`` stage.

The cloud embeds the pages still without a vector before it finds the
chapter tree (``_embed_pages_without_vectors``) and, when some still fail, again
in its vector repair (``_repair_missing_page_embeddings``), which also ends
in the final package once every scope is refined. The ``vectors`` stage is
that repair. The pages are rendered from the source (L4).
"""

from __future__ import annotations

from pathlib import Path

from loguru import logger

from app.services.page_memory.memory_service import embed_rendered_pages
from app.services.page_memory.page_renderer import render_document_pages
from app.services.page_memory.phase_a import PHASE_B_SOURCE_PDF_REL
from app.services.page_memory.scope_enrichment_service import settle_vector_repair

from shared.services.retrieval.page_embedding_index import page_vectors_available

from app.local_parse.errors import LocalParseError
from app.local_parse.progress import LocalProgress
from app.local_parse.published import (
    PublishedDocument,
    missing_vector_pages,
    with_page_vectors,
)
from app.local_parse.stage import commit_stage, finish_if_refined, open_stage

# Folder of the page images rendered in place of the M0 images the cloud keeps.
_RENDERED_PAGES_SCOPE = "m0"


def run_vectors(*, source: Path, result: Path) -> None:
    stage = open_stage(source=source, result=result)
    stages = stage.progress.progressive.stages
    if stage.progress.track != "page_memory":
        raise LocalParseError("not_allowed", "Only PDFs and presentations have page vectors.")
    if stages.get("structure", {}).get("status") != "complete":
        raise LocalParseError("not_allowed", "The chapter tree of this file is not found yet.")
    if stages.get("vector_repair", {}).get("status") == "complete":
        raise LocalParseError("not_allowed", "No page of this file waits for a vector.")

    document = embed_pages_without_vectors(
        stage.document,
        pdf_path=str(stage.current / PHASE_B_SOURCE_PDF_REL),
        render_dir=str(stage.work / "pages"),
    )
    progress = _with_attempt_recorded(with_vector_repair_settled(stage.progress, document))
    commit_stage(
        stage, document=document, progress=finish_if_refined(stage, document, progress)
    )


def render_pages(pages: list[int], *, pdf_path: str, render_dir: str) -> dict[int, str]:
    rendered = render_document_pages(
        pdf_path=pdf_path,
        page_count=max(pages),
        output_dir=render_dir,
        scope_id=_RENDERED_PAGES_SCOPE,
        pages=pages,
        page_texts={},
    )
    return {item.page_index: item.image_path for item in rendered if item.image_path}


def embed_pages_without_vectors(
    document: PublishedDocument, *, pdf_path: str, render_dir: str
) -> PublishedDocument:
    """Embed the published pages that have no vector yet; a page that fails stays without one."""
    pages = missing_vector_pages(document)
    if not pages or not page_vectors_available():
        return document
    try:
        embeddings_by_page = embed_rendered_pages(
            image_path_by_page=render_pages(pages, pdf_path=pdf_path, render_dir=render_dir),
            pages=pages,
            filename=document.source_file_name,
        )
    except Exception as exc:  # noqa: BLE001 - as in the cloud, the pages wait for the next repair
        logger.warning("[page_memory] failed to embed the pages without a vector: {}", exc)
        return document
    return with_page_vectors(document, kept=document.page_vectors, embedded=embeddings_by_page)


def _with_attempt_recorded(progress: LocalProgress) -> LocalProgress:
    """The run as the cloud records one (``claim_progressive_stage``, ``finish_progressive_stage``)."""
    state = progress.progressive.model_copy(deep=True)
    repair = state.stages["vector_repair"]
    repair["attempts"] = int(repair.get("attempts", 0)) + 1
    if repair.get("pending_pages"):
        repair["status"] = "failed"
        repair["error"] = "Page embedding provider left missing coverage"
    return progress.model_copy(update={"progressive": state})


def with_vector_repair_settled(
    progress: LocalProgress, document: PublishedDocument
) -> LocalProgress:
    state = progress.progressive.model_copy(deep=True)
    state.stages = {
        **state.stages,
        "vector_repair": settle_vector_repair(
            state.stages.get("vector_repair") or {},
            remaining_pages=missing_vector_pages(document),
        ),
    }
    return progress.model_copy(update={"progressive": state})
