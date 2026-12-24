"""``corpus.read`` — full body content for already-located sections/chunks.

A row with page images (PDF, PPT) is given by whether the document's profile
found it scanned. A scanned document's row is its summary and page numbers,
then the tables, figures, video and audio on it. Any other document's row is
its own text and page numbers. Page images come only for the pages a ref names
in ``pages``. A refined
node is all pages of the section; an unrefined node is only the pages
already lit by ``corpus.recall``, or lit here from the episode query when the
agent entered via outline. Text is never taken from another section: a page
shared with one is named as such, with that page's own text where it is
kept page by page. Rows without page images are given as before. Embedded
images and tables are still inlined via the same placeholder mechanism as
retrieval.
Table chunks load the stored HTML: small tables return that HTML; large
tables return row/column headers only and point at ``corpus.query_table``
(no window — GREP/recall never scan table-cell HTML, so there is no real
"hit cell" to center a window on). Image ``file_path`` values are converted
to URLs before display so a vision harness can attach HTTPS images.

A read gives at most ``READ_TEXT_CHAR_BUDGET`` characters; ``nextCursor``
continues it, inside a row when the row is longer. The page images of the
pages the refs name come with the first part, at most ``READ_PAGE_IMAGE_BUDGET``
a call; the pages left over are listed to be asked for again.

``section_path`` refs are resolved via ``agent_tools.section_path_lookup``:
exact match first, then a unique segment-bound suffix match when the agent
omits ancestor segments; ambiguous suffix matches return an error listing
candidate full paths instead of picking one silently.

When ``agent_explore`` sets ``ToolContext.readable``/``decided``, a ref must
name an address from an earlier round's results, and body chunks the episode
already picked or passed on are not read again.
"""

from __future__ import annotations

from shared.services.retrieval.corpus_revision_context import CorpusRevisionContext

from shared.services.retrieval.corpus_storage import CorpusStorage
from shared.services.retrieval.lexical.additivevisibility import AdditiveVisibility

import asyncio
import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any

from sqlalchemy import and_, or_, select

from shared.models.database.document import (
    DocumentChunk,
    DocumentSection,
)
from shared.models.database.job_result import JobResult
from shared.services.chunks.asset_descriptor import (
    PAGE_MEDIA_ASSETS_KEY,
    normalize_page_media_assets,
    page_media_marker,
)
from shared.services.chunks.page_lines import (
    insert_before_page_line,
    owned_page_text,
    page_end_line,
)
from shared.services.chunks.page_texts import PAGE_TEXTS_KEY
from shared.services.retrieval.agent_tools.registry import (
    READ_PAGE_IMAGE_BUDGET,
    READ_TEXT_CHAR_BUDGET,
    REF_ADDRESS_ONE_OF,
    REF_ADDRESS_RULE,
    Decision,
    ToolContext,
    ToolResult,
    register_tool,
)
from shared.services.retrieval.hydration.asset_inline import inline_assets_at_placeholders
from shared.services.retrieval.hydration.page_media import (
    inline_page_media,
    media_display,
    page_media_rows,
)
from shared.services.retrieval.hydration.assets import (
    enrich_rows_with_retrieval_asset_url,
)
from shared.services.retrieval.hydration.connected import hydrate_connected_target_rows
from shared.services.retrieval.hydration.evidence_compose import has_page_assets
from shared.services.retrieval.hydration.result_assembly import _image_display_content
from shared.services.chunks.time_ranges import format_time_ranges
from shared.services.retrieval.hydration.row_utils import (
    apply_matched_page_nums,
    coerce_page_nums,
    extract_page_nums,
    extract_time_ranges,
    is_unrefined_page,
    iter_connected_target_ids,
    normalize_chunk_type,
)
from shared.services.retrieval.search.visual_discovery import (
    light_unrefined_section_pages,
)
from shared.services.retrieval.page_location import PageLocation, load_page_locations
from shared.services.retrieval.hydration.table_grid import render_explore_table
from shared.services.retrieval.agent_tools.title_pages import (
    TitleAddress,
    TitlePages,
    load_title_pages,
)
from shared.services.retrieval.agent_tools.section_path_lookup import (
    resolve_section_path_anchor,
    section_path_anchor_filter,
    section_path_received,
    section_path_subtree_filter,
)
from shared.services.jobs.lifecycle.scope_enrichments import (
    promote_scopes_on_read,
)
from shared.services.retrieval.search.lexical_text import section_path_from_chunk_path

_SAME_AS_MARKER_RE = re.compile(r"\[SAME-AS (.+?) p(\d+)\]")
_BODY_CHUNK_TYPES = ("text", "page")
_LOCATE_HINT = (
    " Copy document_id and section_path or chunk_id exactly from a prior "
    "result row, or locate the section first with corpus.outline, "
    "corpus.grep, corpus.recall, or corpus.assets."
)
_NOT_RECEIVED_REASON = (
    "not in any earlier result you have received; results from calls in "
    "this same turn are not available yet"
)


def _with_locate_hint(reason: str) -> str:
    if _LOCATE_HINT.strip() in reason:
        return reason
    return reason + _LOCATE_HINT


def _ref_received(ctx: ToolContext, document_id: str, ref: dict[str, Any]) -> bool:
    if ctx.readable is None:
        return True
    chunk_id = str(ref.get("chunk_id") or "").strip()
    if chunk_id:
        return (document_id, chunk_id) in ctx.readable
    section_path = str(ref.get("section_path") or "").strip()
    return section_path_received(ctx.readable, document_id, section_path)


