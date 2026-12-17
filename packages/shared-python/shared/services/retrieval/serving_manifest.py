"""Versioned compression and integrity checks for serving manifests."""

from __future__ import annotations

from shared.services.retrieval.corpus_storage import CorpusStorage
from shared.services.retrieval.indexing_metadata import IndexingMetadata

import hashlib
import json
import time
import zlib
from typing import TYPE_CHECKING, Any, MutableMapping

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from shared.models.database.job_result import JobResult
from shared.services.retrieval.publication_models import DocumentPublicationScope
from shared.services.retrieval.lexical.input_budget import LexicalInputBudget
from shared.services.retrieval.publication_trace_stage import trace_publication_stage
from shared.services.retrieval.settings import HOSTED_ASSET_CHUNK_TYPES

if TYPE_CHECKING:
    from shared.services.jobs.lifecycle.publication_trace import PublicationTrace

SERVING_MANIFEST_FORMAT_VERSION = 1
NAMESPACE_MAP_SNAPSHOT_FORMAT_VERSION = 2

# Body chunk types that can own a Root-parked asset via connect_to. Both
# chunk-track ("text") and page-track ("page") body chunks can embed assets.
_BODY_CHUNK_TYPES = {"text", "page"}


def build_revision_serving_payload(
    db: Session,
    *,
    scope: DocumentPublicationScope,
) -> dict[str, Any]:
    """Build ordered metadata for one published document revision."""
    corpusStorage: CorpusStorage = CorpusStorage.resolve_namespace(scope.namespace)
    document_source_file_name, job_id = db.execute(
        select(corpusStorage.Document.source_file_name, JobResult.job_id)
        .select_from(corpusStorage.Document)
        .join(JobResult, JobResult.id == scope.job_result_id)
        .where(corpusStorage.Document.document_id == scope.document_id)
    ).one()
    LexicalInputBudget.assertCanPublish(db, storage=corpusStorage,
        documentId=scope.document_id, revisionId=scope.job_result_id, doesIncludeGraphMetadata=False)
    sections = list(
        db.execute(
            select(corpusStorage.DocumentSection.section_id,
                corpusStorage.DocumentSection.parent_section_id, corpusStorage.DocumentSection.section_path,
                corpusStorage.DocumentSection.section_title, corpusStorage.DocumentSection.section_level,
                corpusStorage.DocumentSection.summary, corpusStorage.DocumentSection.sort_order)
            .where(corpusStorage.DocumentSection.document_id == scope.document_id)
            .where(corpusStorage.DocumentSection.job_result_id == scope.job_result_id)
            .order_by(corpusStorage.DocumentSection.sort_order, corpusStorage.DocumentSection.section_id)
        )
    )
    chunks = list(
        db.execute(
            select(corpusStorage.DocumentChunk.chunk_id, corpusStorage.DocumentChunk.section_id,
                corpusStorage.DocumentChunk.chunk_type, corpusStorage.DocumentChunk.sort_order,
                *IndexingMetadata.MANIFEST.columns(corpusStorage.DocumentChunk.__table__))
            .where(corpusStorage.DocumentChunk.document_id == scope.document_id)
            .where(corpusStorage.DocumentChunk.job_result_id == scope.job_result_id)
            .order_by(
                corpusStorage.DocumentChunk.sort_order, corpusStorage.DocumentChunk.chunk_id, corpusStorage.DocumentChunk.id
            )
        )
    )
    section_path_by_id = {
        section.section_id: section.section_path for section in sections
    }
    root_asset_ids = {
        chunk.chunk_id
        for chunk in chunks
        if chunk.chunk_type in HOSTED_ASSET_CHUNK_TYPES
        and chunk.section_id is not None
        and section_path_by_id.get(chunk.section_id) == "Root"
    }
    remounted_assets: dict[str, list[str]] = {}
    for chunk in chunks:
        if chunk.chunk_type not in _BODY_CHUNK_TYPES:
            continue
        connections = chunk.connect_to
        if not isinstance(connections, list):
            continue
        targets = [
            str(connection.get("target") or "").strip()
            for connection in connections
            if isinstance(connection, dict)
            and str(connection.get("target") or "").strip() in root_asset_ids
        ]
        if targets:
            remounted_assets[chunk.section_id or ""] = targets

    return {
        "document_id": scope.document_id,
        "job_result_id": scope.job_result_id,
        "job_id": str(job_id),
        "source_file_name": str(
            document_source_file_name or scope.source_file_name or ""
        ),
        "sections": [
            {
                "section_id": section.section_id,
                "parent_section_id": section.parent_section_id,
                "section_path": section.section_path,
                "section_title": section.section_title,
                "section_level": section.section_level,
                "summary": section.summary,
                "sort_order": section.sort_order,
            }
            for section in sections
        ],
        "chunks": [
            {
                "chunk_id": chunk.chunk_id,
                "section_id": chunk.section_id,
                "chunk_type": chunk.chunk_type,
                "sort_order": chunk.sort_order,
                "connect_to": _connection_target_ids({"connect_to": chunk.connect_to}),
            }
            for chunk in chunks
        ],
        "root_asset_ids": sorted(root_asset_ids),
        "remounted_assets_by_section": remounted_assets,
    }


