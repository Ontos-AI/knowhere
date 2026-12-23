"""Which stored section names are chapters.

``Root`` stands for the whole document, ``TOC`` for its contents pages, and
``p12`` for one page of page-by-page content. They address stored content; a
reader is shown the chapter, or the document and its page. Hipo applies the
same rule in ``src/domain/chapter-path.ts``.
"""

from __future__ import annotations

import re

DOCUMENT_NODE_NAME = "Root"
_CONTENTS_NODE_NAME = "TOC"
_PAGE_NODE_NAME = re.compile(r"p([0-9]+)")


def page_of_node(name: str) -> int | None:
    """The page a page-by-page node holds; None for any other node."""
    match = _PAGE_NODE_NAME.fullmatch(name)
    return int(match[1]) if match else None


def is_chapter_name(name: str) -> bool:
    """Whether a node below the document itself is a chapter."""
    return name != _CONTENTS_NODE_NAME and page_of_node(name) is None


def chapter_names(parts: list[str]) -> list[str]:
    """The chapters among a section path's names, outermost first; none for the whole document."""
    below_document = parts[1:] if parts[:1] == [DOCUMENT_NODE_NAME] else parts
    return [name for name in below_document if is_chapter_name(name)]
