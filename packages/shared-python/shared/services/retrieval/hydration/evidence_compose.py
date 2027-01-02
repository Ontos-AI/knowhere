"""Compose retrieval evidence parts from raw chunks and connected assets.

Text and standalone image/table chunks place table HTML and image bytes at
path placeholders. Unrefined page chunks emit only query-lit pages. Refined
page chunks emit the full node: content or summary, inlined charts, and page
images when the row has them. Page rows show their video and audio at the
marker lines, with link and transcript. Without images, each image and page
image keeps its place as a reference line instead of its bytes.
"""

from __future__ import annotations


import base64
import tempfile
from pathlib import Path
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock
from typing import Any

from loguru import logger

from shared.services.chunks.page_lines import strip_page_markers
from shared.services.chunks.section_names import chapter_names
from shared.services.retrieval.hydration.asset_inline import (
    remove_path_placeholders,
)
from shared.services.retrieval.hydration.page_media import inline_page_media
from shared.utils.chunk_refs import match_resource_path_ref
from shared.services.retrieval.hydration.row_utils import (
    coerce_page_nums,
    extract_matched_page_nums,
    extract_page_nums,
    is_unrefined_page,
    normalize_chunk_type,
    page_summary,
)
from shared.services.retrieval.hydration.table_grid import (
    TableDownloadError,
    load_table_html,
    project_table_for_query,
)
from shared.services.retrieval.search.lexical_text import split_section_path
from shared.services.retrieval.hydration.artifact_origin import resolve_artifact_raw_prefix
from shared.services.storage.result_storage import get_result_storage

_IMAGE_MEDIA_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".bmp": "image/bmp",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".heic": "image/heic",
    ".heif": "image/heif",
}


# Leave room for concurrent requests and the additional copies made by
# response serialization. A single merged chapter can contain a whole PDF.
_MAX_INLINE_BASE64_BYTES = 24 * 1024 * 1024


class _UseImageReference(Exception):
    """The original image is still available via the normal reference."""