def persist_revision_serving_state(
    db: Session,
    *,
    scope: DocumentPublicationScope,
    trace: PublicationTrace | None = None,
) -> dict[str, Any]:
    """Replace the serving manifest row for one revision atomically.

    Returns the manifest payload so callers can patch the namespace-level MAP
    snapshot without rebuilding it.
    """
    corpusStorage: CorpusStorage = CorpusStorage.resolve_namespace(scope.namespace)
    byte_counts: dict[str, int] | None = {} if trace is not None else None
    with trace_publication_stage(trace, "serving_manifest_prepare"):
        manifest_payload = build_revision_serving_payload(db, scope=scope)
        manifest_bytes, manifest_checksum, manifest_version = encode_serving_manifest(
            manifest_payload, byte_counts=byte_counts
        )
    if trace is not None and byte_counts is not None:
        trace.record_count("manifest_compressed_bytes", byte_counts["compressed"])
        trace.record_count("manifest_uncompressed_bytes", byte_counts["uncompressed"])
    with trace_publication_stage(trace, "serving_manifest_persist"):
        db.execute(
            delete(corpusStorage.RetrievalServingRevisionManifest)
            .where(corpusStorage.RetrievalServingRevisionManifest.document_id == scope.document_id)
            .where(
                corpusStorage.RetrievalServingRevisionManifest.job_result_id == scope.job_result_id
            )
        )
        db.add(
            corpusStorage.RetrievalServingRevisionManifest(
                user_id=scope.user_id,
                namespace=scope.namespace,
                document_id=scope.document_id,
                job_result_id=scope.job_result_id,
                format_version=manifest_version,
                payload_zlib=manifest_bytes,
                checksum=manifest_checksum,
            )
        )
        db.flush()
    return manifest_payload


def _connection_target_ids(metadata: Any) -> list[str]:
    if not isinstance(metadata, dict):
        return []
    connections = metadata.get("connect_to")
    if not isinstance(connections, list):
        return []
    return [
        target
        for connection in connections
        if isinstance(connection, dict)
        for target in [str(connection.get("target") or "").strip()]
        if target
    ]


