from dataclasses import dataclass, field


@dataclass(frozen=True)
class GrepRow:
    """A non-null term_search_text from a captured SQL row."""

    rowId: str
    chunkId: str
    sectionId: str | None
    sortOrder: int
    chunkType: str
    text: str = field(repr=False)
