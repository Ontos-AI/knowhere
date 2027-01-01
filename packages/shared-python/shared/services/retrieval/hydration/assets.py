from __future__ import annotations

import asyncio
from typing import Any

from loguru import logger
from sqlalchemy import select

from shared.core.database import get_db_context
from shared.services.chunks.asset_descriptor import (
    EXTRACTED_ASSET_KEY,
    PAGE_MEDIA_KINDS,
    normalize_page_media_asset,
)
from shared.models.database.demo_corpus import DemoDocument, DemoDocumentMapUnitIndex
from shared.models.database.job_result import JobResult
from shared.services.retrieval.corpus_storage import CorpusStorage
from shared.services.retrieval.hydration.artifact_origin import resolve_artifact_raw_prefix
from shared.services.storage.demo_asset_signer import DemoAssetSigner

from shared.services.retrieval.hydration.row_utils import (
    MEDIA_CHUNK_TYPES,
    coerce_page_nums,
    extract_matched_page_nums,
    is_unrefined_page,
    normalize_chunk_type,
)
from shared.services.storage.page_pdf_crop import crop_source_pdf_pages
from shared.services.storage.raw_prefix_arguments import RawPrefixArguments
from shared.services.storage.result_storage import get_result_storage, media_asset_url

AssetUrlValue = str
PagePdfRequestKey = tuple[str, tuple[int, ...], str]


async def _load_demo_asset_signers(rows: list[dict[str, Any]]) -> None:
    revisions: dict[str, str] = {
        str(row["job_result_id"]): str(row["document_id"])
        for row in rows
        if row.get("job_result_id") and CorpusStorage.resolve_document(str(row.get("document_id") or "")).is_demo
    }
    if not revisions:
        return
    # Load every needed revision in one query. An unpublished or archived
    # revision never supplies a signing capability; demo RLS enforces this too.
    async with get_db_context() as db:
        records = (await db.execute(
            select(JobResult.id, JobResult.job_id, JobResult.document_metadata)
            .join(DemoDocument, DemoDocument.document_id == JobResult.demo_document_id)
            .join(DemoDocumentMapUnitIndex, (DemoDocumentMapUnitIndex.document_id == DemoDocument.document_id) & (DemoDocumentMapUnitIndex.job_result_id == JobResult.id))
            .where(JobResult.id.in_(revisions), DemoDocument.status == "active")
        )).all()
    signers: dict[str, DemoAssetSigner] = {
        str(revision): DemoAssetSigner(str(job), metadata or {})
        for revision, job, metadata in records
    }
    for row in rows:
        if CorpusStorage.resolve_document(str(row.get("document_id") or "")).is_demo:
            row["demo_asset_signer"] = signers.get(str(row.get("job_result_id") or ""))


def _is_demo_row(row: dict[str, Any]) -> bool:
    return CorpusStorage.resolve_document(str(row.get("document_id") or "")).is_demo


def _sign_demo_asset(row: dict[str, Any], artifact_ref: str) -> str | None:
    signer: object = row.get("demo_asset_signer")
    return signer.generate_url(artifact_ref) if isinstance(signer, DemoAssetSigner) else None


def _normalize_artifact_ref(asset_ref: object) -> str | None:
    return get_result_storage().normalize_artifact_ref(
        None if asset_ref is None else str(asset_ref)
    )


def _is_retrieval_media_row(row: dict[str, Any]) -> bool:
    raw_chunk_type = row.get("chunk_type") or row.get("type")
    return normalize_chunk_type(raw_chunk_type) in MEDIA_CHUNK_TYPES


def _media_chunk_ref(row: dict[str, Any]) -> dict[str, str] | None:
    """The media reference of a video/audio row; None for every other row."""
    raw_chunk_type = row.get("chunk_type") or row.get("type")
    if normalize_chunk_type(raw_chunk_type) not in PAGE_MEDIA_KINDS:
        return None
    asset = normalize_page_media_asset(_metadata_for_row(row).get(EXTRACTED_ASSET_KEY))
    return asset["ref"] if asset is not None else None


def _is_page_row(row: dict[str, Any]) -> bool:
    raw_chunk_type = row.get("chunk_type") or row.get("type")
    return normalize_chunk_type(raw_chunk_type) == "page"


