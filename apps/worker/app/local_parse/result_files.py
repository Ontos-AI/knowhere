"""The JSON files of a result folder, importable without what a parse needs.

``search`` runs on every turn, so it reads a result through this module and not
through ``published``, whose dependencies take seconds to load.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from shared.services.retrieval.search.lexical_text import section_parts_from_chunk_path

PUBLISHED_DIR = "published"
CHUNKS_FILE = "chunks.json"
SECTIONS_FILE = "sections.json"
PAGE_VECTORS_FILE = "page_vectors.json"
PAGE_VECTORS_MODEL_FILE = "page_vectors_model.json"
DOCUMENT_FILE = "document.json"


@dataclass(frozen=True)
class PageVectorModel:
    """The embedding model that made a document's page vectors, and their length."""

    model: str
    dimensions: int

    @classmethod
    def embedding(cls) -> PageVectorModel:
        """The model this process embeds with."""
        # Reads the settings, which a keyword search does without.
        from shared.services.ai.embedding import resolve_embedding_dim, resolve_embedding_model

        return cls(model=resolve_embedding_model(), dimensions=resolve_embedding_dim())


# Every result written before ``page_vectors_model.json`` existed was embedded
# by this model, whatever the embedding model is now.
RECORDLESS_PAGE_VECTOR_MODEL = PageVectorModel(model="google/gemini-embedding-2", dimensions=3072)


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")


def read_page_vector_model(published: Path) -> PageVectorModel:
    """The model of the page vectors in ``published``."""
    path = published / PAGE_VECTORS_MODEL_FILE
    if not path.is_file():
        return RECORDLESS_PAGE_VECTOR_MODEL
    record = read_json(path)
    return PageVectorModel(model=str(record["model"]), dimensions=int(record["dimensions"]))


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
