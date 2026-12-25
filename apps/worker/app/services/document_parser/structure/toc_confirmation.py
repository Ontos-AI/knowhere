"""Check a model's contents-list judgement against the document itself.

A model proposes which lines are a table of contents, and it can be wrong. A
contents list repeats headings that come later, so the document can confirm the
proposal. Only a confirmed entry may be removed: its wording is still in the
document, at the heading it names.
"""

from __future__ import annotations

import re
import unicodedata
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass

from app.services.document_parser.structure.body_boundary import normalize_match_text
from app.services.document_parser.structure.heading_candidates import remove_by_conditions
from app.services.document_parser.structure.markdown_heading_text import (
    clean_md_text_for_llm,
)

_CONTENTS_TITLES: frozenset[str] = frozenset(
    {"目录", "目次", "table of contents", "contents"}
)
# Longer lines cannot be headings, so they are not read when headings are looked up.
_MAX_HEADING_LENGTH: int = 300
# An entry can be longer than its heading: dot leaders and link addresses add to it.
# Reading a line takes more than linear time, and a line can hold a whole document.
_MAX_ENTRY_LENGTH: int = 2000

_ASSET_LINE_RE: re.Pattern[str] = re.compile(r"^\s*(?:<|\||!\[)")
_BULLET_RE: re.Pattern[str] = re.compile(r"^[-*+]\s+")
# Only links inside the document. An external address is content of its own.
_ANCHOR_LINK_RE: re.Pattern[str] = re.compile(r"\[([^\]]+)\]\(#[^)]*\)")
_LIST_ORDINAL_RE: re.Pattern[str] = re.compile(r"^\d{1,3}[.)]\s+(?=\S)")
_SECTION_NUMBER_RE: re.Pattern[str] = re.compile(
    r"^(\d+(?:\.\d+)*)\s*[.、):]*\s*(?=[^\d\s.])"
)
_PAGE_NUMBER_RE: re.Pattern[str] = re.compile(
    r"^(?P<title>.*?[^\s.·:_-])(?P<separator>[\s.·:_-]+)(?P<page>\d{1,4})$"
)
_DOT_LEADER_RE: re.Pattern[str] = re.compile(r"[.·_](?:\s*[.·_])+")


@dataclass(frozen=True)
class ConfirmedTocList:
    """The part of a judged range that is a contents list."""

    end: int
    """Last line of the list. The body starts after it."""

    removable_lines: frozenset[int]
    """Lines whose wording is repeated by a later line that stays."""


@dataclass(frozen=True)
class _EntryReading:
    """One way to read a line as a contents entry."""

    title: str
    page: int | None
    has_entry_mark: bool
    """Written as only contents entries are: a dot leader or a link to a heading."""


@dataclass(frozen=True)
class _EntryRun:
    """Consecutive entries, and the later line that repeats each of them."""

    entries: tuple[_EntryReading, ...]
    headings: tuple[int, ...]

    def names_separate_sections(self) -> bool:
        """Whether text lies between the repeats, as it does between sections."""
        return (
            len(self.headings) > 1
            and self.headings[-1] - self.headings[0] >= len(self.headings)
        )


def is_contents_title(line: str) -> bool:
    """Whether a line is only the title of a contents list, such as 目录."""
    if len(line) > _MAX_ENTRY_LENGTH:
        return False
    return normalize_match_text(line.lstrip("#").strip()) in _CONTENTS_TITLES