def _resolve_asset_request(row: dict[str, Any]) -> tuple[str, str] | None:
    job_id = str(row.get("job_id") or "").strip()
    if not job_id or not _is_retrieval_media_row(row):
        return None

    artifact_ref = _normalize_artifact_ref(row.get("file_path"))
    if artifact_ref is None:
        return None

    return job_id, artifact_ref


def _metadata_for_row(row: dict[str, Any]) -> dict[str, Any]:
    metadata = row.get("chunk_metadata") or row.get("metadata") or {}
    return metadata if isinstance(metadata, dict) else {}


def _resolve_page_citation_asset_request(row: dict[str, Any]) -> tuple[str, str] | None:
    job_id = str(row.get("job_id") or "").strip()
    if not job_id or not _is_page_row(row):
        return None

    for page_asset in _page_assets_for_row(row):
        artifact_ref = _normalize_artifact_ref(page_asset.get("artifact_ref"))
        if artifact_ref is None:
            continue
        return job_id, artifact_ref
    return None


def _resolve_direct_page_citation_asset_url(row: dict[str, Any]) -> str | None:
    if not _is_page_row(row):
        return None
    for page_asset in _page_assets_for_row(row):
        asset_url = str(page_asset.get("asset_url") or "").strip()
        if asset_url:
            return asset_url
    return None


def _iter_page_assets(raw_assets: object) -> list[dict[str, Any]]:
    if not isinstance(raw_assets, list):
        return []
    return [item for item in raw_assets if isinstance(item, dict)]


def _page_assets_for_row(row: dict[str, Any]) -> list[dict[str, Any]]:
    assets = _iter_page_assets(_metadata_for_row(row).get("page_assets"))
    matched = extract_matched_page_nums(row) if is_unrefined_page(row) else []
    if not matched:
        return assets
    assets_by_page: dict[int, dict[str, Any]] = {}
    for item in assets:
        page = coerce_page_nums([item.get("page_num")])
        if page:
            assets_by_page[page[0]] = item
    return [assets_by_page[page] for page in matched if page in assets_by_page]


def _resolve_page_pdf_request(row: dict[str, Any]) -> PagePdfRequestKey | None:
    if _is_demo_row(row):
        return None
    job_id = str(row.get("job_id") or "").strip()
    if not job_id or not _is_page_row(row):
        return None

    if _resolve_direct_page_citation_asset_url(row) or _resolve_page_citation_asset_request(row):
        return None

    metadata = _metadata_for_row(row)
    matched = extract_matched_page_nums(row) if is_unrefined_page(row) else []
    pages = matched or coerce_page_nums(
        metadata.get("page_nums") or row.get("page_nums")
    )
    if not pages:
        return None
    normalized_pages = tuple(sorted({page for page in pages if page > 0}))
    if not normalized_pages:
        return None
    return job_id, normalized_pages, str(row.get("result_raw_prefix") or "")


async def _generate_retrieval_asset_url(
    *,
    row: dict[str, Any],
    log_context: str,
) -> str | None:
    if (media_ref := _media_chunk_ref(row)) is not None:
        return _generate_media_chunk_url(row=row, ref=media_ref, log_context=log_context)
    request = _resolve_asset_request(row)
    if request is None:
        return None

    job_id, artifact_ref = request
    if _is_demo_row(row):
        return _sign_demo_asset(row, str(row.get("file_path") or ""))
    try:
        storage = get_result_storage()
        return storage.generate_artifact_url(
            **resolve_artifact_raw_prefix(row, artifact_ref, storage=storage),
            job_id=job_id,
            artifact_ref=artifact_ref,
        )
    except Exception as exc:
        logger.warning(f"Failed to generate {log_context} asset URL (ignored): {exc}")
        return None


def _generate_media_chunk_url(
    *,
    row: dict[str, Any],
    ref: dict[str, str],
    log_context: str,
) -> str | None:
    """A video/audio hit links to its media, as the documents API does.

    Demo bundles carry no separated media, so only external links survive there.
    """
    if _is_demo_row(row) and ref["kind"] != "external":
        return None
    try:
        return media_asset_url(
            ref,
            job_id=str(row.get("job_id") or "").strip(),
            storage=get_result_storage(),
        )
    except Exception as exc:
        logger.warning(f"Failed to generate {log_context} media URL (ignored): {exc}")
        return None


