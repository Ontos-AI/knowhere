from __future__ import annotations

from shared.core.retrieval_timing import measure_stage
from shared.services.chunks.page_lines import strip_page_markers
from shared.services.retrieval.document_scope import DocumentScope

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from shared.services.retrieval.hydration.assets import sign_page_media_rows
from shared.services.retrieval.hydration.connected import hydrate_connected_target_rows
from shared.services.retrieval.hydration.evidence_compose import (
    compose_evidence_parts,
    image_reference,
    limit_inline_images,
)
from shared.services.retrieval.hydration.page_media import page_media_rows
from shared.services.retrieval.hydration.row_utils import (
    extract_page_nums,
    extract_time_ranges,
    filter_excluded_rows,
    is_unrefined_page,
    iter_connected_target_ids,
    normalize_chunk_type,
    page_summary,
    with_lit_pages,
)
from shared.services.retrieval.page_location import load_page_locations
from shared.services.retrieval.read_connection import release_read_connection


@dataclass(frozen=True)
class RetrievalResultRows:
    primary: list[dict[str, Any]]
    connected: list[dict[str, Any]]


@measure_stage("load_rows")
async def load_retrieval_result_rows(
    *,
    db: AsyncSession | None,
    rows: list[dict[str, Any]],
    exclude_document_ids: list[str],
    exclude_sections: list[dict[str, str]],
    document_scope: DocumentScope,
    revision_pins: Mapping[str, str] | None,
) -> RetrievalResultRows:
    primary = filter_excluded_rows(
        rows,
        exclude_document_ids=exclude_document_ids,
        exclude_sections=exclude_sections,
        document_scope=document_scope,
    )
    connected = await hydrate_connected_target_rows(
        db=db,
        rows=primary,
        exclude_document_ids=exclude_document_ids,
        exclude_sections=exclude_sections,
        document_scope=document_scope,
        revision_pins=revision_pins,
    )
    if db is not None:
        primary = await _with_page_locations(db, primary)
    return RetrievalResultRows(
        primary=primary, connected=await sign_page_media_rows(connected)
    )


