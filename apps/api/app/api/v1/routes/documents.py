"""Document API routes for canonical document lifecycle."""

from __future__ import annotations

from typing import Literal

from app.api.dependencies.auth import require_write_permission
from app.api.dependencies.current_user import with_current_user
from app.services.documents.lifecycle_service import DocumentService
from app.services.documents.directory_service import DocumentDirectoryService
from app.services.rate_limit.data_structures import CurrentUser
from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from shared.core.database import get_db
from shared.core.exceptions.domain_exceptions import NotFoundException
from shared.models.schemas.retrieval_namespace import normalize_retrieval_namespace
from shared.models.schemas.document_directory import (
    DocumentDirectoryLocateRequest,
    DocumentDirectoryLocateResponse,
    DocumentDirectoryResponse,
)

router = APIRouter(tags=["Documents"])

_document_service = DocumentService()
DocumentChunkType = Literal["text", "image", "table", "page", "video", "audio"]


@router.get("/{document_id}/structure", response_model=DocumentDirectoryResponse)
async def get_document_structure(
    document_id: str,
    job_result_id: str | None = Query(None, max_length=36),
    namespace: str | None = Query(None, max_length=255),
    current_user: CurrentUser = Depends(with_current_user),
    db: AsyncSession = Depends(get_db),
) -> DocumentDirectoryResponse:
    directory: (
        DocumentDirectoryResponse | None
    ) = await DocumentDirectoryService().get_structure(
        db,
        user_id=current_user.user_id,
        document_id=document_id,
        job_result_id=job_result_id,
        namespace=normalize_retrieval_namespace(namespace)
        if namespace is not None
        else None,
    )
    if directory is None:
        raise NotFoundException(resource="Document directory", resource_id=document_id)
    return directory


@router.post(
    "/{document_id}/structure/locate",
    response_model=DocumentDirectoryLocateResponse,
    status_code=202,
)
async def locate_document_structure(
    document_id: str,
    request: DocumentDirectoryLocateRequest,
    current_user: CurrentUser = Depends(with_current_user),
    _write_permission: None = Depends(require_write_permission),
    db: AsyncSession = Depends(get_db),
) -> DocumentDirectoryLocateResponse:
    """Start locating the pages of chapters of the directory; the directory's next version has them."""
    located: (
        DocumentDirectoryLocateResponse | None
    ) = await DocumentDirectoryService().request_locate(
        db,
        user_id=current_user.user_id,
        document_id=document_id,
        section_ids=request.section_ids,
    )
    if located is None:
        raise NotFoundException(resource="Document directory", resource_id=document_id)
    return located


@router.get(
    "/{document_id}/structure/locate", response_model=DocumentDirectoryLocateResponse
)
async def get_document_structure_locate(
    document_id: str,
    current_user: CurrentUser = Depends(with_current_user),
    db: AsyncSession = Depends(get_db),
) -> DocumentDirectoryLocateResponse:
    status: (
        DocumentDirectoryLocateResponse | None
    ) = await DocumentDirectoryService().get_locate_status(
        db, user_id=current_user.user_id, document_id=document_id
    )
    if status is None:
        raise NotFoundException(resource="Document directory", resource_id=document_id)
    return status


async def _archive_document_response(
    *,
    document_id: str,
    current_user: CurrentUser,
    db: AsyncSession,
):
    document = await _document_service.archive_document(
        db,
        user_id=current_user.user_id,
        document_id=document_id,
    )
    if document is None:
        raise NotFoundException(
            resource="Document",
            resource_id=document_id,
            internal_message="Document not found",
        )
    return document


@router.get("")
async def list_documents(
    namespace: str | None = Query(None, max_length=255),
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(50, ge=1, le=200, description="Items per page"),
    current_user: CurrentUser = Depends(with_current_user),
    db: AsyncSession = Depends(get_db),
):
    effective_namespace = normalize_retrieval_namespace(namespace)
    response = await _document_service.list_documents(
        db,
        user_id=current_user.user_id,
        namespace=effective_namespace,
        page=page,
        page_size=page_size,
    )
    return response


@router.get("/namespaces")
async def list_namespaces(
    current_user: CurrentUser = Depends(with_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await _document_service.list_namespaces(
        db,
        user_id=current_user.user_id,
    )


@router.get("/{document_id}")
async def get_document(
    document_id: str,
    job_result_id: str | None = Query(None, max_length=36),
    current_user: CurrentUser = Depends(with_current_user),
    db: AsyncSession = Depends(get_db),
):
    document = await _document_service.get_document(
        db,
        user_id=current_user.user_id,
        document_id=document_id,
        job_result_id=job_result_id,
    )
    if document is None:
        raise NotFoundException(
            resource="Document",
            resource_id=document_id,
            internal_message="Document not found",
        )
    return document


@router.get("/{document_id}/chunks")
async def list_document_chunks(
    document_id: str,
    job_result_id: str | None = Query(None, max_length=36),
    page: int = Query(1, ge=1, description="Page number"),
    page_size: int = Query(50, ge=1, le=200, description="Items per page"),
    chunk_type: DocumentChunkType | None = Query(None, description="Chunk type filter"),
    include_asset_urls: bool = Query(
        False,
        description="Generate 7-day asset URLs for image/table chunks when true",
    ),
    current_user: CurrentUser = Depends(with_current_user),
    db: AsyncSession = Depends(get_db),
):
    response = await _document_service.list_document_chunks(
        db,
        user_id=current_user.user_id,
        document_id=document_id,
        job_result_id=job_result_id,
        page=page,
        page_size=page_size,
        chunk_type=chunk_type,
        include_asset_urls=include_asset_urls,
    )
    if response is None:
        raise NotFoundException(
            resource="Document",
            resource_id=document_id,
            internal_message="Document not found",
        )
    return response


@router.get("/{document_id}/chunks/{document_chunk_id}")
async def get_document_chunk(
    document_id: str,
    document_chunk_id: str,
    job_result_id: str | None = Query(None, max_length=36),
    include_asset_urls: bool = Query(
        False,
        description="Generate 7-day asset URLs for image/table chunks when true",
    ),
    current_user: CurrentUser = Depends(with_current_user),
    db: AsyncSession = Depends(get_db),
):
    response = await _document_service.get_document_chunk(
        db,
        user_id=current_user.user_id,
        document_id=document_id,
        job_result_id=job_result_id,
        document_chunk_id=document_chunk_id,
        include_asset_urls=include_asset_urls,
    )
    if response is None:
        raise NotFoundException(
            resource="Document chunk",
            resource_id=document_chunk_id,
            internal_message="Document chunk not found",
        )
    return response


@router.post("/{document_id}/archive")
async def archive_document(
    document_id: str,
    current_user: CurrentUser = Depends(with_current_user),
    _write_permission: None = Depends(require_write_permission),
    db: AsyncSession = Depends(get_db),
):
    return await _archive_document_response(
        document_id=document_id,
        current_user=current_user,
        db=db,
    )


@router.post("/{document_id}:archive", include_in_schema=False)
async def archive_document_legacy(
    document_id: str,
    current_user: CurrentUser = Depends(with_current_user),
    _write_permission: None = Depends(require_write_permission),
    db: AsyncSession = Depends(get_db),
):
    return await _archive_document_response(
        document_id=document_id,
        current_user=current_user,
        db=db,
    )
