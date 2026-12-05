"""Application workflow for document lifecycle routes."""

from __future__ import annotations

from functools import partial
import math
from datetime import datetime, timedelta, timezone
from typing import Any

from app.repositories.document_repository import DocumentRepository
from app.services.demo.revision_reader import resolve_demo_revision
from shared.services.retrieval.corpus_storage import CorpusStorage
from shared.services.retrieval.demo_authorization import authorize_demo_transaction
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from shared.models.database.document import (
    DocumentChunk,
    DocumentSection,
)
from shared.services.retrieval.cache_service import (
    invalidate_retrieval_cache_namespaces,
)
from shared.services.retrieval.graph.service import DocumentGraphService, GraphScope
from shared.services.retrieval.hydration.artifact_origin import resolve_artifact_raw_prefix
from shared.services.retrieval.lexical.additivecleanup import NATIVE_WRITE_SETTLEMENT
from shared.services.retrieval.hydration.build_snapshot import BuildSnapshot
from shared.services.retrieval.lexical.asyncdatabase import AsyncLexicalDatabase
from shared.services.retrieval.lexical.asyncnative import AsyncOpenSearchLexicalIndex
from shared.services.retrieval.lexical.manifest_publication import (
    ManifestPublication, ManifestPublicationAdvanced, PreparedManifest,
)
from shared.services.retrieval.lexical.scope import LexicalScope
from shared.services.retrieval.namespace_map_snapshot import (
    remove_document_from_namespace_map_snapshot,
)
from shared.services.retrieval.serving_generation import (
    advance_namespace_generation,
    lock_namespace_generation,
)
from shared.services.chunks.asset_descriptor import (
    EXTRACTED_ASSET_KEY,
    PAGE_MEDIA_ASSETS_KEY,
    PAGE_MEDIA_KINDS,
    describe_extracted_asset,
    normalize_page_media_asset,
    normalize_page_media_assets,
)
from shared.services.storage.result_storage import (
    ResultStorage,
    get_result_storage,
    media_asset_url,
)
from shared.services.storage.demo_asset_signer import DemoAssetSigner

_DOCUMENT_CHUNK_ASSET_URL_EXPIRES_SECONDS = 7 * 24 * 60 * 60
_MEDIA_CHUNK_TYPES = frozenset({"image", "table"})
_PAGE_CITATION_SOURCE_EXPIRES_SECONDS = 60 * 60
_PAGE_CITATION_SOURCE_FILE_NAME = "source.pdf"
_PAGE_CITATION_SOURCE_VARIANT = "normalized_pdf"
_PAGE_MEMORY_PARSE_TRACK = "page_memory"


