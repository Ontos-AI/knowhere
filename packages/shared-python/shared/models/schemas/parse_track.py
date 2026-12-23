"""Which parse track a source format takes, and whether it can be ingested progressively.

The API admits cloud jobs with these rules and the local parse entry admits
local files with the same ones.
"""

from __future__ import annotations

from typing import Literal

ParseTrack = Literal["chunk", "page_memory", "sheet", "media"]
_PAGE_MEMORY_PARSE_TRACK_EXTENSIONS: frozenset[str] = frozenset({".pdf", ".pptx"})
_SHEET_PARSE_TRACK_EXTENSIONS: frozenset[str] = frozenset({".xlsx", ".xls", ".csv", ".tsv"})
_MEDIA_PARSE_TRACK_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".mp3",
        ".wav",
        ".m4a",
        ".aac",
        ".flac",
        ".ogg",
        ".opus",
        ".mp4",
        ".mov",
        ".webm",
        ".mkv",
    }
)
_CHUNK_PROGRESSIVE_EXTENSIONS: frozenset[str] = frozenset({".docx", ".md", ".txt"})


def resolve_parse_track(*, file_extension: str) -> ParseTrack:
    """The parse track of a source with this extension."""
    if file_extension.lower() in _PAGE_MEMORY_PARSE_TRACK_EXTENSIONS:
        return "page_memory"
    if file_extension.lower() in _SHEET_PARSE_TRACK_EXTENSIONS:
        return "sheet"
    if file_extension.lower() in _MEDIA_PARSE_TRACK_EXTENSIONS:
        return "media"
    return "chunk"


def allows_progressive_ingestion(
    *,
    parse_track: ParseTrack,
    file_extension: str,
) -> bool:
    """Return whether progressive ingestion is supported for this resolved track."""
    if parse_track in ("page_memory", "sheet", "media"):
        return True
    return (
        parse_track == "chunk"
        and file_extension.lower() in _CHUNK_PROGRESSIVE_EXTENSIONS
    )