async def _generate_page_citation_asset_url(
    *,
    row: dict[str, Any],
    log_context: str,
) -> str | None:
    if _is_demo_row(row):
        for asset in _page_assets_for_row(row):
            if url := _sign_demo_asset(row, str(asset.get("artifact_ref") or "")):
                return url
        # Readers reuse the normalized PDF uploaded by the Worker. Creating
        # cropped PDFs here would materialize new shared assets during reads.
        return _sign_demo_asset(row, "source.pdf") if _is_page_row(row) else None
    direct_url = _resolve_direct_page_citation_asset_url(row)
    if direct_url:
        return direct_url

    request = _resolve_page_citation_asset_request(row)
    if request is None:
        return None

    job_id, artifact_ref = request
    try:
        storage = get_result_storage()
        return storage.generate_artifact_url(
            **resolve_artifact_raw_prefix(row, artifact_ref, storage=storage),
            job_id=job_id,
            artifact_ref=artifact_ref,
        )
    except Exception as exc:
        logger.warning(
            f"Failed to generate {log_context} page citation asset URL (ignored): {exc}"
        )
        return None


async def _enrich_page_assets(
    *,
    row: dict[str, Any],
    log_context: str,
) -> list[dict[str, Any]]:
    if not _is_page_row(row):
        return []
    page_assets = _page_assets_for_row(row)
    if not page_assets:
        return []

    # A single chapter can require hundreds of synchronous storage signatures.
    # Keep their original order and use one thread-pool submission for the row.
    return await asyncio.to_thread(
        _sign_page_assets, row=row, page_assets=page_assets, log_context=log_context
    )


def _sign_page_assets(
    *,
    row: dict[str, Any],
    page_assets: list[dict[str, Any]],
    log_context: str,
) -> list[dict[str, Any]]:
    enriched_assets: list[dict[str, Any]] = []
    job_id = str(row.get("job_id") or "").strip()
    for page_asset in page_assets:
        enriched = dict(page_asset)
        if _is_demo_row(row):
            enriched.pop("asset_url", None)
            if url := _sign_demo_asset(row, str(enriched.get("artifact_ref") or "")):
                enriched["asset_url"] = url
            enriched_assets.append(enriched)
            continue
        if not str(enriched.get("asset_url") or "").strip() and job_id:
            artifact_ref = _normalize_artifact_ref(enriched.get("artifact_ref"))
            if artifact_ref is not None:
                try:
                    storage = get_result_storage()
                    asset_url = storage.generate_artifact_url(
                        **resolve_artifact_raw_prefix(row, artifact_ref, storage=storage),
                        job_id=job_id,
                        artifact_ref=artifact_ref,
                    )
                except Exception as exc:
                    logger.warning(
                        f"Failed to generate {log_context} page citation metadata URL (ignored): {exc}"
                    )
                    asset_url = None
                if asset_url:
                    enriched["asset_url"] = asset_url
        enriched_assets.append(enriched)
    return enriched_assets


def _attach_enriched_page_assets(
    *,
    row: dict[str, Any],
    page_assets: list[dict[str, Any]],
) -> None:
    if not page_assets:
        return
    metadata = dict(_metadata_for_row(row))
    metadata["page_assets"] = page_assets
    row["chunk_metadata"] = metadata
    row["metadata"] = metadata


async def _generate_page_pdf_asset_url_for_request(
    request: PagePdfRequestKey,
    *,
    log_context: str,
) -> str | None:
    job_id, pages, raw_prefix = request
    try:
        return await asyncio.to_thread(
            crop_source_pdf_pages,
            **(
                RawPrefixArguments(raw_prefix=raw_prefix)
                if raw_prefix
                else RawPrefixArguments()
            ),
            job_id=job_id,
            pages=list(pages),
        )
    except Exception as exc:
        logger.warning(f"Failed to generate {log_context} page PDF URL (ignored): {exc}")
        return None