async def _with_page_locations(
    db: AsyncSession, rows: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Add ``page_location``, the text an evidence title shows, to the page-by-page rows."""
    locations = await load_page_locations(
        db, [(row.get("document_id"), row.get("section_path")) for row in rows]
    )
    located: list[dict[str, Any]] = []
    for row in rows:
        location = locations.get((str(row.get("document_id")), str(row.get("section_path"))))
        located.append({**row, "page_location": location.label} if location else row)
    return located


@measure_stage("assemble")
async def assemble_retrieval_results(
    *,
    db: AsyncSession | None = None,
    rows: list[dict[str, Any]],
    exclude_document_ids: list[str],
    exclude_sections: list[dict[str, str]],
    document_scope: DocumentScope = DocumentScope(),
    allowed_chunk_types: set[str] | None = None,
    revision_pins: Mapping[str, str] | None = None,
    queried_tables: Mapping[tuple[str, str], str] | None = None,
    loaded_rows: RetrievalResultRows | None = None,
    include_images: bool = True,
    query: str | None = None,
) -> list[dict[str, Any]]:
    if loaded_rows is None:
        loaded_rows = await load_retrieval_result_rows(
            db=db,
            rows=rows,
            exclude_document_ids=exclude_document_ids,
            exclude_sections=exclude_sections,
            document_scope=document_scope,
            revision_pins=revision_pins,
        )
    await release_read_connection(db)
    rows_by_build: dict[str | None, dict[str, dict[str, Any]]] = {}
    for row in [*loaded_rows.primary, *loaded_rows.connected]:
        if row.get('chunk_id'):
            rows_by_build.setdefault(row.get('build_id'), {})[str(row['chunk_id'])] = row
    filtered_rows = [
        with_lit_pages(row)
        for row in _filter_rows_by_allowed_chunk_types(
            loaded_rows.primary,
            allowed_chunk_types=allowed_chunk_types,
            rows_by_build=rows_by_build,
        )
    ]

    embedded_targets: set[tuple[str | None, str]] = set()
    for row in filtered_rows:
        build_id: str | None = row.get('build_id')
        for target_id in iter_connected_target_ids(row):
            if target_id in rows_by_build.get(build_id, {}):
                embedded_targets.add((build_id, target_id))

    selected = [
        row for row in filtered_rows if (row.get("build_id"), row.get("chunk_id")) not in embedded_targets
    ]
    prepared: list[tuple[dict[str, Any], dict[str, Any], str, str | None]] = []
    for row in selected:
        build_id: str | None = row.get('build_id')
        assembled_row = dict(row)
        base_content = str(row.get('content') or '')
        chunk_type = normalize_chunk_type(row.get('chunk_type'))
        if chunk_type == 'page':
            if is_unrefined_page(row):
                assembled_row['content'] = base_content
                assembled_row['content_source'] = (
                    'raw' if base_content.strip() else 'page_image'
                )
            elif strip_page_markers(base_content):
                assembled_row['content'] = base_content
                assembled_row['content_source'] = 'content'
            else:
                assembled_row['content'] = ''
                assembled_row['content_source'] = 'summary'
            page_nums = extract_page_nums(assembled_row)
            if page_nums is not None:
                assembled_row['page_nums'] = page_nums
        else:
            assembled_row['content'] = base_content
            assembled_row['content_source'] = 'content'
        time_ranges = extract_time_ranges(assembled_row)
        if time_ranges is not None:
            assembled_row['time_ranges'] = time_ranges
        prepared.append((assembled_row, row, chunk_type, build_id))

    # Composing evidence downloads table HTML and image bytes from object
    # storage with blocking calls; worker threads keep them off the event loop
    # so concurrent requests are not stalled, and let rows download together.
    with limit_inline_images():
        composed_parts = await asyncio.gather(
            *(
                asyncio.to_thread(
                    compose_evidence_parts,
                    assembled_row,
                    rows_by_build.get(build_id, {}),
                    queried_tables=queried_tables,
                    include_images=include_images,
                    query=query,
                )
                for assembled_row, _row, _chunk_type, build_id in prepared
            )
        )

    assembled: list[dict[str, Any]] = []
    emitted_media: set[tuple[str | None, str]] = set()
    for (assembled_row, row, chunk_type, build_id), composed in zip(
        prepared, composed_parts, strict=True
    ):
        assembled_row['composed'] = composed
        if (
            chunk_type == 'page'
            and assembled_row.get('content_source') == 'summary'
            and not str(assembled_row.get('content') or '').strip()
        ):
            assembled_row['content'] = page_summary(row)
        assembled.append(assembled_row)
        if chunk_type == 'page':
            # The page's evidence already shows its media; results list them
            # after the page, scored as the page, with no evidence of their own.
            for media_row in page_media_rows(row, rows_by_build.get(build_id, {})):
                media_key = (build_id, str(media_row.get('chunk_id') or ''))
                if media_key in emitted_media:
                    continue
                emitted_media.add(media_key)
                assembled.append(_media_result_row(media_row, score=row.get('score')))
    return assembled


def _media_result_row(media_row: dict[str, Any], *, score: object) -> dict[str, Any]:
    result_row = dict(media_row)
    result_row['score'] = score
    result_row['content_source'] = 'content'
    result_row['composed'] = []
    time_ranges = extract_time_ranges(result_row)
    if time_ranges is not None:
        result_row['time_ranges'] = time_ranges
    return result_row


def _filter_rows_by_allowed_chunk_types(
    rows: list[dict[str, Any]],
    *,
    allowed_chunk_types: set[str] | None,
    rows_by_build: Mapping[str | None, Mapping[str, dict[str, Any]]],
) -> list[dict[str, Any]]:
    if allowed_chunk_types is None:
        return rows

    return [
        row
        for row in rows
        if normalize_chunk_type(row.get('chunk_type')) in allowed_chunk_types
        or any(
            normalize_chunk_type(rows_by_build.get(row.get('build_id'), {}).get(target_id, {}).get('chunk_type'))
            in allowed_chunk_types
            for target_id in iter_connected_target_ids(row)
        )
    ]


def _image_display_content(row: dict[str, Any]) -> str:
    reference = image_reference(row)
    description = str(row.get('content') or '').strip()
    lines: list[str] = []
    if reference:
        lines.append(reference)
    elif description:
        lines.append('[Image description]')
    if description:
        lines.extend(line for line in description.split('\n') if line.strip())
    return '\n'.join(lines)
