"""Page lines in a refined page row's content.

A refined page row stores its pages' text as one content: each page it owns is
its text, then the video and audio lines of that page, then a ``[PAGE <n>]``
line; a page it shares with an earlier row is a ``[SAME-AS <owner path>
p<page>]`` pointer. The ``[PAGE <n>]`` lines let a reader take one page out of
the row.
"""

from __future__ import annotations

import re
from typing import Final

# Where one page of a refined row ends: its own ``[PAGE <n>]`` line, or a
# pointer standing for a page another row owns.
_PAGE_BOUNDARY_RE: Final = re.compile(
    r"^\[PAGE (\d+)\]$|\[SAME-AS [^\]]+\]", re.MULTILINE
)


def page_end_line(page: int) -> str:
    """The line that ends ``page``'s text in a refined row."""
    return f"[PAGE {page}]"


def owned_page_text(content: str, page: int) -> str | None:
    """The text of ``page`` in a refined row's content, with its media lines.

    None when the content has no ``[PAGE <page>]`` line: the row shows that
    page through a SAME-AS pointer, or it was refined before pages were marked.
    """
    start = 0
    for match in _PAGE_BOUNDARY_RE.finditer(content):
        if match.group(1) is not None and int(match.group(1)) == page:
            return content[start : match.start()].strip()
        start = match.end()
    return None


def insert_before_page_line(content: str, page: int, line: str) -> str | None:
    """``content`` with ``line`` put just before ``page``'s ``[PAGE <n>]`` line.

    None when the content has no such line.
    """
    match = re.search(rf"^{re.escape(page_end_line(page))}$", content, re.MULTILINE)
    if match is None:
        return None
    return f"{content[: match.start()]}{line}\n{content[match.start() :]}"


def strip_page_markers(text: str) -> str:
    """``text`` without its ``[PAGE <n>]`` lines and SAME-AS pointers."""
    return _PAGE_BOUNDARY_RE.sub("", text).strip()