def _datetime_payload(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _document_chunk_asset_url(
    *,
    chunk_type: str,
    job_id: str | None,
    raw_prefix: str | None,
    file_path: str | None,
    include_asset_urls: bool,
    result_storage: ResultStorage | None,
    metadata: dict[str, Any] | None = None,
) -> str | None:
    if (
        not include_asset_urls
        or chunk_type not in _MEDIA_CHUNK_TYPES
        or not job_id
        or not file_path
        or result_storage is None
    ):
        return None

    try:
        return _generate_artifact_url(
            result_storage,
            job_id=job_id,
            raw_prefix=resolve_artifact_raw_prefix(
                {"job_id": job_id, "result_raw_prefix": raw_prefix, "chunk_metadata": metadata},
                file_path, storage=result_storage,
            ).get("raw_prefix") if metadata and metadata.get("artifact_origins") else raw_prefix,
            artifact_ref=file_path,
            expires_in=_DOCUMENT_CHUNK_ASSET_URL_EXPIRES_SECONDS,
        )
    except Exception as exc:
        logger.warning(f"Failed to generate document chunk asset URL (ignored): {exc}")
        return None


def _document_page_assets(
    *,
    metadata: dict[str, Any] | None,
    job_id: str | None,
    raw_prefix: str | None,
    include_asset_urls: bool,
    result_storage: ResultStorage | None,
) -> list[dict[str, Any]]:
    if not isinstance(metadata, dict):
        return []
    raw_assets = metadata.get("page_assets")
    if not isinstance(raw_assets, list):
        return []

    page_assets: list[dict[str, Any]] = []
    for raw_asset in raw_assets:
        if not isinstance(raw_asset, dict):
            continue
        asset = _normalize_page_asset(raw_asset)
        if asset is None:
            continue
        if include_asset_urls and job_id and result_storage is not None:
            asset_url = _page_asset_url(
                job_id=job_id,
                raw_prefix=raw_prefix,
                artifact_ref=asset["artifact_ref"],
                metadata=metadata,
                result_storage=result_storage,
            )
            if asset_url:
                asset["asset_url"] = asset_url
        page_assets.append(asset)
    return page_assets


def _document_page_media(
    *,
    metadata: dict[str, Any] | None,
    job_id: str | None,
    include_asset_urls: bool,
    result_storage: ResultStorage | None,
) -> list[dict[str, Any]]:
    if not isinstance(metadata, dict):
        return []
    media_assets = normalize_page_media_assets(metadata.get(PAGE_MEDIA_ASSETS_KEY))
    if include_asset_urls:
        for asset in media_assets:
            _sign_media_asset(asset, job_id=job_id, result_storage=result_storage)
    return media_assets


def _document_media_chunk_asset(
    *,
    chunk_type: str,
    metadata: dict[str, Any] | None,
    job_id: str | None,
    include_asset_urls: bool,
    result_storage: ResultStorage | None,
) -> dict[str, Any] | None:
    """The descriptor a video/audio chunk carries, signed when URLs are requested."""
    if chunk_type not in PAGE_MEDIA_KINDS or not isinstance(metadata, dict):
        return None
    asset = normalize_page_media_asset(metadata.get(EXTRACTED_ASSET_KEY))
    if asset is not None and include_asset_urls:
        _sign_media_asset(asset, job_id=job_id, result_storage=result_storage)
    return asset


def _sign_media_asset(
    asset: dict[str, Any],
    *,
    job_id: str | None,
    result_storage: ResultStorage | None,
) -> None:
    try:
        url = media_asset_url(
            asset["ref"],
            job_id=job_id,
            storage=result_storage,
            expires_in=_DOCUMENT_CHUNK_ASSET_URL_EXPIRES_SECONDS,
        )
    except Exception as exc:
        logger.warning(f"Failed to generate embedded media URL (ignored): {exc}")
        return
    if url:
        asset["url"] = url


def _normalize_page_asset(raw_asset: dict[str, Any]) -> dict[str, Any] | None:
    page_num = _positive_int(raw_asset.get("page_num"))
    artifact_ref = str(raw_asset.get("artifact_ref") or "").strip()
    content_type = str(raw_asset.get("content_type") or "").strip()
    source = str(raw_asset.get("source") or "").strip()
    if page_num is None or not artifact_ref or not content_type or not source:
        return None

    asset: dict[str, Any] = {
        "page_num": page_num,
        "artifact_ref": artifact_ref,
        "content_type": content_type,
        "source": source,
    }
    if asset_url := str(raw_asset.get("asset_url") or "").strip():
        asset["asset_url"] = asset_url
    if (width := _positive_int(raw_asset.get("width"))) is not None:
        asset["width"] = width
    if (height := _positive_int(raw_asset.get("height"))) is not None:
        asset["height"] = height
    return asset


def _page_asset_url(
    *,
    job_id: str,
    raw_prefix: str | None,
    artifact_ref: str,
    result_storage: ResultStorage,
    metadata: dict[str, Any] | None = None,
) -> str | None:
    normalized_ref = result_storage.normalize_artifact_ref(artifact_ref)
    if not normalized_ref or not normalized_ref.startswith("page_citation_assets/"):
        return None
    try:
        return _generate_artifact_url(
            result_storage,
            job_id=job_id,
            raw_prefix=resolve_artifact_raw_prefix(
                {"job_id": job_id, "result_raw_prefix": raw_prefix, "chunk_metadata": metadata},
                normalized_ref, storage=result_storage,
            ).get("raw_prefix") if metadata and metadata.get("artifact_origins") else raw_prefix,
            artifact_ref=normalized_ref,
            expires_in=_DOCUMENT_CHUNK_ASSET_URL_EXPIRES_SECONDS,
        )
    except Exception as exc:
        logger.warning(f"Failed to generate page citation asset URL (ignored): {exc}")
        return None


def _positive_int(value: Any) -> int | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _result_raw_prefix(metadata: object) -> str | None:
    if not isinstance(metadata, dict):
        return None
    value = metadata.get("result_raw_prefix")
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    return normalized or None


def _generate_artifact_url(
    storage: ResultStorage,
    *,
    job_id: str,
    raw_prefix: str | None,
    artifact_ref: str,
    expires_in: int,
) -> str | None:
    if raw_prefix is None:
        return storage.generate_artifact_url(
            job_id=job_id,
            artifact_ref=artifact_ref,
            expires_in=expires_in,
        )
    return storage.generate_artifact_url(
        job_id=job_id,
        raw_prefix=raw_prefix,
        artifact_ref=artifact_ref,
        expires_in=expires_in,
    )


def _verify_raw_exists(
    storage: ResultStorage,
    *,
    job_id: str,
    raw_prefix: str | None,
    relative_path: str,
) -> bool:
    if raw_prefix is None:
        return storage.verify_raw_exists(job_id=job_id, relative_path=relative_path)
    return storage.verify_raw_exists(
        job_id=job_id,
        raw_prefix=raw_prefix,
        relative_path=relative_path,
    )


def _generate_raw_file_url(
    storage: ResultStorage,
    *,
    job_id: str,
    raw_prefix: str | None,
    relative_path: str,
    expires_in: int,
) -> str | None:
    if raw_prefix is None:
        return storage.generate_raw_file_url(
            job_id=job_id,
            relative_path=relative_path,
            expires_in=expires_in,
        )
    return storage.generate_raw_file_url(
        job_id=job_id,
        raw_prefix=raw_prefix,
        relative_path=relative_path,
        expires_in=expires_in,
    )


def document_payload(document) -> dict[str, Any]:
    return {
        "document_id": document.document_id,
        "namespace": document.namespace,
        "status": document.status,
        "current_job_result_id": document.current_job_result_id,
        "latest_parsed_job_result_id": document.latest_parsed_job_result_id or document.current_job_result_id,
        "source_file_name": document.source_file_name,
        "document_metadata": document.document_metadata or {},
        "created_at": document.created_at.isoformat() if document.created_at else None,
        "updated_at": document.updated_at.isoformat() if document.updated_at else None,
        "archived_at": (
            document.archived_at.isoformat() if document.archived_at else None
        ),
    }


class DocumentService:
    def __init__(
        self,
        *,
        repository: DocumentRepository | None = None,
        graph_service: DocumentGraphService | None = None,
        result_storage: ResultStorage | None = None,
    ) -> None:
        self._repository = repository or DocumentRepository()
        self._graph_service = graph_service or DocumentGraphService()
        self._result_storage = result_storage

    async def list_documents(
        self,
        db: AsyncSession,
        *,
        user_id: str,
        namespace: str,
        page: int,
        page_size: int,
    ) -> dict[str, Any]:
        total = await self._repository.count_by_user_namespace(
            db,
            user_id=user_id,
            namespace=namespace,
        )
        documents = await self._repository.list_by_user_namespace(
            db,
            user_id=user_id,
            namespace=namespace,
            limit=page_size,
            offset=(page - 1) * page_size,
        )
        return {
            "namespace": namespace,
            "documents": [document_payload(document) for document in documents],
            "pagination": {
                "page": page,
                "page_size": page_size,
                "total": total,
                "total_pages": math.ceil(total / page_size) if total else 0,
            },
        }

    async def list_namespaces(
        self,
        db: AsyncSession,
        *,
        user_id: str,
    ) -> dict[str, Any]:
        rows = await self._repository.list_namespace_counts_for_user(
            db,
            user_id=user_id,
        )
        namespaces = [
            {"namespace": namespace, "document_count": count}
            for namespace, count in rows
        ]
        return {"namespaces": namespaces}

    async def list_document_chunks(
        self,
        db: AsyncSession,
        *,
        user_id: str,
        document_id: str,
        job_result_id: str | None = None,
        page: int,
        page_size: int,
        chunk_type: str | None,
        include_asset_urls: bool,
    ) -> dict[str, Any] | None:
        document = await self._repository.get_document(
            db,
            user_id=user_id,
            document_id=document_id,
        )
        if document is None:
            return None

        if CorpusStorage.resolve_document(document_id).is_demo:
            _, revision = await resolve_demo_revision(db, document_id=document_id, job_result_id=job_result_id)
            job_result_id = revision.id
        else:
            job_result_id = job_result_id or (
                document.current_job_result_id if CorpusStorage.resolve_namespace(document.namespace).usesAdditivePublication()
                else document.latest_parsed_job_result_id or document.current_job_result_id
            )
        if not job_result_id:
            return {
                "document_id": document.document_id,
                "namespace": document.namespace,
                "job_result_id": None,
                "job_id": None,
                "chunks": [],
                "pagination": {
                    "page": page,
                    "page_size": page_size,
                    "total": 0,
                    "total_pages": 0,
                },
            }

        normalized_chunk_type = _normalize_chunk_type_filter(chunk_type)
        total = await self._repository.count_current_document_chunks(
            db,
            document_id=document_id,
            job_result_id=job_result_id,
            chunk_type=normalized_chunk_type,
        )
        rows = await self._repository.list_current_document_chunks(
            db,
            document_id=document_id,
            job_result_id=job_result_id,
            limit=page_size,
            offset=(page - 1) * page_size,
            chunk_type=normalized_chunk_type,
        )
        result_storage = get_result_storage() if include_asset_urls else None
        chunks = [
            self._chunk_payload(
                chunk=chunk,
                section=section,
                job_id=job_result.job_id,
                raw_prefix=_result_raw_prefix(job_result.document_metadata),
                revision_metadata=job_result.document_metadata,
                include_asset_urls=include_asset_urls,
                result_storage=result_storage,
            )
            for chunk, section, job_result in rows
        ]
        job_id = rows[0][2].job_id if rows else None

        return {
            "document_id": document.document_id,
            "namespace": document.namespace,
            "job_result_id": job_result_id,
            "job_id": job_id,
            "chunks": chunks,
            "pagination": {
                "page": page,
                "page_size": page_size,
                "total": total,
                "total_pages": math.ceil(total / page_size) if total else 0,
            },
        }

    async def get_document_chunk(
        self,
        db: AsyncSession,
        *,
        user_id: str,
        document_id: str,
        job_result_id: str | None = None,
        document_chunk_id: str,
        include_asset_urls: bool,
    ) -> dict[str, Any] | None:
        document = await self._repository.get_document(
            db,
            user_id=user_id,
            document_id=document_id,
        )
        if document is None:
            return None

        if CorpusStorage.resolve_document(document_id).is_demo:
            _, revision = await resolve_demo_revision(db, document_id=document_id, job_result_id=job_result_id)
            job_result_id = revision.id
        elif not CorpusStorage.resolve_namespace(document.namespace).usesAdditivePublication():
            job_result_id = job_result_id or document.latest_parsed_job_result_id or document.current_job_result_id
        else:
            job_result_id = job_result_id or document.current_job_result_id
        if job_result_id is None:
            return None
        row = await self._repository.get_current_document_chunk(
            db,
            document_id=document_id,
            job_result_id=job_result_id,
            document_chunk_id=document_chunk_id,
        )
        if row is None:
            return None

        chunk, section, job_result = row
        result_storage = get_result_storage() if include_asset_urls else None
        return {
            "document_id": document.document_id,
            "namespace": document.namespace,
            "job_result_id": job_result_id,
            "job_id": job_result.job_id,
            "chunk": self._chunk_payload(
                chunk=chunk,
                section=section,
                job_id=job_result.job_id,
                raw_prefix=_result_raw_prefix(job_result.document_metadata),
                revision_metadata=job_result.document_metadata,
                include_asset_urls=include_asset_urls,
                result_storage=result_storage,
            ),
        }

    async def get_document(
        self,
        db: AsyncSession,
        *,
        user_id: str,
        document_id: str,
        job_result_id: str | None = None,
    ) -> dict[str, Any] | None:
        document = await self._repository.get_document(
            db,
            user_id=user_id,
            document_id=document_id,
        )
        if document is None:
            return None
        if CorpusStorage.resolve_document(document_id).is_demo:
            _, revision = await resolve_demo_revision(db, document_id=document_id, job_result_id=job_result_id)
            return {**document_payload(document), "job_result_id": revision.id}
        return document_payload(document)

    async def get_document_page_citation_source(
        self,
        db: AsyncSession,
        *,
        user_id: str,
        document_id: str,
        job_result_id: str | None = None,
    ) -> dict[str, Any] | None:
        row = await self._repository.get_current_document_job_revision(
            db,
            user_id=user_id,
            document_id=document_id,
            job_result_id=job_result_id,
        )
        if row is None:
            return None

        document, job_result, job = row
        if str((job_result.document_metadata or {}).get("parse_track") or document.parse_track) != _PAGE_MEMORY_PARSE_TRACK:
            return None

        result_storage = self._result_storage or get_result_storage()
        raw_prefix = _result_raw_prefix(job_result.document_metadata)
        try:
            if not _verify_raw_exists(
                result_storage,
                job_id=job_result.job_id,
                raw_prefix=raw_prefix,
                relative_path=_PAGE_CITATION_SOURCE_FILE_NAME,
            ):
                return None

            source_url = _generate_raw_file_url(
                result_storage,
                job_id=job_result.job_id,
                raw_prefix=raw_prefix,
                relative_path=_PAGE_CITATION_SOURCE_FILE_NAME,
                expires_in=_PAGE_CITATION_SOURCE_EXPIRES_SECONDS,
            )
        except Exception as exc:
            logger.warning(f"Failed to generate page citation source URL (ignored): {exc}")
            return None
        if not source_url:
            return None

        if CorpusStorage.resolve_document(document_id).is_demo:
            from app.services.demo.shared_document_service import SharedDemoDocumentService
            source_url = await SharedDemoDocumentService().get_media_url(
                db, source_id=document.demo_source_id, job_result_id=job_result.id,
                asset_path=_PAGE_CITATION_SOURCE_FILE_NAME,
            )

        expires_at = datetime.now(timezone.utc) + timedelta(
            seconds=_PAGE_CITATION_SOURCE_EXPIRES_SECONDS,
        )
        return {
            "document_id": document.document_id,
            "namespace": document.namespace,
            "job_id": job.job_id,
            "job_result_id": job_result.id,
            "variant": _PAGE_CITATION_SOURCE_VARIANT,
            "file_name": _PAGE_CITATION_SOURCE_FILE_NAME,
            "content_type": "application/pdf",
            "url": source_url,
            "expires_at": expires_at.isoformat(),
        }

    def _chunk_payload(
        self,
        *,
        chunk: DocumentChunk,
        section: DocumentSection | None,
        job_id: str | None,
        raw_prefix: str | None,
        include_asset_urls: bool,
        result_storage: ResultStorage | None,
        revision_metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        chunk_type = _normalize_chunk_type(chunk.chunk_type)
        file_path = chunk.file_path
        raw_metadata = chunk.chunk_metadata or {}
        page_assets = _document_page_assets(
            metadata=raw_metadata,
            job_id=job_id,
            raw_prefix=raw_prefix,
            include_asset_urls=include_asset_urls,
            result_storage=result_storage,
        )
        media_assets = _document_page_media(
            metadata=raw_metadata,
            job_id=job_id,
            include_asset_urls=include_asset_urls,
            result_storage=result_storage,
        )
        media_chunk_asset = _document_media_chunk_asset(
            chunk_type=chunk_type,
            metadata=raw_metadata,
            job_id=job_id,
            include_asset_urls=include_asset_urls,
            result_storage=result_storage,
        )
        metadata = dict(raw_metadata)
        if include_asset_urls and page_assets:
            metadata["page_assets"] = page_assets
        if media_assets:
            metadata[PAGE_MEDIA_ASSETS_KEY] = media_assets
        if chunk_type in PAGE_MEDIA_KINDS:
            metadata.pop(EXTRACTED_ASSET_KEY, None)
            if media_chunk_asset is not None:
                metadata[EXTRACTED_ASSET_KEY] = media_chunk_asset
        elif extracted_asset := describe_extracted_asset(
            chunk_id=chunk.chunk_id,
            chunk_type=chunk_type,
            metadata={**raw_metadata, "file_path": file_path},
        ):
            metadata[EXTRACTED_ASSET_KEY] = extracted_asset
        payload = {
            "id": chunk.id,
            "chunk_id": chunk.chunk_id,
            "chunk_type": chunk_type,
            "content": chunk.content,
            "section_id": chunk.section_id,
            "section_path": section.section_path if section else None,
            "source_chunk_path": chunk.source_chunk_path,
            "file_path": file_path,
            "sort_order": chunk.sort_order,
            "metadata": metadata,
            "asset_url": (
                media_chunk_asset.get("url")
                if media_chunk_asset is not None
                else _document_chunk_asset_url(
                    chunk_type=chunk_type,
                    job_id=job_id,
                    raw_prefix=raw_prefix,
                    file_path=file_path,
                    include_asset_urls=include_asset_urls,
                    result_storage=result_storage,
                    metadata=raw_metadata,
                )
            ),
            "created_at": _datetime_payload(chunk.created_at),
        }
        if include_asset_urls and job_id and CorpusStorage.resolve_document(chunk.document_id).is_demo:
            signer: DemoAssetSigner = DemoAssetSigner(job_id, revision_metadata or {})
            payload["asset_url"] = signer.generate_url(file_path) if file_path and chunk_type in _MEDIA_CHUNK_TYPES else None
            for asset in page_assets:
                asset.pop("asset_url", None)
                if url := signer.generate_url(str(asset["artifact_ref"])):
                    asset["asset_url"] = url
            if page_assets:
                metadata["page_assets"] = page_assets
            # Demo signing is limited to the published demo asset manifest.
            for media_asset in media_assets:
                if media_asset["ref"]["kind"] == "artifact":
                    media_asset.pop("url", None)
            if media_chunk_asset is not None:
                if media_chunk_asset["ref"]["kind"] == "artifact":
                    media_chunk_asset.pop("url", None)
                payload["asset_url"] = media_chunk_asset.get("url")
        return payload

    async def archive_document(
        self,
        db: AsyncSession,
        *,
        user_id: str,
        document_id: str,
    ) -> dict[str, Any] | None:
        from shared.core.config import settings

        if settings.KNOWHERE_LEXICAL_BACKEND != "opensearch":
            return await self._archive_document(db, user_id=user_id, document_id=document_id)
        if db.bind is None:
            raise RuntimeError("Document archival requires a database bind")
        database = AsyncLexicalDatabase(db.bind)
        for _ in range(8):
            async with AsyncSession(database.engine) as preview:
                document = await self._repository.get_document(preview, user_id=user_id, document_id=document_id)
                if document is None:
                    return None
                if document.status == "archived":
                    return document_payload(document)
                namespace = document.namespace
                hasPublishedBuild = document.current_indexing_build_id is not None
            if CorpusStorage.resolve_namespace(namespace).usesAdditivePublication():
                return await self._archive_document(db, user_id=user_id, document_id=document_id)
            storage = CorpusStorage.resolve_namespace(namespace)
            scope = LexicalScope(ownerId=storage.resolve_owner(user_id), namespace=namespace,
                corpusKind="demo" if storage.is_demo else "private")
            prepared: PreparedManifest | None = None
            if hasPublishedBuild:
                publication = ManifestPublication(database.sessions)
                prepared = await database.run(partial(publication.prepareMetadata, scope=scope,
                    documentId=document_id, buildId=None))
                if prepared is not None:
                    native = AsyncOpenSearchLexicalIndex(endpoint=settings.KNOWHERE_OPENSEARCH_URL,
                        scope=scope, indexPrefix=settings.KNOWHERE_OPENSEARCH_INDEX_PREFIX)
                    try:
                        await native.writePublishedManifest(manifestId=prepared.id, scopeId=prepared.scopeId,
                            buildIds=prepared.buildIds)
                    finally:
                        native.close()
            try:
                return await self._archive_document(db, user_id=user_id, document_id=document_id,
                    manifestScope=scope, prepared=prepared)
            except ManifestPublicationAdvanced:
                await db.rollback()
        raise ManifestPublicationAdvanced("Namespace manifest kept advancing during archival", isRetryable=True)

    async def _archive_document(
        self, db: AsyncSession, *, user_id: str, document_id: str,
        manifestScope: LexicalScope | None = None, prepared: PreparedManifest | None = None,
    ) -> dict[str, Any] | None:
        if CorpusStorage.resolve_document(document_id).is_demo:
            await db.run_sync(lambda session: authorize_demo_transaction(session, user_id=user_id))
        from shared.core.config import settings
        from shared.services.retrieval.lexical.coordination import LexicalCoordination
        lockedGeneration = None
        if manifestScope is not None:
            await db.run_sync(LexicalCoordination.lockControl)
            lockedGeneration = await db.run_sync(lambda session: lock_namespace_generation(
                session, user_id=user_id, namespace=manifestScope.namespace))
        document = await self._repository.get_document(
            db,
            user_id=user_id,
            document_id=document_id,
            requires_write_lock=True,
        )
        if document is None:
            return None

        if document.status == "archived":
            return document_payload(document)

        previous_namespace = document.namespace
        additive = CorpusStorage.resolve_namespace(previous_namespace).usesAdditivePublication()
        if manifestScope is not None:
            if previous_namespace != manifestScope.namespace or (document.current_indexing_build_id and prepared is None):
                raise ManifestPublicationAdvanced("Document publication changed during archival", isRetryable=True)
            assert lockedGeneration is not None
            generationBefore: int = lockedGeneration.generation
            buildId = document.current_indexing_build_id
            if buildId is not None:
                await db.run_sync(lambda session: BuildSnapshot.capture(session, scope=manifestScope, buildId=buildId))
        elif not additive:
            if settings.KNOWHERE_LEXICAL_BACKEND == "opensearch":
                await db.run_sync(LexicalCoordination.lockControl)
            await db.run_sync(lambda session: lock_namespace_generation(
                session, user_id=user_id, namespace=previous_namespace))
        await self._repository.archive_document(db, document=document)
        generation: int = 0
        if additive:
            document.index_cleanup_after = await db.run_sync(LexicalCoordination.getDatabaseTime) + NATIVE_WRITE_SETTLEMENT
        else:
            await db.run_sync(
                lambda sync_db: remove_document_from_namespace_map_snapshot(
                    sync_db,
                    user_id=user_id,
                    namespace=previous_namespace,
                    document_id=document_id,
                )
            )
            generation = await db.run_sync(
                lambda sync_db: advance_namespace_generation(
                    sync_db,
                    user_id=user_id,
                    namespace=previous_namespace,
                )
            )
        if prepared is not None and lockedGeneration is not None:
            await db.run_sync(lambda session: ManifestPublication.activate(session, prepared,
                previousGeneration=generationBefore, publishedGeneration=generation))
        eventId: str | None = None
        if settings.KNOWHERE_LEXICAL_BACKEND == "opensearch":
            from shared.services.retrieval.lexical.archival import IndexingArchival
            eventId = await db.run_sync(lambda session: IndexingArchival().finalize(session,
                userId=user_id, documentId=document_id, namespace=previous_namespace, generation=generation,
                retainForManifestReads=prepared is not None))
        await db.run_sync(
            lambda sync_db: self._graph_service.remove_document_graph(
                sync_db,
                scope=GraphScope(user_id=user_id, namespace=document.namespace),
                document_id=document_id,
            )
        )
        await db.commit()
        if eventId is not None:
            from shared.services.jobs.lifecycle.webhook_outbox import SyncJobWebhookOutbox
            import asyncio
            await asyncio.to_thread(SyncJobWebhookOutbox().enqueue_event_id_after_commit, eventId)
        try:
            await invalidate_retrieval_cache_namespaces(
                user_id=user_id,
                namespaces=[previous_namespace],
            )
        except Exception as e:
            logger.warning(
                f"Cache invalidation failed after archiving document {document_id}: {e}"
            )
        return document_payload(document)


def _normalize_chunk_type(raw: str | None) -> str:
    return str(raw or "").strip().split("\n", 1)[0].lower()


def _normalize_chunk_type_filter(raw: str | None) -> str | None:
    if raw is None:
        return None
    normalized = _normalize_chunk_type(raw)
    return normalized or None
