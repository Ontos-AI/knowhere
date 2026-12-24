"""The ``page`` stage: one page of a PDF or presentation as an image.

The result keeps no page images (L4): the page is rendered from the result's
``source.pdf`` (the source PDF itself, or a presentation's converted PDF)
with the cloud's renderer and settings. Nothing in the result changes.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from app.services.page_memory.page_renderer import render_document_pages
from app.services.page_memory.phase_a import PHASE_B_SOURCE_PDF_REL

from app.local_parse.errors import LocalParseError
from app.local_parse.result_folder import open_result


def run_page(*, source: Path, result: Path, page: int, out: Path) -> None:
    if open_result(source=source, result=result).track != "page_memory":
        raise LocalParseError("not_allowed", "Only PDFs and presentations have pages to show.")
    kept_pdf = result / PHASE_B_SOURCE_PDF_REL
    # A link is to where the source PDF was when the last stage ran.
    pdf_path = source if kept_pdf.is_symlink() else kept_pdf
    if page < 1:
        raise LocalParseError("not_allowed", f"This file has no page {page}.")
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out.parent) as render_dir:
        rendered = render_document_pages(
            pdf_path=str(pdf_path),
            page_count=page,
            output_dir=render_dir,
            scope_id="page",
            pages=[page],
            page_texts={},
        )
        image_path = next(
            (item.image_path for item in rendered if item.page_index == page and item.image_path),
            None,
        )
        if image_path is None:
            raise LocalParseError("not_allowed", f"This file has no page {page}.")
        os.replace(image_path, out)
