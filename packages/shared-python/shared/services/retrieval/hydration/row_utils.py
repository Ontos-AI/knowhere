from __future__ import annotations

from shared.services.chunks.chunk_connections import (
    FORWARD_RELATIONS,
    RELATION_RELATED,
)
from shared.services.chunks.page_texts import narrow_to_pages
from shared.services.retrieval.document_scope import DocumentScope

from typing import Any

from shared.services.retrieval.search.section_filters import is_excluded_section

MEDIA_CHUNK_TYPES = {'image', 'table'}
PUBLIC_RESULT_FIELDS = {
    'job_result_id',
    'chunk_id',
    'chunk_type',
    'content',
    'content_source',
    'score',
    'page_similarity',
    'importance',
    'asset_url',
    'source_chunk_path',
    'file_path',
}
PUBLIC_SOURCE_FIELDS = {
    'document_id', 'source_file_name', 'section_path', 'page_nums', 'time_ranges',
    'job_result_id',
}

ReferenceLookupKey = tuple[str, str, str, str]


def normalize_chunk_type(raw: object) -> str:
    return str(raw or '').strip().split('\n', 1)[0].lower()


def is_media_chunk(row: dict[str, Any]) -> bool:
    return normalize_chunk_type(row.get('chunk_type')) in MEDIA_CHUNK_TYPES


UNREFINED_PAGE_STATES = frozenset({'text', 'coarse', 'queued'})


def coerce_page_nums(value: object) -> list[int]:
    if isinstance(value, list):
        raw_values = value
    elif value is None:
        raw_values = []
    else:
        raw_values = str(value).split(',')

    pages: list[int] = []
    for item in raw_values:
        try:
            page = int(str(item).strip())
        except (TypeError, ValueError):
            continue
        if page not in pages:
            pages.append(page)
    return pages


def extract_page_nums(row: dict[str, Any]) -> list[int] | None:
    metadata = row.get('chunk_metadata') or row.get('metadata') or {}
    if not isinstance(metadata, dict):
        return None
    page_nums = metadata.get('page_nums')
    return page_nums if isinstance(page_nums, list) else None


def extract_time_ranges(row: dict[str, Any]) -> list[Any] | None:
    metadata = row.get('chunk_metadata') or row.get('metadata') or {}
    if not isinstance(metadata, dict):
        return None
    time_ranges = metadata.get('time_ranges')
    return time_ranges if isinstance(time_ranges, list) else None


def extract_matched_page_nums(row: dict[str, Any]) -> list[int]:
    return coerce_page_nums(row.get('matched_page_nums'))


def is_unrefined_page(row: dict[str, Any]) -> bool:
    return page_enrichment_state(row) in UNREFINED_PAGE_STATES


def apply_matched_page_nums(row: dict[str, Any], pages: list[int]) -> None:
    matched = coerce_page_nums(pages)
    row['matched_page_nums'] = matched
    row['page_nums'] = matched
    metadata = row.get('chunk_metadata') or row.get('metadata') or {}
    metadata = dict(metadata) if isinstance(metadata, dict) else {}
    if row.get("uses_additive_visibility"):
        row.setdefault("original_page_nums", coerce_page_nums(metadata.get("page_nums")))
    metadata['page_nums'] = matched
    raw_assets = metadata.get('page_assets')
    if isinstance(raw_assets, list):
        assets_by_page: dict[int, dict[str, Any]] = {}
        for item in raw_assets:
            if not isinstance(item, dict):
                continue
            page = coerce_page_nums([item.get('page_num')])
            if page:
                assets_by_page[page[0]] = item
        metadata['page_assets'] = [
            assets_by_page[page] for page in matched if page in assets_by_page
        ]
    lit_content = narrow_to_pages(metadata, matched)
    if lit_content is not None:
        row['content'] = lit_content
    row['chunk_metadata'] = metadata
    if isinstance(row.get('metadata'), dict) or 'metadata' in row:
        row['metadata'] = metadata


def with_lit_pages(row: dict[str, Any]) -> dict[str, Any]:
    """An unrefined page row narrowed to the pages the query lit; others as is."""
    if normalize_chunk_type(row.get('chunk_type')) != 'page' or not is_unrefined_page(row):
        return row
    matched = extract_matched_page_nums(row)
    if not matched:
        return row
    narrowed = dict(row)
    apply_matched_page_nums(narrowed, matched)
    return narrowed


def page_summary(row: dict[str, Any]) -> str:
    metadata = row.get('chunk_metadata') or row.get('metadata') or {}
    if not isinstance(metadata, dict):
        return ''
    return str(metadata.get('summary') or '').strip()


def page_enrichment_state(row: dict[str, Any]) -> str:
    metadata = row.get('chunk_metadata') or row.get('metadata') or {}
    if not isinstance(metadata, dict):
        return ''
    return str(metadata.get('enrichment_state') or '').strip().lower()


def build_reference_lookup_key(
    *,
    document_id: object,
    chunk_id: object,
    section_path: object = '',
    file_path: object = '',
) -> ReferenceLookupKey:
    return (
        str(document_id or '').strip(),
        str(chunk_id or '').strip(),
        str(section_path or '').strip(),
        str(file_path or '').strip(),
    )


def filter_excluded_rows(
    rows: list[dict[str, Any]],
    *,
    exclude_document_ids: list[str],
    exclude_sections: list[dict[str, str]],
    document_scope: DocumentScope = DocumentScope(),
) -> list[dict[str, Any]]:
    filtered: list[dict[str, Any]] = []
    document_scope = document_scope.excluding(exclude_document_ids)
    for row in rows:
        document_id = row.get('document_id')
        if not document_scope.allows(document_id):
            continue
        if is_excluded_section(
            document_id=document_id,
            section_path=row.get('section_path'),
            exclude_sections=exclude_sections,
        ):
            continue
        filtered.append(row)
    return filtered


def iter_connected_target_ids(row: dict[str, Any]) -> list[str]:
    metadata = row.get('chunk_metadata') or {}
    if not isinstance(metadata, dict):
        return []

    target_ids: list[str] = []
    for item in metadata.get('connect_to') or []:
        if not isinstance(item, dict):
            continue
        if str(item.get('relation') or RELATION_RELATED) not in FORWARD_RELATIONS:
            continue
        target_id = str(item.get('target') or '').strip()
        if target_id:
            target_ids.append(target_id)
    return target_ids