def _decided_chunks(
    ctx: ToolContext, document_id: str, chunk_ids: list[str]
) -> dict[str, Decision]:
    if ctx.decided is None:
        return {}
    return {
        chunk_id: ctx.decided[(document_id, chunk_id)]
        for chunk_id in chunk_ids
        if (document_id, chunk_id) in ctx.decided
    }


def _already_read_reason(decisions: list[Decision]) -> str:
    parts: list[str] = []
    for decision in dict.fromkeys(decisions):
        state = (
            f"picked as {decision.picked_handle}"
            if decision.picked_handle
            else "not picked"
        )
        parts.append(f"round {decision.read_round} ({state})")
    return f"already read in {', '.join(parts)}; cannot read again"


def _ref_status_line(entry: dict[str, Any]) -> str:
    if entry["status"] == "ok":
        omitted = entry.get("omitted_chunk_ids")
        tag = (
            f"[ok, {len(omitted)} already-read chunks omitted]" if omitted else "[ok]"
        )
        if entry.get("note"):
            tag = f"{tag} [note: {entry['note']}]"
    else:
        tag = f"[failed: {entry['reason']}]"
    return (
        f"{tag} document_id={entry['document_id']} "
        f"section_path={entry['section_path']} chunk_id={entry['chunk_id']}"
    )


def _section_belongs_to_resolved_path(
    section: DocumentSection,
    *,
    document_id: str,
    job_result_id: str,
    titles: TitlePages,
) -> bool:
    if section.document_id != document_id or section.job_result_id != job_result_id:
        return False
    if section.section_path == titles.section_path or section.section_path in titles.page_paths:
        return True
    return titles.with_descendants and section.section_path.startswith(
        f"{titles.section_path} / "
    )

def _narrow_to_shared_pages(row: dict[str, Any], pages: frozenset[int], *, title: str) -> None:
    """Show another title's refined row as only the ``pages`` that ``title`` shares with it.

    Its mounted assets belong to that other title, so they are left out. An old
    coarse row keeps those pages' text from ``page_texts``. Any other row gives
    each page's own text and video and audio lines, cut at its ``[PAGE <n>]``
    line; a page the row shows through a SAME-AS pointer, or a row refined
    before pages were marked, names the page instead.
    """
    original = str(row.get("content") or "")
    apply_matched_page_nums(row, sorted(pages))
    metadata = row["chunk_metadata"]
    metadata["connect_to"] = []
    row["shared_with_title"] = title
    if PAGE_TEXTS_KEY in metadata:
        return
    media = [
        asset
        for asset in normalize_page_media_assets(metadata.get(PAGE_MEDIA_ASSETS_KEY))
        if pages.intersection(asset["page_nums"])
    ]
    if PAGE_MEDIA_ASSETS_KEY in metadata:
        metadata[PAGE_MEDIA_ASSETS_KEY] = media
    segments: list[str] = []
    for page in sorted(pages):
        text = owned_page_text(original, page)
        if text is None:
            segments.append(_shared_page_line(page, str(row["section_path"])))
            continue
        segments.append("\n".join(part for part in (text, page_end_line(page)) if part))
    content = "\n\n".join(segments)
    # A page's media lines come with its text; one that sits on an earlier
    # page of the row joins the first shared page it is on.
    for asset in media:
        if f"asset:{asset['asset_id']}" in content:
            continue
        for page in sorted(pages.intersection(asset["page_nums"])):
            placed = insert_before_page_line(content, page, page_media_marker(asset))
            if placed is not None:
                content = placed
                break
    row["content"] = content


def _lookup_lit_pages(ctx: ToolContext, row: dict[str, Any]) -> list[int]:
    document_id = str(row.get("document_id") or "").strip()
    chunk_id = str(row.get("chunk_id") or "").strip()
    section_path = str(row.get("section_path") or "").strip()
    if ctx.lit_pages_by_chunk and document_id and chunk_id:
        pages = ctx.lit_pages_by_chunk.get((document_id, chunk_id))
        if pages:
            return list(pages)
    if ctx.lit_pages_by_path and document_id and section_path:
        pages = ctx.lit_pages_by_path.get((document_id, section_path))
        if pages:
            return list(pages)
    return []


async def _apply_unrefined_lit_pages(
    ctx: ToolContext, rows: list[dict[str, Any]]
) -> None:
    pending: list[dict[str, Any]] = []
    for row in rows:
        if normalize_chunk_type(row.get("chunk_type")) != "page":
            continue
        if not is_unrefined_page(row):
            continue
        if len(coerce_page_nums(extract_page_nums(row))) == 1:
            # The row is one page, so there is no page of it to pick.
            continue
        pages = _lookup_lit_pages(ctx, row)
        if pages:
            apply_matched_page_nums(row, pages)
            continue
        pending.append(row)
    if pending:
        await light_unrefined_section_pages(
            ctx.db,
            user_id=ctx.user_id,
            namespace=ctx.namespace,
            query=ctx.query,
            rows=pending,
            document_scope=ctx.document_scope,
            revision_pins=CorpusRevisionContext.get_pins(),
        )


def _page_numbers_line(row: dict[str, Any]) -> str:
    """The line naming the row's pages, which ``pages`` can ask images of."""
    pages = coerce_page_nums(extract_page_nums(row))
    return f"[Pages: {', '.join(str(page) for page in pages)}]" if pages else ""


