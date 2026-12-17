"""DOCX progressive baseline: LibreOffice pagination + PyMuPDF page text."""

from __future__ import annotations

import io
import json
import os
import shutil
import tempfile
import zipfile
from pathlib import Path

import pandas as pd
from loguru import logger
from pandas import Index

from app.services.document_agent.pdf_text import (
    coerce_page_text_cache,
    read_page_texts as _read_rendered_page_texts,
)
from app.services.document_parser.conversion.legacy_converter import (
    _convert_with_libreoffice,
)
from app.services.document_parser.formats.docx.tracked_changes import (
    accept_tracked_changes,
)
from app.services.document_parser.support.identifiers import gen_str_codes, get_str_time
from app.services.document_parser.support.parser_rows import PARSER_DF_COLUMNS, ParsedRow
from shared.services.chunks.path_segments import join_document_path

RENDERED_PDF_REL = "source.pdf"
PAGE_TEXT_CACHE_REL = "page_text_cache.json"


def parse_docx_baseline(
    docx_path: str,
    output_dir: str,
    *,
    filename: str,
) -> pd.DataFrame:
    """Render DOCX to PDF once, emit one type=page row per physical page.

    The pages render with every tracked change accepted, as parsing reads them.
    """
    os.makedirs(output_dir, exist_ok=True)
    with open(docx_path, "rb") as handle:
        package_bytes: bytes = accept_tracked_changes(handle.read())
    with tempfile.TemporaryDirectory(prefix="docx-baseline-") as source_dir:
        source_path: Path = Path(source_dir) / Path(docx_path).name
        _write_render_source(source_path, package_bytes)
        rendered_pdf_path, _rendered_name = _convert_with_libreoffice(
            source_path=str(source_path),
            outdir=output_dir,
            convert_to_arg="pdf:writer_pdf_Export",
            expected_output_ext="pdf",
            operation="convert_docx_to_pdf",
        )
    persisted_pdf_path = os.path.join(output_dir, RENDERED_PDF_REL)
    if Path(rendered_pdf_path).resolve() != Path(persisted_pdf_path).resolve():
        shutil.copyfile(rendered_pdf_path, persisted_pdf_path)
    page_texts = _read_rendered_page_texts(persisted_pdf_path)
    write_page_text_cache(output_dir, page_texts)
    return _build_page_rows(filename=filename, page_texts=page_texts)


def _write_render_source(path: Path, package_bytes: bytes) -> None:
    """Omit empty ZIP directory markers that LibreOffice rejects on import."""
    buffer: io.BytesIO = io.BytesIO(package_bytes)
    if not zipfile.is_zipfile(buffer):
        path.write_bytes(package_bytes)
        return

    with zipfile.ZipFile(buffer) as source:
        # Some writers use backslashes only in the redundant directory entries.
        # Keep file names intact because OOXML relationships refer to them.
        omitted: set[zipfile.ZipInfo] = {
            item
            for item in source.infolist()
            if item.is_dir() and item.file_size == 0 and "\\" in item.filename
        }
        if not omitted:
            path.write_bytes(package_bytes)
            return

        logger.info(
            "Skipping {} malformed DOCX directories for LibreOffice", len(omitted)
        )
        with zipfile.ZipFile(path, "w") as target:
            target.comment = source.comment
            for item in source.infolist():
                if item in omitted:
                    continue
                with source.open(item) as reader, target.open(item, "w") as writer:
                    shutil.copyfileobj(reader, writer)


def write_page_text_cache(output_dir: str, page_texts: dict[int, str]) -> str:
    cache_path = os.path.join(output_dir, PAGE_TEXT_CACHE_REL)
    payload = {
        str(page): text
        for page, text in sorted(page_texts.items(), key=lambda item: item[0])
    }
    with open(cache_path, "w", encoding="utf-8") as cache_file:
        json.dump(payload, cache_file, ensure_ascii=False)
    return cache_path


def load_page_text_cache(output_dir: str) -> dict[int, str]:
    cache_path = os.path.join(output_dir, PAGE_TEXT_CACHE_REL)
    with open(cache_path, encoding="utf-8") as cache_file:
        raw = json.load(cache_file)
    return coerce_page_text_cache(raw)


def _build_page_rows(*, filename: str, page_texts: dict[int, str]) -> pd.DataFrame:
    timestamp = get_str_time()
    pages = sorted(page_texts)
    rows = []
    for page in pages:
        content = str(page_texts.get(page, "") or "").strip()
        path = join_document_path([filename, f"p{page}"])
        rows.append(
            ParsedRow(
                content=content,
                path=path,
                type="page",
                know_id=f"node_{gen_str_codes(f'{filename}::{path}')}",
                addtime=timestamp,
                page_nums=str(page),
            ).to_dict()
        )
    return pd.DataFrame(rows, columns=Index(PARSER_DF_COLUMNS))