def encode_serving_manifest(
    payload: dict[str, Any],
    *,
    byte_counts: MutableMapping[str, int] | None = None,
) -> tuple[bytes, str, int]:
    """Return compressed canonical JSON, checksum, and format version."""
    canonical_payload = json.dumps(
        payload,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    checksum = hashlib.sha256(canonical_payload).hexdigest()
    compressed = zlib.compress(canonical_payload)
    if byte_counts is not None:
        byte_counts["compressed"] = len(compressed)
        byte_counts["uncompressed"] = len(canonical_payload)
    return compressed, checksum, SERVING_MANIFEST_FORMAT_VERSION


def decode_serving_manifest(
    payload_zlib: bytes,
    *,
    checksum: str,
    format_version: int,
    timings: MutableMapping[str, float] | None = None,
) -> dict[str, Any]:
    """Validate and decode one persisted serving manifest."""
    if format_version != SERVING_MANIFEST_FORMAT_VERSION:
        raise ValueError(f"unsupported serving manifest version: {format_version}")

    return _decode_compressed_json(
        payload_zlib,
        checksum=checksum,
        timings=timings,
        compression_error="invalid serving manifest compression",
        checksum_error="serving manifest checksum mismatch",
        json_error="invalid serving manifest JSON",
        object_error="serving manifest payload must be an object",
    )


def _decode_compressed_json(
    payload_zlib: bytes,
    *,
    checksum: str,
    timings: MutableMapping[str, float] | None,
    compression_error: str,
    checksum_error: str,
    json_error: str,
    object_error: str,
) -> dict[str, Any]:
    """Decompress, validate, and decode a canonical JSON payload."""

    started = time.perf_counter()
    try:
        canonical_payload = zlib.decompress(payload_zlib)
    except zlib.error as exc:
        raise ValueError(compression_error) from exc
    if timings is not None:
        timings["decompress_seconds"] = time.perf_counter() - started

    checksum_started = time.perf_counter()
    actual_checksum = hashlib.sha256(canonical_payload).hexdigest()
    if actual_checksum != checksum:
        raise ValueError(checksum_error)
    if timings is not None:
        timings["checksum_seconds"] = time.perf_counter() - checksum_started

    json_started = time.perf_counter()
    try:
        decoded = json.loads(canonical_payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(json_error) from exc
    if timings is not None:
        timings["json_decode_seconds"] = time.perf_counter() - json_started
        timings["compressed_bytes"] = float(len(payload_zlib))
        timings["decompressed_bytes"] = float(len(canonical_payload))
        timings["decode_seconds"] = time.perf_counter() - started
    if not isinstance(decoded, dict):
        raise ValueError(object_error)
    return decoded


def encode_namespace_map_snapshot(
    payload: dict[str, Any],
    *,
    byte_counts: MutableMapping[str, int] | None = None,
    assume_canonical: bool = False,
) -> tuple[bytes, str, int]:
    """Encode the routing-only namespace snapshot using its own format version.

    Publication patches decode an already validated snapshot, replace one
    document, and encode it again. ``assume_canonical`` skips rebuilding every
    unchanged section and chunk dict in that hot path while retaining the
    validating normalization path for external callers.
    """
    documents = payload.get("documents")
    if not isinstance(documents, dict):
        raise ValueError("namespace snapshot documents must be an object")
    if assume_canonical:
        routing_documents = {
            str(document_id): raw_document
            for document_id, raw_document in documents.items()
        }
        compressed, checksum, _ = encode_serving_manifest(
            {"documents": routing_documents}, byte_counts=byte_counts
        )
        return compressed, checksum, NAMESPACE_MAP_SNAPSHOT_FORMAT_VERSION
    routing_documents: dict[str, dict[str, object]] = {}
    for document_id, raw_document in documents.items():
        if not isinstance(raw_document, dict):
            raise ValueError(
                f"namespace snapshot document is not an object: {document_id}"
            )
        raw_sections = raw_document.get("sections")
        raw_chunks = raw_document.get("chunks")
        if not isinstance(raw_sections, list) or not isinstance(raw_chunks, list):
            raise ValueError(f"namespace snapshot records are invalid: {document_id}")
        sections: list[dict[str, object]] = []
        for section in raw_sections:
            if not isinstance(section, dict) or not str(
                section.get("section_id") or ""
            ):
                raise ValueError(
                    f"namespace snapshot section is invalid: {document_id}"
                )
            sections.append(
                {
                    key: section[key]
                    for key in (
                        "section_id",
                        "parent_section_id",
                        "section_path",
                        "section_title",
                        "section_level",
                        "summary",
                        "sort_order",
                    )
                    if key in section
                }
            )
        chunks: list[dict[str, object]] = []
        for chunk in raw_chunks:
            if not isinstance(chunk, dict) or not str(chunk.get("chunk_id") or ""):
                raise ValueError(f"namespace snapshot chunk is invalid: {document_id}")
            chunks.append(
                {
                    key: chunk[key]
                    for key in (
                        "chunk_id",
                        "section_id",
                        "chunk_type",
                        "sort_order",
                        "connect_to",
                    )
                    if key in chunk
                }
            )
        routing_documents[str(document_id)] = {
            "job_result_id": raw_document.get("job_result_id"),
            "job_id": raw_document.get("job_id"),
            "sections": sections,
            "chunks": chunks,
            "root_asset_ids": raw_document.get("root_asset_ids") or [],
            "remounted_assets_by_section": raw_document.get(
                "remounted_assets_by_section"
            )
            or {},
        }
    compressed, checksum, _ = encode_serving_manifest(
        {"documents": routing_documents}, byte_counts=byte_counts
    )
    return compressed, checksum, NAMESPACE_MAP_SNAPSHOT_FORMAT_VERSION


def decode_namespace_map_snapshot(
    payload_zlib: bytes,
    *,
    checksum: str,
    format_version: int,
    timings: MutableMapping[str, float] | None = None,
) -> dict[str, Any]:
    """Decode namespace snapshots, retaining compatibility with legacy v1 rows."""
    if format_version == SERVING_MANIFEST_FORMAT_VERSION:
        return decode_serving_manifest(
            payload_zlib,
            checksum=checksum,
            format_version=SERVING_MANIFEST_FORMAT_VERSION,
            timings=timings,
        )
    if format_version != NAMESPACE_MAP_SNAPSHOT_FORMAT_VERSION:
        raise ValueError(f"unsupported namespace snapshot version: {format_version}")
    return _decode_compressed_json(
        payload_zlib,
        checksum=checksum,
        timings=timings,
        compression_error="invalid namespace snapshot compression",
        checksum_error="namespace snapshot checksum mismatch",
        json_error="invalid namespace snapshot JSON",
        object_error="namespace snapshot payload must be an object",
    )