def _own_text(
    row: dict[str, Any],
    rows_by_chunk_id: dict[str, dict[str, Any]],
    *,
    char_budget: int,
) -> str:
    """The row's text, with the tables, figures, video and audio it holds in place."""
    base_content = inline_page_media(
        str(row.get("content") or ""), row, rows_by_chunk_id
    )
    display = _explore_display_by_target(
        row,
        rows_by_chunk_id,
        char_budget=char_budget,
    )
    if not display:
        return base_content
    metadata = row.get("chunk_metadata") or row.get("metadata") or {}
    connections = (
        metadata.get("connect_to") if isinstance(metadata, dict) else None
    ) or []
    content, _embedded = inline_assets_at_placeholders(
        base_content,
        connections=connections if isinstance(connections, list) else [],
        display_by_target=display,
    )
    return content


def _compose_explore_text(
    row: dict[str, Any],
    rows_by_chunk_id: dict[str, dict[str, Any]],
    *,
    char_budget: int,
) -> str:
    """A row without page images: its text, or its page numbers when it has no text."""
    if (
        normalize_chunk_type(row.get("chunk_type")) == "page"
        and not str(row.get("content") or "").strip()
    ):
        return _page_numbers_line(row)
    return _own_text(row, rows_by_chunk_id, char_budget=char_budget)


def _explore_display_by_target(
    row: dict[str, Any],
    rows_by_chunk_id: dict[str, dict[str, Any]],
    *,
    char_budget: int,
) -> dict[str, str]:
    display: dict[str, str] = {}
    for target_id in iter_connected_target_ids(row):
        target_row = rows_by_chunk_id.get(target_id)
        if not target_row:
            continue
        target_type = normalize_chunk_type(target_row.get("chunk_type"))
        if target_type == "table":
            target_content = render_explore_table(
                target_row, char_budget=char_budget
            )
        elif target_type == "image":
            target_content = _image_display_content(target_row)
        else:
            continue
        if target_content:
            display[target_id] = target_content
    return display


def _is_http_image_url(url: str) -> bool:
    return url.startswith(("http://", "https://"))


def _page_image_urls(row: dict[str, Any]) -> dict[int, str | None]:
    """Each page of the row and its signed page image, None when it has none."""
    urls: dict[int, str | None] = {
        page: None for page in coerce_page_nums(extract_page_nums(row))
    }
    metadata = row.get("chunk_metadata") or row.get("metadata") or {}
    raw_assets = metadata.get("page_assets") if isinstance(metadata, dict) else None
    if isinstance(raw_assets, list):
        for item in raw_assets:
            if not isinstance(item, dict):
                continue
            pages = coerce_page_nums([item.get("page_num")])
            url = str(item.get("asset_url") or "").strip()
            if pages and pages[0] in urls and _is_http_image_url(url):
                urls[pages[0]] = url
    elif len(urls) == 1:
        # A one-page row without page assets carries its page image itself.
        url = str(row.get("asset_url") or "").strip()
        if _is_http_image_url(url):
            urls[next(iter(urls))] = url
    return urls


def _segments(
    row: dict[str, Any],
    rows_by_chunk_id: dict[str, dict[str, Any]],
    *,
    scanned: bool,
    include_assets: bool,
    char_budget: int,
) -> list[str]:
    """What the agent is given for one row.

    A row with page images of a scanned document is its summary and page
    numbers, then the video, audio, tables and figures on it. A row with page
    images of any other document is its own text, then its page numbers.
    Rows without page images are given as before.
    """
    chunk_type = normalize_chunk_type(row.get("chunk_type"))
    if chunk_type in _BODY_CHUNK_TYPES:
        if has_page_assets(row) and scanned:
            extras = (
                [
                    *(media_display(item) for item in page_media_rows(row, rows_by_chunk_id)),
                    *_explore_display_by_target(
                        row, rows_by_chunk_id, char_budget=char_budget
                    ).values(),
                ]
                if include_assets
                else []
            )
            metadata = row.get("chunk_metadata") or {}
            summary = str(metadata.get("summary") or "").strip()
            return [
                "\n".join(
                    part for part in (summary, _page_numbers_line(row), *extras) if part
                )
            ]
        if has_page_assets(row):
            text = (
                _own_text(row, rows_by_chunk_id, char_budget=char_budget)
                if include_assets
                else str(row.get("content") or "")
            )
            return [
                "\n".join(
                    part for part in (text, _page_numbers_line(row)) if part
                )
            ]
        return [
            _compose_explore_text(row, rows_by_chunk_id, char_budget=char_budget)
            if include_assets
            else (
                row.get("content")
                or (_page_numbers_line(row) if chunk_type == "page" else "")
            )
        ]
    if chunk_type == "table":
        return [render_explore_table(row, char_budget=char_budget)]
    if chunk_type == "image":
        return [_image_display_content(row)]
    return [str(row.get("content") or "")]


def _row_media_urls(row: dict[str, Any]) -> list[str]:
    """The image an image chunk is; page images come only for asked pages."""
    url = str(row.get("asset_url") or "").strip()
    if normalize_chunk_type(row.get("chunk_type")) == "image" and _is_http_image_url(url):
        return [url]
    return []


@dataclass(frozen=True)
class _Position:
    row: int
    segment: int
    offset: int


@dataclass(frozen=True)
class _Part:
    """The segments of one row in a read part; ``starts_row`` when the row begins here."""

    row: int
    segments: list[str]
    starts_row: bool


_CURSOR_RE = re.compile(r"^(\d+)-(\d+)-(\d+)-([0-9a-f]{64})$")
_READ_RESTART = (
    "read: invalid or stale cursor. Keep refs, mode and include_assets "
    "unchanged. If the document changed, read again without cursor."
)


