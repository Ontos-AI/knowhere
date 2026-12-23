"""Resolved document-ingestion command."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from shared.models.schemas.job import IngestionMode, JobCreateBase
from shared.models.schemas.page_memory_config import PageMemoryConfig
from shared.models.schemas.parse_track import ParseTrack, resolve_parse_track

ApiVersion = Literal["v1", "v2"]
ProcessingGeneration = Literal["legacy_chunk", "page_memory"]


@dataclass(frozen=True)
class DocumentIngestionCommand:
    payload: JobCreateBase
    api_version: ApiVersion
    parse_track: ParseTrack
    processing_generation: ProcessingGeneration
    ingestion_mode: IngestionMode = "full"
    page_memory_config: PageMemoryConfig | None = None


def build_v1_ingestion_command(
    *,
    payload: JobCreateBase,
    file_extension: str,
) -> DocumentIngestionCommand:
    """Build the v1 ingestion command, using page-memory for PDF/PPTX."""
    return _build_ingestion_command(
        payload=payload,
        api_version="v1",
        parse_track=resolve_parse_track(file_extension=file_extension),
    )


def build_v2_ingestion_command(
    *,
    payload: JobCreateBase,
    file_extension: str,
) -> DocumentIngestionCommand:
    """Build the v2 ingestion command, using page-memory where it is supported."""
    return _build_ingestion_command(
        payload=payload,
        api_version="v2",
        parse_track=resolve_parse_track(file_extension=file_extension),
    )


def _build_ingestion_command(
    *,
    payload: JobCreateBase,
    api_version: ApiVersion,
    parse_track: ParseTrack,
) -> DocumentIngestionCommand:
    processing_generation: ProcessingGeneration = (
        "page_memory" if parse_track == "page_memory" else "legacy_chunk"
    )
    page_memory_config = (
        PageMemoryConfig.default() if parse_track == "page_memory" else None
    )
    ingestion_mode: IngestionMode = getattr(payload, "ingestion_mode", "full")
    return DocumentIngestionCommand(
        payload=payload,
        api_version=api_version,
        parse_track=parse_track,
        processing_generation=processing_generation,
        ingestion_mode=ingestion_mode,
        page_memory_config=page_memory_config,
    )

