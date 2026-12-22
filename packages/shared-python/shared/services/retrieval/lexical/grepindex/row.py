from dataclasses import dataclass, field


@dataclass(frozen=True)
class GrepRow:
    """A non-null term_search_text and its lower() value from the same SQL row."""

    rowId: str
    chunkId: str
    sectionId: str | None
    sortOrder: int
    chunkType: str
    text: str = field(repr=False)
    databaseLower: str = field(repr=False)
