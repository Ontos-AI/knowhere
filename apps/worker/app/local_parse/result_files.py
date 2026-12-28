"""The JSON files of a result folder, importable without what a parse needs.

``search`` runs on every turn, so it reads a result through this module and not
through ``published``, whose dependencies take seconds to load.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from shared.services.retrieval.search.lexical_text import section_parts_from_chunk_path

PUBLISHED_DIR = "published"
CHUNKS_FILE = "chunks.json"
SECTIONS_FILE = "sections.json"
PAGE_VECTORS_FILE = "page_vectors.json"
DOCUMENT_FILE = "document.json"


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def load_published_chunks(result_path: Path) -> tuple[str, list[dict[str, Any]]]:
    """Read only ``document.json`` (for file name) and ``chunks.json`` from a result folder."""
    published = result_path / PUBLISHED_DIR
    document = read_json(published / DOCUMENT_FILE)
    source_file_name = str(document["source_file_name"])
    rows = list(read_json(published / CHUNKS_FILE))
    return source_file_name, rows


def row_section_parts(row: dict[str, Any], source_file_name: str) -> list[str]:
    """The section path parts of a row, as ``DocumentSectionPublisher.ensure_section`` takes them."""
    parts = section_parts_from_chunk_path(row["path"] or None, source_file_name=source_file_name)
    return [part for part in parts if part] or ["Root"]