class _ImageBudget:
    def __init__(self) -> None:
        self._remaining: int = _MAX_INLINE_BASE64_BYTES
        self._lock = Lock()

    def reserve(self, size: int) -> None:
        encoded_size = 4 * ((size + 2) // 3)
        with self._lock:
            if not self._remaining or encoded_size > self._remaining:
                self._remaining = 0
                raise _UseImageReference
            self._remaining -= encoded_size


_IMAGE_BUDGET: ContextVar[_ImageBudget | None] = ContextVar("image_budget", default=None)


@contextmanager
def limit_inline_images() -> Iterator[None]:
    """Share the response budget across the row downloads started by asyncio.to_thread."""
    token = _IMAGE_BUDGET.set(_ImageBudget())
    try:
        yield
    finally:
        _IMAGE_BUDGET.reset(token)


def compose_evidence_parts(
    row: dict[str, Any],
    rows_by_chunk_id: dict[str, dict[str, Any]],
    queried_tables: Mapping[tuple[str, str], str] | None = None,
    *,
    include_images: bool = True,
    query: str | None = None,
) -> list[dict[str, Any]]:
    chunk_type = normalize_chunk_type(row.get("chunk_type"))
    if chunk_type == "page":
        return _compose_page_parts(
            row,
            rows_by_chunk_id,
            queried_tables,
            include_images=include_images,
            query=query,
        )
    if chunk_type == "table":
        return _compose_standalone_table_parts(row, queried_tables, query=query)
    if chunk_type == "image":
        return _compose_standalone_image_parts(row, include_images=include_images)
    return _compose_text_parts(
        row,
        rows_by_chunk_id,
        queried_tables,
        include_images=include_images,
        query=query,
    )


def page_image_reference(asset: Mapping[str, Any]) -> str | None:
    """The line that names a page image in place of its bytes."""
    ref = (
        str(asset.get("asset_url") or "").strip()
        or str(asset.get("artifact_ref") or "").strip()
    )
    return f"[Page image: {ref}]" if ref else None


def image_reference(row: Mapping[str, Any]) -> str | None:
    """The line that names an image chunk in place of its bytes."""
    ref = (
        str(row.get("asset_url") or "").strip()
        or str(row.get("file_path") or "").strip()
    )
    return f"[Image: {ref}]" if ref else None


_GROUP_BODY_INDENT = "  "


def group_evidence_units(units: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group units by document and the chapter that directly holds ``section_path``.

    Each unit is ``document_id``, ``source_file_name``, ``section_path``,
    ``sort_order``, ``parts``, and ``kind`` (``read`` or ``outline``). A
    page-by-page unit also has ``page_location`` and is a group of its own.
    Outline units ignore ``section_path`` and ``sort_order``. A title names
    chapters and pages only (``section_names``): content held by the document
    itself is titled with the file alone.
    """
    documents: dict[str, dict[str, Any]] = {}
    for index, unit in enumerate(units):
        document = documents.setdefault(
            unit["document_id"], {"outlines": [], "reads": {}}
        )
        if unit["kind"] == "outline":
            document["outlines"].append(
                (f"[§ {unit['source_file_name']}]", [unit["parts"]])
            )
            continue
        location = unit.get("page_location") or _holding_chapter(unit["section_path"])
        title = " / ".join(part for part in (unit["source_file_name"], location) if part)
        group = document["reads"].setdefault(
            location, {"title": f"[§ {title}]", "members": []}
        )
        group["members"].append((unit["sort_order"], index, unit["parts"]))

    evidence: list[dict[str, Any]] = []
    group_number = 0
    for document in documents.values():
        read_groups = sorted(
            (
                (min(group["members"]), group["title"], sorted(group["members"]))
                for group in document["reads"].values()
            ),
            key=lambda item: item[0],
        )
        ordered = [*document["outlines"]] + [
            (title, [member[2] for member in members])
            for _first, title, members in read_groups
        ]
        for title, member_parts in ordered:
            if group_number:
                evidence.append(_text_part("\n"))
            group_number += 1
            evidence.append(_text_part(f"[E{group_number}] {title}"))
            for parts in member_parts:
                evidence.extend(_indent_member_part(part) for part in parts)
    return evidence


def _holding_chapter(section_path: str) -> str:
    """The direct parent of ``section_path``, or its own chapter at the top; empty for the document."""
    parts = split_section_path(section_path)
    return " / ".join(chapter_names(parts[:-1] if len(parts) > 1 else parts))


def _indent_member_part(part: dict[str, Any]) -> dict[str, Any]:
    if part["type"] != "text":
        return part
    return {
        "type": "text",
        "text": "".join(
            (_GROUP_BODY_INDENT + line if line.strip() else line)
            for line in part["text"].splitlines(keepends=True)
        ),
    }


def _compose_page_parts(
    row: dict[str, Any],
    rows_by_chunk_id: dict[str, dict[str, Any]],
    queried_tables: Mapping[tuple[str, str], str] | None = None,
    *,
    include_images: bool,
    query: str | None = None,
) -> list[dict[str, Any]]:
    if is_unrefined_page(row):
        return _compose_unrefined_page_parts(
            row, rows_by_chunk_id, include_images=include_images
        )
    return _compose_refined_page_parts(
        row,
        rows_by_chunk_id,
        queried_tables,
        include_images=include_images,
        query=query,
    )


def _compose_unrefined_page_parts(
    row: dict[str, Any],
    rows_by_chunk_id: dict[str, dict[str, Any]],
    *,
    include_images: bool,
) -> list[dict[str, Any]]:
    parts: list[dict[str, Any]] = []
    raw_text = inline_page_media(
        str(row.get("content") or ""), row, rows_by_chunk_id
    ).strip()
    if raw_text:
        parts.append(_text_part(raw_text))
    matched = extract_matched_page_nums(row)
    pages = matched or coerce_page_nums(extract_page_nums(row))
    images, warning = (
        _page_image_parts(row, pages, include_images=include_images)
        if pages
        else ([], None)
    )
    if images:
        parts.extend(images)
    elif not parts:
        parts.append(
            _text_part(f"Page image unavailable: {warning or 'missing page image'}")
        )
    return parts


def _compose_refined_page_parts(
    row: dict[str, Any],
    rows_by_chunk_id: dict[str, dict[str, Any]],
    queried_tables: Mapping[tuple[str, str], str] | None,
    *,
    include_images: bool,
    query: str | None = None,
) -> list[dict[str, Any]]:
    parts: list[dict[str, Any]] = []
    # A page without text keeps only its [PAGE <n>] line.
    has_text = bool(strip_page_markers(str(row.get("content") or "")))
    summary = page_summary(row)
    if has_text:
        if summary:
            parts.append(_text_part(summary))
        parts.extend(
            _compose_text_parts(
                row,
                rows_by_chunk_id,
                queried_tables,
                include_images=include_images,
                query=query,
            )
        )
    else:
        if summary:
            parts.append(_text_part(summary))
        parts.extend(
            _connected_asset_parts(
                row,
                rows_by_chunk_id,
                queried_tables,
                include_images=include_images,
                query=query,
            )
        )
    if has_page_assets(row):
        page_nums = coerce_page_nums(extract_page_nums(row))
        images, warning = _page_image_parts(
            row, page_nums, include_images=include_images
        )
        if not images and warning:
            images = [_text_part(f"Page image unavailable: {warning}")]
        parts.extend(_without_duplicate_page_images(parts, images))
    if not parts:
        parts.append(_text_part("Page image unavailable: missing page image"))
    return parts


def has_page_assets(row: dict[str, Any]) -> bool:
    """Whether the row was published with page images (DOCX baseline rows are not)."""
    metadata = row.get("chunk_metadata") or row.get("metadata") or {}
    return isinstance(metadata, dict) and bool(metadata.get("page_assets"))


def _without_duplicate_page_images(
    existing: list[dict[str, Any]],
    page_images: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    emitted = {
        (part.get("media_type"), part.get("data"))
        for part in existing
        if part.get("type") == "image" and part.get("data")
    }
    kept: list[dict[str, Any]] = []
    for part in page_images:
        if part.get("type") == "image":
            key = (part.get("media_type"), part.get("data"))
            if part.get("data") and key in emitted:
                continue
        kept.append(part)
    return kept


def _page_image_parts(
    row: dict[str, Any],
    page_nums: list[int],
    *,
    include_images: bool,
) -> tuple[list[dict[str, Any]], str | None]:
    """The page images of ``page_nums`` (or of the row's pages), and the last reason one was unavailable."""
    parts: list[dict[str, Any]] = []
    last_warning: str | None = None
    assets, missing_reason = _index_page_assets(row, page_nums)
    if not assets:
        # An entire chapter can lack images. Report the missing pages together.
        _warn_skipped(row, "image", f"{missing_reason} pages={len(page_nums)}")
        return [], missing_reason
    for page_num in page_nums or [None]:
        asset = assets.get(page_num) if page_num is not None else None
        if asset is None:
            _warn_skipped(row, "image", missing_reason)
            last_warning = missing_reason
            continue
        image, warning = _try_read_page_image(row, asset=asset, include_images=include_images)
        if image is not None:
            parts.append(image)
        elif warning:
            last_warning = warning
    return parts, last_warning


def _connected_asset_parts(
    row: dict[str, Any],
    rows_by_chunk_id: dict[str, dict[str, Any]],
    queried_tables: Mapping[tuple[str, str], str] | None,
    *,
    include_images: bool,
    query: str | None = None,
) -> list[dict[str, Any]]:
    parts: list[dict[str, Any]] = []
    tables, images = _embed_targets(row, rows_by_chunk_id)
    for _target_id, target_row, _ref in tables:
        html = _resolve_table_html(target_row, queried_tables, query=query)
        if html:
            parts.append(_text_part(f"\n{html}\n"))
    for _target_id, target_row, _ref in images:
        image = _try_read_image(target_row, include_images=include_images)
        if image is not None:
            parts.append(image)
    return parts


def _compose_standalone_table_parts(
    row: dict[str, Any],
    queried_tables: Mapping[tuple[str, str], str] | None = None,
    *,
    query: str | None = None,
) -> list[dict[str, Any]]:
    html = _resolve_table_html(row, queried_tables, query=query)
    if html is None:
        return []
    return [_text_part(f"\n{html}\n")]


def _compose_standalone_image_parts(
    row: dict[str, Any],
    *,
    include_images: bool,
) -> list[dict[str, Any]]:
    parts: list[dict[str, Any]] = []
    description = str(row.get("content") or "").strip()
    if description:
        parts.append(_text_part(description))
    image = _try_read_image(row, include_images=include_images)
    if image is not None:
        parts.append(image)
    return parts


def _compose_text_parts(
    row: dict[str, Any],
    rows_by_chunk_id: dict[str, dict[str, Any]],
    queried_tables: Mapping[tuple[str, str], str] | None = None,
    *,
    include_images: bool,
    query: str | None = None,
) -> list[dict[str, Any]]:
    content = inline_page_media(str(row.get("content") or ""), row, rows_by_chunk_id)
    tables, images = _embed_targets(row, rows_by_chunk_id)
    for _target_id, target_row, ref in tables:
        # Reading a table can download it, so find its place in the text first.
        placeholder = match_resource_path_ref(content, ref)
        if placeholder is None:
            _warn_skipped(target_row, "table", "placeholder not found")
            continue
        html = _resolve_table_html(target_row, queried_tables, query=query)
        replacement = "" if html is None else f"\n{html}\n"
        content = content[: placeholder.start()] + replacement + content[placeholder.end() :]
    parts: list[dict[str, Any]] = []
    remaining = content
    unused = list(images)
    while unused:
        match = _earliest_image_placeholder(remaining, unused)
        if match is None:
            _warn_skipped(unused[0][1], "image", "placeholder not found")
            unused.pop(0)
            continue
        before, after, target_row = match
        if before:
            parts.append(_text_part(before))
        image = _try_read_image(target_row, include_images=include_images)
        if image is not None:
            if parts and parts[-1]["type"] == "text":
                parts[-1]["text"] += "\n"
            else:
                parts.append(_text_part("\n"))
            parts.append(image)
            parts.append(_text_part("\n"))
        remaining = after
        unused = [item for item in unused if item[1] is not target_row]
    if remaining:
        parts.append(_text_part(remaining))
    cleaned: list[dict[str, Any]] = []
    for part in parts:
        cleaned_part = _clean_text_part(part)
        if not _is_empty_text_part(cleaned_part):
            cleaned.append(cleaned_part)
    return cleaned


def _embed_targets(
    row: dict[str, Any],
    rows_by_chunk_id: dict[str, dict[str, Any]],
) -> tuple[
    list[tuple[str, dict[str, Any], str]],
    list[tuple[str, dict[str, Any], str]],
]:
    tables: list[tuple[str, dict[str, Any], str]] = []
    images: list[tuple[str, dict[str, Any], str]] = []
    for item in _connections(row):
        if item.get("relation") != "embeds":
            continue
        target_id = str(item.get("target") or "").strip()
        ref = str(item.get("ref") or "").strip()
        target_row = rows_by_chunk_id.get(target_id)
        if not target_id or not ref or target_row is None:
            continue
        target_type = normalize_chunk_type(target_row.get("chunk_type"))
        if target_type == "table":
            tables.append((target_id, target_row, ref))
        elif target_type == "image":
            images.append((target_id, target_row, ref))
    return tables, images


def _connections(row: dict[str, Any]) -> list[dict[str, Any]]:
    metadata = row.get("chunk_metadata") or row.get("metadata") or {}
    if not isinstance(metadata, dict):
        return []
    connections = metadata.get("connect_to") or []
    if not isinstance(connections, list):
        return []
    return [item for item in connections if isinstance(item, dict)]


def _earliest_image_placeholder(
    text: str,
    images: list[tuple[str, dict[str, Any], str]],
) -> tuple[str, str, dict[str, Any]] | None:
    best: tuple[int, int, dict[str, Any]] | None = None
    for _target_id, target_row, ref in images:
        match = match_resource_path_ref(text, ref)
        if match is None:
            continue
        index = match.start()
        length = match.end() - match.start()
        if (
            best is None
            or index < best[0]
            or (index == best[0] and length > best[1])
        ):
            best = (index, length, target_row)
    if best is None:
        return None
    index, length, target_row = best
    return text[:index], text[index + length :], target_row


def _resolve_table_html(
    row: dict[str, Any],
    queried_tables: Mapping[tuple[str, str], str] | None = None,
    *,
    query: str | None = None,
) -> str | None:
    html = _try_read_table_html(row, queried_tables)
    if html is None or not query:
        return html
    if queried_tables is not None:
        key = (str(row.get("document_id") or ""), str(row.get("chunk_id") or ""))
        if key in queried_tables:
            return html
    return project_table_for_query(html, query, row=row)


def _try_read_table_html(
    row: dict[str, Any],
    queried_tables: Mapping[tuple[str, str], str] | None = None,
) -> str | None:
    if queried_tables is not None:
        key = (str(row.get("document_id") or ""), str(row.get("chunk_id") or ""))
        if key in queried_tables:
            return queried_tables[key].strip()
    try:
        html = load_table_html(row).strip()
    except TableDownloadError as exc:
        _warn_skipped(row, "table", str(exc))
        return None
    if html:
        return html
    _warn_skipped(row, "table", "missing table HTML")
    return None


def _try_read_image(
    row: dict[str, Any],
    *,
    include_images: bool,
) -> dict[str, Any] | None:
    if include_images:
        artifact = str(row.get("file_path") or "").strip()
        try:
            return _try_read_image_artifact(row, artifact, media_type=_media_type_from_path(artifact))
        except _UseImageReference:
            pass
    reference = image_reference(row)
    if reference is None:
        _warn_skipped(row, "image", "missing artifact")
        return None
    return _text_part(reference)


def _try_read_page_image(
    row: dict[str, Any],
    *,
    asset: dict[str, Any],
    include_images: bool,
) -> tuple[dict[str, Any] | None, str | None]:
    if include_images:
        artifact = str(asset.get("artifact_ref") or "").strip()
        media_type = (
            str(asset.get("content_type") or "").split(";", 1)[0].strip()
            or _media_type_from_path(artifact)
        )
        try:
            image = _try_read_image_artifact(row, artifact, media_type=media_type)
            if image is None:
                return None, "could not read page image"
            return image, None
        except _UseImageReference:
            pass
    reference = page_image_reference(asset)
    if reference is None:
        _warn_skipped(row, "image", "missing artifact")
        return None, "could not read page image"
    return _text_part(reference), None


def _try_read_image_artifact(
    row: dict[str, Any],
    artifact: str,
    *,
    media_type: str,
) -> dict[str, Any] | None:
    job_id = str(row.get("job_id") or "").strip()
    budget = _IMAGE_BUDGET.get()
    if budget is not None:
        budget.reserve(0)
    storage = get_result_storage()
    normalized = storage.normalize_artifact_ref(artifact)
    if not job_id or not normalized:
        _warn_skipped(row, "image", "missing artifact")
        return None
    try:
        # The download lands in a directory removed once the bytes are read.
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = storage.download_raw_to_temp(
                **resolve_artifact_raw_prefix(row, normalized, storage=storage),
                job_id=job_id,
                relative_path=normalized,
                suffix=Path(normalized).suffix or ".bin",
                temp_dir=temp_dir,
            )
            if budget is not None:
                budget.reserve(Path(temp_path).stat().st_size)
            body = Path(temp_path).read_bytes()
    except _UseImageReference:
        raise
    except Exception as exc:
        _warn_skipped(row, "image", str(exc))
        return None
    if not body:
        _warn_skipped(row, "image", "empty image bytes")
        return None
    return {
        "type": "image",
        "media_type": media_type,
        "data": base64.b64encode(body).decode("ascii"),
    }


def _index_page_assets(
    row: dict[str, Any], page_nums: list[int]
) -> tuple[dict[int, dict[str, Any]], str]:
    """Keep the first image for each page, independent of the requested page order."""
    metadata = row.get("chunk_metadata") or row.get("metadata") or {}
    assets = metadata.get("page_assets") if isinstance(metadata, dict) else None
    if not isinstance(assets, list):
        return {}, "missing page image"
    by_page: dict[int, dict[str, Any]] = {}
    has_candidate = False
    for item in assets:
        if not isinstance(item, dict):
            continue
        has_candidate = True
        pages = coerce_page_nums([item.get("page_num")])
        if pages:
            by_page.setdefault(pages[0], item)
    if not has_candidate:
        return {}, "missing page image"
    if not page_nums and not extract_page_nums(row):
        return {}, "missing page number"
    return by_page, "page image does not match this page"


def _media_type_from_path(path: str) -> str:
    suffix = Path(path).suffix.lower()
    return _IMAGE_MEDIA_TYPES.get(suffix, "application/octet-stream")


def _text_part(text: str) -> dict[str, Any]:
    return {"type": "text", "text": text}


def _clean_text_part(part: dict[str, Any]) -> dict[str, Any]:
    if part.get("type") != "text":
        return part
    return {"type": "text", "text": remove_path_placeholders(str(part.get("text") or ""))}


def _is_empty_text_part(part: dict[str, Any]) -> bool:
    return part.get("type") == "text" and not str(part.get("text") or "")


def _warn_skipped(row: dict[str, Any], kind: str, reason: str) -> None:
    logger.warning(
        "retrieval: skipped unreachable evidence asset type={} ref={} asset_url={} source_path={} reason={}",
        kind,
        row.get("chunk_id"),
        row.get("asset_url"),
        row.get("file_path"),
        reason,
    )