async def _build_page_pdf_url_lookup(
    rows: list[dict[str, Any]],
    *,
    log_context: str,
) -> dict[PagePdfRequestKey, str]:
    requests = {
        request
        for row in rows
        if (request := _resolve_page_pdf_request(row)) is not None
    }
    if not requests:
        return {}
    sorted_requests = sorted(requests)
    urls = await asyncio.gather(
        *(
            _generate_page_pdf_asset_url_for_request(
                request,
                log_context=log_context,
            )
            for request in sorted_requests
        )
    )
    return {
        request: url
        for request, url in zip(sorted_requests, urls, strict=True)
        if url
    }


async def enrich_rows_with_retrieval_asset_url(
    rows: list[dict[str, Any]],
    *,
    log_context: str,
    include_page_asset_urls: bool = True,
) -> list[dict[str, Any]]:
    rows = [dict(row) for row in rows]
    signing_rows = rows if include_page_asset_urls else [row for row in rows if not _is_page_row(row)]
    await _load_demo_asset_signers(signing_rows)
    page_pdf_urls = await _build_page_pdf_url_lookup(signing_rows, log_context=log_context)
    enriched_rows: list[dict[str, Any]] = []
    for row in rows:
        enriched = dict(row)
        enriched.pop("demo_asset_signer", None)
        if not include_page_asset_urls and _is_page_row(row):
            # Keep the same matched pages for on-demand reads without signing or cropping.
            enriched.pop("asset_url", None)
            if "page_assets" in _metadata_for_row(row):
                metadata = dict(_metadata_for_row(row))
                references = [dict(asset) for asset in _page_assets_for_row(row)]
                is_demo = _is_demo_row(row)
                for asset in references:
                    if is_demo or asset.get("artifact_ref"):
                        asset.pop("asset_url", None)
                metadata["page_assets"] = references
                enriched["chunk_metadata"] = enriched["metadata"] = metadata
            enriched_rows.append(enriched)
            continue
        page_assets = await _enrich_page_assets(
            row=row,
            log_context=log_context,
        )
        _attach_enriched_page_assets(row=enriched, page_assets=page_assets)
        asset_url = await _generate_retrieval_asset_url(
            row=row,
            log_context=log_context,
        )
        if asset_url:
            enriched["asset_url"] = asset_url
        page_citation_asset_url = await _generate_page_citation_asset_url(
            row=row,
            log_context=log_context,
        )
        if page_citation_asset_url:
            enriched["asset_url"] = page_citation_asset_url
        page_pdf_url = None
        if page_request := _resolve_page_pdf_request(row):
            page_pdf_url = page_pdf_urls.get(page_request)
        if page_pdf_url and not page_citation_asset_url:
            enriched["asset_url"] = page_pdf_url
        enriched_rows.append(enriched)
    return enriched_rows


async def sign_page_media_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Give loaded video and audio rows the link their page's evidence shows."""
    media_indexes = [
        index for index, row in enumerate(rows) if _media_chunk_ref(row) is not None
    ]
    if not media_indexes:
        return rows
    signed = await enrich_rows_with_retrieval_asset_url(
        [rows[index] for index in media_indexes],
        log_context="page media",
    )
    result = list(rows)
    for index, row in zip(media_indexes, signed, strict=True):
        result[index] = row
    return result


async def build_retrieval_asset_url_map(
    rows: list[dict[str, Any]],
    *,
    log_context: str,
) -> dict[str, AssetUrlValue]:
    rows = [dict(row) for row in rows]
    await _load_demo_asset_signers(rows)
    page_pdf_urls = await _build_page_pdf_url_lookup(rows, log_context=log_context)
    url_map: dict[str, AssetUrlValue] = {}
    for row in rows:
        chunk_id = str(row.get("chunk_id") or "").strip()
        if not chunk_id:
            continue

        page_citation_asset_url = await _generate_page_citation_asset_url(
            row=row,
            log_context=log_context,
        )
        if page_citation_asset_url:
            url_map[chunk_id] = page_citation_asset_url
            continue

        page_pdf_url = None
        if page_request := _resolve_page_pdf_request(row):
            page_pdf_url = page_pdf_urls.get(page_request)
        if page_pdf_url:
            url_map[chunk_id] = page_pdf_url
            continue

        asset_url = await _generate_retrieval_asset_url(
            row=row,
            log_context=log_context,
        )
        if asset_url:
            url_map[chunk_id] = asset_url
    return url_map


def is_client_result_artifact_ref(asset_ref: str | None) -> bool:
    return _normalize_artifact_ref(asset_ref) is not None