def _read_digest(
    rows: list[dict[str, Any]], *, scanned: list[bool], include_assets: bool
) -> str:
    """What a cursor is valid for: the rows read, their pages, and how they are given."""
    key = [
        include_assets,
        [
            [str(row.get("chunk_id") or ""), coerce_page_nums(extract_page_nums(row)), is_scanned]
            for row, is_scanned in zip(rows, scanned, strict=True)
        ],
    ]
    return hashlib.sha256(json.dumps(key).encode()).hexdigest()


def _decode_cursor(
    cursor: str, *, digest: str, segments: list[list[str]]
) -> _Position | None:
    match = _CURSOR_RE.match(cursor)
    if match is None or match.group(4) != digest:
        return None
    position = _Position(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    if position.row >= len(segments) or position.segment >= len(segments[position.row]):
        return None
    return position if position.offset <= len(segments[position.row][position.segment]) else None


def _read_part(
    segments: list[list[str]], start: _Position
) -> tuple[list[_Part], _Position | None]:
    """The rows from ``start`` up to ``READ_TEXT_CHAR_BUDGET`` characters, and
    where the next part starts. Text longer than what is left ends this part
    inside it."""
    chars_left = READ_TEXT_CHAR_BUDGET
    parts: list[_Part] = []
    for row in range(start.row, len(segments)):
        first = start.segment if row == start.row else 0
        offset = start.offset if row == start.row else 0
        taken: list[str] = []
        for index in range(first, len(segments[row])):
            segment = segments[row][index]
            skip = offset if index == first else 0
            if chars_left == 0:
                if taken:
                    parts.append(_Part(row, taken, starts_row=first == 0 and offset == 0))
                return parts, _Position(row, index, skip)
            text = segment[skip : skip + chars_left]
            taken.append(text)
            chars_left -= len(text)
            if skip + len(text) < len(segment):
                parts.append(_Part(row, taken, starts_row=first == 0 and offset == 0))
                return parts, _Position(row, index, skip + len(text))
        parts.append(_Part(row, taken, starts_row=first == 0 and offset == 0))
    return parts, None


def _shared_page_line(page: int, owner_path: str) -> str:
    return f"(page {page} shared with section {owner_path})"


async def _place_shared_page_text(
    ctx: ToolContext,
    storage: CorpusStorage,
    rows: list[dict[str, Any]],
    *,
    source_file_name_by_doc: dict[str, str],
) -> None:
    """Replace each SAME-AS pointer with a line naming the section that keeps the page.

    The page's own text follows the line: from ``page_texts`` when that section
    is an old coarse row, else cut from its content at the page's ``[PAGE <n>]``
    line. A page without text, or one the section cannot give (refined before
    pages were marked), is the line alone.
    """
    found: dict[int, list[tuple[str, tuple[str, str, str, int]]]] = {}
    for index, row in enumerate(rows):
        if normalize_chunk_type(row.get("chunk_type")) != "page":
            continue
        document_id = str(row.get("document_id") or "")
        for match in _SAME_AS_MARKER_RE.finditer(str(row.get("content") or "")):
            owner_path = section_path_from_chunk_path(
                match.group(1), source_file_name=source_file_name_by_doc.get(document_id)
            )
            found.setdefault(index, []).append(
                (
                    match.group(0),
                    (document_id, str(row["job_result_id"]), owner_path, int(match.group(2))),
                )
            )
    if not found:
        return
    keys = {key for matches in found.values() for _marker, key in matches}
    chunk, section = storage.DocumentChunk, storage.DocumentSection
    owners = await ctx.db.execute(
        select(
            chunk.document_id,
            chunk.job_result_id,
            section.section_path,
            chunk.content,
            chunk.chunk_metadata[PAGE_TEXTS_KEY],
        )
        .join(section, section.section_id == chunk.section_id)
        .where(
            or_(
                *(
                    and_(
                        chunk.document_id == document_id,
                        chunk.job_result_id == job_result_id,
                        section.section_path == owner_path,
                    )
                    for document_id, job_result_id, owner_path in {
                        key[:3] for key in keys
                    }
                )
            ),
            chunk.chunk_type == "page",
            AdditiveVisibility.allowsFreshChunk(ctx.namespace),
        )
        .order_by(chunk.sort_order, chunk.id)
    )
    texts: dict[tuple[str, str, str, int], str] = {}
    for document_id, job_result_id, owner_path, content, entries in owners.all():
        owner = (str(document_id), str(job_result_id), owner_path)
        for key in keys:
            if key[:3] != owner or key in texts:
                continue
            text = (
                next(
                    (
                        str(entry.get("text") or "").strip()
                        for entry in entries
                        if isinstance(entry, dict) and entry.get("page_num") == key[3]
                    ),
                    None,
                )
                if isinstance(entries, list)
                else owned_page_text(str(content or ""), key[3])
            )
            if text:
                texts[key] = text
    for index, matches in found.items():
        content = str(rows[index].get("content") or "")
        for marker, key in matches:
            line = _shared_page_line(key[3], key[2])
            text = texts.get(key, "")
            content = content.replace(marker, f"{line}\n{text}" if text else line, 1)
        rows[index]["content"] = content



def _asked_page_images(
    refs: list[dict[str, Any]],
    rows: list[dict[str, Any]],
    refs_by_chunk: dict[tuple[str, str], set[int]],
) -> tuple[list[str], list[dict[str, Any]]]:
    """The page images of the pages each ref names, at most ``READ_PAGE_IMAGE_BUDGET``.

    A page shared by rows is given once. A page the ref's rows do not hold, or
    whose image is missing, is said so; pages over the limit are listed to be
    named again.
    """
    lines: list[str] = []
    images: list[dict[str, Any]] = []
    given: set[tuple[str, int]] = set()
    left_over: dict[str, list[int]] = {}
    for index, ref in enumerate(refs):
        asked = coerce_page_nums(ref.get("pages"))
        if not asked:
            continue
        document_id = str(ref.get("document_id") or "").strip()
        urls: dict[int, str | None] = {}
        for row in rows:
            if index in refs_by_chunk.get((str(row["document_id"]), str(row["chunk_id"])), set()):
                for page, url in _page_image_urls(row).items():
                    if urls.get(page) is None:
                        urls[page] = url
        for page in asked:
            if (document_id, page) in given:
                continue
            if page not in urls:
                lines.append(f"{document_id} page {page}: not in this section")
                continue
            url = urls[page]
            if url is None:
                lines.append(f"{document_id} page {page}: page image unavailable")
                continue
            if len(images) == READ_PAGE_IMAGE_BUDGET:
                left_over.setdefault(document_id, []).append(page)
                continue
            given.add((document_id, page))
            images.append({"document_id": document_id, "page": page, "url": url})
            lines.append(f"{document_id} page {page}: [Page image: {url}]")
    for document_id, pages in left_over.items():
        lines.append(
            f"{document_id} pages not given ({READ_PAGE_IMAGE_BUDGET} per call): "
            f"{', '.join(str(page) for page in pages)}; name them in pages again to see them"
        )
    return (["page images:", *(f"  {line}" for line in lines)] if lines else []), images


@register_tool(
    name="corpus.read",
    description=(
        "Read full content for sections (document_id + section_path) or "
        "chunks (document_id + chunk_id) that you already located. Copy "
        "both values exactly from a prior result row. A scanned "
        "document is shown as its summary and page numbers; any other "
        "document as its text and page numbers. To see pages as images, "
        "name them in the ref's pages. A "
        "page shared with another section is named as such. Images and "
        "tables the section contains are shown inline: small tables in "
        "full, large tables as row and column headers (then use "
        "corpus.query_table). Audio/video transcript chunks start with "
        "their [hh:mm:ss–hh:mm:ss] time range; cite it when answering. "
        "Each ref's outcome (ok, or failed with a reason) is reported "
        "separately. One call gives at most "
        f"{READ_TEXT_CHAR_BUDGET:,} characters; when more follows, the text "
        "shows nextCursor: pass it as cursor with the same refs, mode and "
        f"include_assets to read on. One call gives at most {READ_PAGE_IMAGE_BUDGET} "
        "page images; the pages left over are listed, to be named again."
    ),
    json_schema={
        "type": "object",
        "properties": {
            "refs": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "document_id": {
                            "type": "string",
                            "description": "Document that owns this section or chunk.",
                        },
                        "section_path": {
                            "type": "string",
                            "description": "Section to read. Omit when chunk_id is set.",
                        },
                        "chunk_id": {
                            "type": "string",
                            "description": "Chunk to read. Omit when section_path is set.",
                        },
                        "pages": {
                            "type": "array",
                            "items": {"type": "integer", "minimum": 1},
                            "minItems": 1,
                            "description": (
                                "Page numbers of this section or chunk to see as page images."
                            ),
                        },
                    },
                    "required": ["document_id"],
                    "oneOf": REF_ADDRESS_ONE_OF,
                    "additionalProperties": False,
                    "description": REF_ADDRESS_RULE,
                },
                "minItems": 1,
                "description": "Each ref needs document_id and exactly one of section_path or chunk_id.",
            },
            "mode": {
                "type": "string",
                "enum": ["self", "descendants"],
                "default": "self",
                "description": (
                    "'descendants' also reads every section under a "
                    "section_path ref; ignored for chunk_id refs."
                ),
            },
            "include_assets": {
                "type": "boolean",
                "default": True,
                "description": "Show the images and tables this section contains inline.",
            },
            "cursor": {
                "type": "string",
                "minLength": 1,
                "description": (
                    "Copy nextCursor from the previous read of the same refs, "
                    "mode and include_assets to read on."
                ),
            },
        },
        "required": ["refs"],
        "additionalProperties": False,
    },
)
async def read(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    corpusStorage: CorpusStorage = CorpusStorage.resolve_namespace(ctx.namespace)
    refs = args.get("refs")
    if not isinstance(refs, list) or not refs:
        return ToolResult(text="", error="read requires a non-empty refs list")
    mode = str(args.get("mode") or "self").strip().lower()
    if mode not in ("self", "descendants"):
        return ToolResult(text="", error=f"unsupported mode: {mode}")
    include_assets = bool(args.get("include_assets", True))
    cursor: str | None = args.get("cursor")
    char_budget = ctx.budget.max_chars

    document_ids = {
        str(ref.get("document_id") or "").strip() for ref in refs if ref.get("document_id")
    }
    documents = (
        (
            await ctx.db.execute(
                select(corpusStorage.Document)
                .where(corpusStorage.Document.document_id.in_(document_ids))
                .where(corpusStorage.Document.user_id == corpusStorage.resolve_owner(ctx.user_id))
                .where(corpusStorage.Document.namespace == ctx.namespace)
                .where(corpusStorage.Document.status == "active")
                .where(ctx.document_scope.predicate(corpusStorage.Document.document_id))
            )
        )
        .scalars()
        .all()
    )
    revision_by_doc = {
        d.document_id: revision for d in documents if (revision := CorpusRevisionContext.resolve_revision(d.document_id, d.current_job_result_id))
    }
    source_file_name_by_doc = {d.document_id: d.source_file_name or "" for d in documents}
    job_result_ids = sorted(set(revision_by_doc.values()))
    job_id_by_revision: dict[str, str] = {}
    raw_prefix_by_revision: dict[str, str | None] = {}
    # A revision parsed before the profile's scanned flag was kept reads as not scanned.
    scanned_revisions: set[str] = set()
    if job_result_ids:
        job_rows = await ctx.db.execute(
            select(
                JobResult.id, JobResult.job_id,
                JobResult.document_metadata["result_raw_prefix"].as_string(),
                JobResult.document_metadata["is_scanned"].as_boolean(),
            ).where(JobResult.id.in_(job_result_ids))
        )
        for revision_id, job_id, raw_prefix, is_scanned in job_rows.all():
            if revision_id and job_id:
                job_id_by_revision[str(revision_id)] = str(job_id)
                raw_prefix_by_revision[str(revision_id)] = raw_prefix
                if is_scanned:
                    scanned_revisions.add(str(revision_id))

    # One entry per input ref (by index), in call order — the per-ref
    # ok/failed signal this tool now surfaces instead of a single joined
    # error string. "pending" entries are finalized once section_job refs'
    # matched chunks are known, below.
    ref_status: list[dict[str, Any]] = [
        {
            "document_id": str(ref.get("document_id") or "").strip(),
            "section_path": str(ref.get("section_path") or "").strip() or None,
            "chunk_id": str(ref.get("chunk_id") or "").strip() or None,
            "status": "pending",
            "reason": None,
            "chunk_ids": [],
        }
        for ref in refs
    ]

    # The refs that read each chunk, for the pages they name.
    refs_by_chunk: dict[tuple[str, str], set[int]] = {}
    emit_items: list[tuple[str, Any]] = []
    for index, ref in enumerate(refs):
        document_id = str(ref.get("document_id") or "").strip()
        if not _ref_received(ctx, document_id, ref):
            ref_status[index]["status"] = "failed"
            ref_status[index]["reason"] = _NOT_RECEIVED_REASON
            continue
        job_result_id = revision_by_doc.get(document_id)
        if not job_result_id:
            ref_status[index]["status"] = "failed"
            ref_status[index]["reason"] = _with_locate_hint(
                f"unknown document_id: {document_id}"
            )
            continue
        chunk_id = str(ref.get("chunk_id") or "").strip()
        section_path = str(ref.get("section_path") or "").strip()
        source_file_name = source_file_name_by_doc.get(document_id, "")
        job_id = job_id_by_revision.get(job_result_id)

        if chunk_id:
            row = (
                await ctx.db.execute(
                    select(
                        corpusStorage.DocumentChunk,
                        corpusStorage.DocumentSection.section_path,
                        corpusStorage.DocumentSection.summary,
                    )
                    .select_from(corpusStorage.DocumentChunk)
                    .outerjoin(
                        corpusStorage.DocumentSection,
                        corpusStorage.DocumentSection.section_id == corpusStorage.DocumentChunk.section_id,
                    )
                    .where(corpusStorage.DocumentChunk.document_id == document_id)
                    .where(corpusStorage.DocumentChunk.job_result_id == job_result_id)
                    .where(corpusStorage.DocumentChunk.chunk_id == chunk_id)
                    .where(AdditiveVisibility.allowsFreshChunk(ctx.namespace))
                )
            ).first()
            if row is None:
                ref_status[index]["status"] = "failed"
                ref_status[index]["reason"] = _with_locate_hint(
                    f"unknown chunk_id: {chunk_id} in {document_id}"
                )
                continue
            chunk, resolved_section_path, section_summary = row
            decided = _decided_chunks(ctx, document_id, [chunk.chunk_id])
            if decided:
                ref_status[index]["status"] = "failed"
                ref_status[index]["reason"] = _already_read_reason(list(decided.values()))
                continue
            ref_status[index]["status"] = "ok"
            ref_status[index]["chunk_ids"] = [chunk.chunk_id]
            refs_by_chunk.setdefault((document_id, chunk.chunk_id), set()).add(index)
            emit_items.append(
                (
                    "chunk_rows",
                    [
                        {
                            "document_id": document_id,
                            "job_result_id": job_result_id,
                            "job_id": job_id,
                            "result_raw_prefix": raw_prefix_by_revision.get(job_result_id),
                            "source_file_name": source_file_name,
                            "chunk_id": chunk.chunk_id,
                            "enrichment_attempt_id": getattr(chunk, "enrichment_attempt_id", None),
                            "section_id": chunk.section_id,
                            "section_path": resolved_section_path,
                            "chunk_type": chunk.chunk_type,
                            "content": chunk.content,
                            "chunk_metadata": chunk.chunk_metadata or {},
                            "file_path": chunk.file_path,
                            "section_summary": str(section_summary or "").strip(),
                        }
                    ],
                )
            )
            continue

        if not section_path:
            ref_status[index]["status"] = "failed"
            ref_status[index]["reason"] = _with_locate_hint(
                f"ref for {document_id} needs section_path or chunk_id"
            )
            continue

        resolved_path, path_error = await resolve_section_path_anchor(
            ctx.db,
            document_id=document_id,
            job_result_id=job_result_id,
            section_path=section_path,
        )
        if path_error or not resolved_path:
            ref_status[index]["status"] = "failed"
            ref_status[index]["reason"] = _with_locate_hint(
                path_error or f"unknown section_path for {document_id}"
            )
            continue
        emit_items.append(
            (
                "section_job",
                {
                    "ref_index": index,
                    "document_id": document_id,
                    "job_result_id": job_result_id,
                    "resolved_path": resolved_path,
                    "source_file_name": source_file_name,
                    "job_id": job_id,
                    "result_raw_prefix": raw_prefix_by_revision.get(job_result_id),
                },
            )
        )

    section_jobs = [payload for kind, payload in emit_items if kind == "section_job"]
    title_pages = await load_title_pages(
        ctx.db,
        namespace=ctx.namespace,
        addresses=[
            TitleAddress(job["document_id"], job["job_result_id"], job["resolved_path"])
            for job in section_jobs
        ],
        with_descendants=mode == "descendants",
    )
    for job in section_jobs:
        job["titles"] = title_pages[
            TitleAddress(job["document_id"], job["job_result_id"], job["resolved_path"])
        ]
    section_matches: list[DocumentSection] = []
    batched_chunks: list[DocumentChunk] = []
    if section_jobs:
        path_clauses = []
        for job in section_jobs:
            titles: TitlePages = job["titles"]
            path_filter = (
                section_path_subtree_filter(titles.section_path, job["document_id"])
                if titles.with_descendants
                else section_path_anchor_filter(titles.section_path, job["document_id"])
            )
            path_clauses.append(
                and_(
                    corpusStorage.DocumentSection.document_id == job["document_id"],
                    corpusStorage.DocumentSection.job_result_id == job["job_result_id"],
                    or_(
                        path_filter,
                        corpusStorage.DocumentSection.section_path.in_(titles.page_paths),
                    ),
                )
            )
        section_matches = list(
            (
                await ctx.db.execute(
                    select(corpusStorage.DocumentSection).where(or_(*path_clauses))
                )
            )
            .scalars()
            .all()
        )
        section_ids = [section.section_id for section in section_matches]
        if section_ids:
            batched_chunks = list(
                (
                    await ctx.db.execute(
                        select(corpusStorage.DocumentChunk).where(
                            corpusStorage.DocumentChunk.document_id.in_(
                                {job["document_id"] for job in section_jobs}
                            ),
                            corpusStorage.DocumentChunk.job_result_id.in_(
                                {job["job_result_id"] for job in section_jobs}
                            ),
                            corpusStorage.DocumentChunk.section_id.in_(section_ids),
                            AdditiveVisibility.allowsFreshChunk(ctx.namespace),
                            # Body chunks only (text/page). image/table chunks share a
                            # section_id with whichever section happens to store them
                            # in the DB, which is not the same as belonging to that
                            # section; their real association is on the body chunk,
                            # resolved below via hydrate_connected_target_rows.
                            corpusStorage.DocumentChunk.chunk_type.in_(_BODY_CHUNK_TYPES),
                        ).order_by(
                            corpusStorage.DocumentChunk.sort_order,
                            corpusStorage.DocumentChunk.id,
                        )
                    )
                )
                .scalars()
                .all()
            )

    base_rows: list[dict[str, Any]] = []
    for kind, payload in emit_items:
        if kind == "chunk_rows":
            base_rows.extend(payload)
            continue
        job = payload
        ref_index = job["ref_index"]
        matched_ids = {
            section.section_id
            for section in section_matches
            if _section_belongs_to_resolved_path(
                section,
                document_id=job["document_id"],
                job_result_id=job["job_result_id"],
                titles=job["titles"],
            )
        }
        section_path_by_id = {
            section.section_id: section.section_path
            for section in section_matches
            if section.section_id in matched_ids
        }
        section_summary_by_id = {
            section.section_id: str(section.summary or "").strip()
            for section in section_matches
            if section.section_id in matched_ids
        }
        job_chunks = [
            chunk for chunk in batched_chunks if chunk.section_id in matched_ids
        ]
        decided = _decided_chunks(
            ctx, job["document_id"], [chunk.chunk_id for chunk in job_chunks]
        )
        if job_chunks and all(chunk.chunk_id in decided for chunk in job_chunks):
            ref_status[ref_index]["status"] = "failed"
            ref_status[ref_index]["reason"] = _already_read_reason(list(decided.values()))
            continue
        if decided:
            ref_status[ref_index]["omitted_chunk_ids"] = list(decided)
        job_chunk_ids: list[str] = []
        for chunk in batched_chunks:
            if chunk.section_id not in matched_ids or chunk.chunk_id in decided:
                continue
            job_chunk_ids.append(chunk.chunk_id)
            refs_by_chunk.setdefault((job["document_id"], chunk.chunk_id), set()).add(
                ref_index
            )
            base_rows.append(
                row := {
                    "document_id": job["document_id"],
                    "job_result_id": job["job_result_id"],
                    "job_id": job["job_id"],
                    "result_raw_prefix": job.get("result_raw_prefix"),
                    "source_file_name": job["source_file_name"],
                    "chunk_id": chunk.chunk_id,
                    "enrichment_attempt_id": getattr(chunk, "enrichment_attempt_id", None),
                    "section_id": chunk.section_id,
                    "section_path": (
                        section_path_by_id.get(chunk.section_id)
                        if chunk.section_id
                        else None
                    ),
                    "chunk_type": chunk.chunk_type,
                    "content": chunk.content,
                    "chunk_metadata": chunk.chunk_metadata or {},
                    "file_path": chunk.file_path,
                    "section_summary": section_summary_by_id.get(chunk.section_id, ""),
                }
            )
            if pages := job["titles"].shared_pages.get(row["section_path"]):
                _narrow_to_shared_pages(row, pages, title=job["resolved_path"])
        if job_chunk_ids:
            ref_status[ref_index]["status"] = "ok"
            ref_status[ref_index]["chunk_ids"] = job_chunk_ids
            if job["titles"].note is not None:
                ref_status[ref_index]["note"] = job["titles"].note
        elif job["titles"].unlocated is not None:
            ref_status[ref_index]["status"] = "failed"
            ref_status[ref_index]["reason"] = job["titles"].unlocated
        else:
            ref_status[ref_index]["status"] = "failed"
            ref_status[ref_index]["reason"] = _with_locate_hint(
                f"no body chunk found for {job['resolved_path']} in "
                f"{job['document_id']} (image/table-only or empty section)"
            )

    status_lines = [_ref_status_line(entry) for entry in ref_status]
    if not base_rows:
        return ToolResult(
            text="\n".join(status_lines),
            payload={"chunks": [], "refs": ref_status},
            error=(
                "read: every ref failed, nothing was read:\n"
                + "\n".join(status_lines)
            ),
        )

    await _apply_unrefined_lit_pages(ctx, base_rows)
    await _place_shared_page_text(
        ctx,
        corpusStorage,
        [
            row
            for row in base_rows
            if not (has_page_assets(row) and str(row["job_result_id"]) in scanned_revisions)
        ],
        source_file_name_by_doc=source_file_name_by_doc,
    )

    connected_rows: list[dict[str, Any]] = []
    if include_assets:
        connected_rows = await hydrate_connected_target_rows(
            db=ctx.db,
            rows=base_rows,
            exclude_document_ids=[],
            document_scope=ctx.document_scope,
            exclude_sections=[],
            revision_pins=CorpusRevisionContext.get_pins(),
        )
    enriched_rows = await enrich_rows_with_retrieval_asset_url(
        [*base_rows, *connected_rows],
        log_context="agent_tools.read",
    )
    rows_by_chunk_id = {
        str(row.get("chunk_id") or ""): row
        for row in enriched_rows
        if row.get("chunk_id")
    }
    base_ids = {str(row.get("chunk_id") or "") for row in base_rows}
    assembled = [row for row in enriched_rows if str(row.get("chunk_id") or "") in base_ids]
    scanned = [str(row["job_result_id"]) in scanned_revisions for row in assembled]
    # Table display downloads stored HTML with blocking calls; worker
    # threads keep them off the event loop.
    segments = [
        await asyncio.to_thread(
            _segments,
            row,
            rows_by_chunk_id,
            scanned=is_scanned,
            include_assets=include_assets,
            char_budget=char_budget,
        )
        for row, is_scanned in zip(assembled, scanned, strict=True)
    ]

    digest = _read_digest(assembled, scanned=scanned, include_assets=include_assets)
    start = _Position(0, 0, 0)
    if cursor is not None:
        position = _decode_cursor(cursor, digest=digest, segments=segments)
        if position is None:
            return ToolResult(text="", error=_READ_RESTART)
        start = position
    parts, following = _read_part(segments, start)
    next_cursor = (
        None
        if following is None
        else f"{following.row}-{following.segment}-{following.offset}-{digest}"
    )

    locations = await load_page_locations(
        ctx.db,
        [
            (assembled[part.row]["document_id"], assembled[part.row].get("section_path"))
            for part in parts
        ],
    )
    lines = ["refs:", *(f"  {line}" for line in status_lines)]
    if next_cursor is not None:
        lines.append(f"nextCursor={next_cursor}")
    chunks: list[dict[str, Any]] = []
    page_images: list[dict[str, Any]] = []
    media_urls: list[str] = []
    for part in parts:
        row = assembled[part.row]
        lines.append(
            f"### {row.get('source_file_name')} ({row.get('document_id')}) / "
            f"{row.get('section_path')} [{row.get('chunk_type')}]"
        )
        if location := locations.get((str(row["document_id"]), str(row.get("section_path")))):
            lines.append(location.label)
        if title := row.get("shared_with_title"):
            lines.extend(PageLocation(page, title).label for page in row["matched_page_nums"])
        if time_label := format_time_ranges(extract_time_ranges(row)):
            lines.append(time_label)
        body = "\n".join(part.segments)
        lines.append(body)
        chunks.append({**row, "content": body})
        if part.starts_row:
            media_urls.extend(_row_media_urls(row))
            if include_assets:
                for target_id in iter_connected_target_ids(row):
                    if target_row := rows_by_chunk_id.get(target_id):
                        media_urls.extend(_row_media_urls(target_row))

    if cursor is None:
        page_lines, page_images = _asked_page_images(refs, assembled, refs_by_chunk)
        lines.extend(page_lines)
        media_urls.extend(image["url"] for image in page_images)

    # Reading counts the rows this part gives, as the agent receives them.
    await promote_scopes_on_read(ctx.db, chunks, skip_locked_chunk_final=True)

    return ToolResult(
        text="\n".join(lines),
        payload={
            "chunks": chunks,
            "refs": ref_status,
            "nextCursor": next_cursor,
            "page_images": page_images,
        },
        refs=[
            {"document_id": row["document_id"], "chunk_id": row["chunk_id"]}
            for row in chunks
        ],
        media=[{"type": "image_url", "url": url} for url in dict.fromkeys(media_urls)],
    )