def confirm_toc_list(
    lines: list[str], start: int, end: int
) -> ConfirmedTocList | None:
    """Return the contents list inside ``lines[start:end + 1]``, or None.

    A run of entries is confirmed when later lines repeat it in the same order
    with text between them. The list stops at the first heading it names, so a
    range that continues into the body is cut there.

    A confirmed entry is removable only when it is also written as one: with a
    dot leader, with a link to a heading, or under a contents title. Without
    that, "Sales 50" can be data although a later section is named "Sales", and
    repeated labels can belong to two different forms.

    The list can be returned with nothing removable. It still describes the
    headings, also when only its contents title shows that it is a list.
    """
    heading_positions = _find_heading_positions(lines)
    removable: set[int] = set()
    body_start: int | None = None
    is_titled = start > 0 and is_contents_title(lines[start - 1])
    has_title = is_titled or is_contents_title(lines[start])

    index = start
    # The first heading is read too: a short list can be followed by a longer one.
    while index <= end and (body_start is None or index <= body_start):
        run_end = end
        if body_start is not None and index < body_start:
            run_end = min(end, body_start - 1)
        run = _read_entry_run(lines, index, run_end, heading_positions)
        if not run.names_separate_sections():
            line = lines[index]
            is_titled = is_contents_title(line) or (
                is_titled and _ends_with_page_number(line)
            )
            index += 1
            continue

        if body_start is None or index == body_start:
            body_start = run.headings[0]
        if is_titled and index > start and is_contents_title(lines[index - 1]):
            removable.add(index - 1)
        removable.update(
            index + offset
            for offset, entry in enumerate(run.entries)
            if entry.has_entry_mark or is_titled
        )
        index += len(run.entries)

    if body_start is None and not has_title:
        return None

    list_end = end if body_start is None else min(end, body_start - 1)
    last_known = max(removable, default=start)
    for index in range(last_known + 1, list_end + 1):
        if not (_read_entry(lines[index]) or is_contents_title(lines[index])):
            # Leave out the line above body text as well: it is its heading.
            list_end = max(last_known, index - 2)
            break
    if not removable and list_end <= start:
        return None
    return ConfirmedTocList(end=list_end, removable_lines=frozenset(removable))


def _find_heading_positions(lines: list[str]) -> dict[str, list[int]]:
    positions: dict[str, list[int]] = defaultdict(list)
    for index, line in enumerate(lines):
        if len(line) <= _MAX_HEADING_LENGTH:
            positions[_normalize_title(_read_plain_text(line))].append(index)
    return positions


def _read_entry_run(
    lines: list[str], start: int, end: int, heading_positions: dict[str, list[int]]
) -> _EntryRun:
    """Read entries from ``start`` until one is not repeated, in order, later on."""
    entries: list[_EntryReading] = []
    headings: list[int] = []
    last_page = 0
    for index in range(start, end + 1):
        if headings and index >= headings[0]:
            break
        after = headings[-1] if headings else index
        for entry in _read_entry(lines[index]):
            positions = heading_positions.get(entry.title, [])
            next_position = bisect_right(positions, after)
            if next_position < len(positions) and (
                entry.page is None or entry.page >= last_page
            ):
                entries.append(entry)
                headings.append(positions[next_position])
                last_page = entry.page or last_page
                break
        else:
            break
    return _EntryRun(entries=tuple(entries), headings=tuple(headings))


def _read_entry(line: str) -> list[_EntryReading]:
    """Return the readings of a heading-like line, the most complete one first."""
    if (
        len(line) > _MAX_ENTRY_LENGTH
        or _ASSET_LINE_RE.match(line)
        or is_contents_title(line)
    ):
        return []
    text = _read_plain_text(line)
    page_match = _PAGE_NUMBER_RE.match(text)
    title = page_match["title"] if page_match else text
    if not any(character.isalpha() for character in title) or any(
        remove_by_conditions(title, include_punc=True)
    ):
        return []

    is_link = _ANCHOR_LINK_RE.search(line) is not None
    readings: list[tuple[str, int | None, bool]] = [(text, None, is_link)]
    if page_match:
        has_dot_leader = _DOT_LEADER_RE.search(page_match["separator"]) is not None
        readings.append((title, int(page_match["page"]), is_link or has_dot_leader))
    # "1. [Scope](#scope)" can name the heading "Scope".
    readings += [
        (_LIST_ORDINAL_RE.sub("", reading_title), page, has_entry_mark)
        for reading_title, page, has_entry_mark in readings
        if _LIST_ORDINAL_RE.match(reading_title)
    ]
    return [
        _EntryReading(
            title=_normalize_title(reading_title),
            page=page,
            has_entry_mark=has_entry_mark,
        )
        for reading_title, page, has_entry_mark in readings
    ]


def _ends_with_page_number(line: str) -> bool:
    return (
        len(line) <= _MAX_ENTRY_LENGTH
        and _PAGE_NUMBER_RE.match(_read_plain_text(line)) is not None
    )


def _read_plain_text(line: str) -> str:
    """Drop the Markdown marks that a heading and its contents entry do not share."""
    text = _BULLET_RE.sub("", line.strip())
    text = _ANCHOR_LINK_RE.sub(r"\1", clean_md_text_for_llm(text))
    return unicodedata.normalize("NFKC", text).strip()


def _normalize_title(text: str) -> str:
    return normalize_match_text(_SECTION_NUMBER_RE.sub(r"\1 ", text))
