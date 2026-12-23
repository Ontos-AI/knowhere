from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("TMP_PATH", "/tmp/knowhere-test")
os.environ.setdefault("S3_BUCKET_NAME", "test-uploads")
os.environ.setdefault("S3_ACCESS_KEY_ID", "test")
os.environ.setdefault("S3_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("S3_TEMP_PATH", "/tmp")

from shared.core.exceptions.domain_exceptions import ValidationException
from shared.models.schemas.job import JobCreate, JobCreateV2


def _build_job_create(**values: object) -> JobCreate:
    return JobCreate.model_validate(values)


def _build_job_create_v2(**values: object) -> JobCreateV2:
    return JobCreateV2.model_validate(values)


@pytest.mark.asyncio
async def test_replacement_creates_a_new_document_in_the_validated_scope(monkeypatch) -> None:
    from unittest.mock import AsyncMock

    from app.services.document_ingestion import service
    from app.services.document_ingestion.command import build_v2_ingestion_command
    from app.services.document_ingestion.scope_service import DocumentRepository
    from app.services.rate_limit.data_structures import CurrentUser

    from shared.core.config import settings

    monkeypatch.setattr(settings, "KNOWHERE_LEXICAL_BACKEND", "opensearch")
    get_document = AsyncMock(return_value=SimpleNamespace(
        document_id="doc_current", namespace="origin-library", status="active",
    ))
    monkeypatch.setattr(DocumentRepository, "get_document", get_document)
    monkeypatch.setattr(service, "find_active_job_for_document", AsyncMock(return_value=None))
    command = build_v2_ingestion_command(
        payload=_build_job_create_v2(
            source_type="file", file_name="source.pdf", replaces_document_id="doc_current",
        ),
        file_extension=".pdf",
    )

    scope = await service.DocumentIngestionService()._resolve_scope(
        AsyncMock(), command=command, current_user=CurrentUser(user_id="owner", user_tier="free"),
    )

    assert scope.document_id.startswith("doc_") and scope.document_id != "doc_current"
    assert scope.namespace == "origin-library"
    assert scope.job_metadata["replaces_document_id"] == "doc_current"
    get_document.assert_awaited_once()


@pytest.mark.parametrize("file_extension", [".pdf", ".pptx"])
def test_v1_ingestion_command_resolves_page_memory_for_pdf_and_pptx(
    file_extension: str,
) -> None:
    from app.services.document_ingestion.command import build_v1_ingestion_command

    command = build_v1_ingestion_command(
        payload=_build_job_create(source_type="file", file_name=f"policy{file_extension}"),
        file_extension=file_extension,
    )

    assert command.api_version == "v1"
    assert command.parse_track == "page_memory"
    assert command.processing_generation == "page_memory"
    assert command.page_memory_config is not None
    assert command.page_memory_config.fine_text_extractor == "none"


def test_v1_ingestion_command_uses_chunk_for_non_page_memory_formats() -> None:
    from app.services.document_ingestion.command import build_v1_ingestion_command

    command = build_v1_ingestion_command(
        payload=_build_job_create(source_type="file", file_name="policy.docx"),
        file_extension=".docx",
    )

    assert command.api_version == "v1"
    assert command.parse_track == "chunk"
    assert command.processing_generation == "legacy_chunk"
    assert command.page_memory_config is None


@pytest.mark.parametrize("file_extension", [".pdf", ".pptx"])
def test_v2_ingestion_command_resolves_page_memory_for_current_v2_formats(
    file_extension: str,
) -> None:
    from app.services.document_ingestion.command import build_v2_ingestion_command

    command = build_v2_ingestion_command(
        payload=_build_job_create_v2(
            source_type="file",
            file_name=f"policy{file_extension}",
        ),
        file_extension=file_extension,
    )

    assert command.api_version == "v2"
    assert command.parse_track == "page_memory"
    assert command.processing_generation == "page_memory"
    assert command.page_memory_config is not None
    assert command.page_memory_config.max_pages == 1500


def test_v2_ingestion_command_uses_chunk_for_future_v2_formats_until_supported() -> None:
    from app.services.document_ingestion.command import build_v2_ingestion_command

    command = build_v2_ingestion_command(
        payload=_build_job_create_v2(source_type="file", file_name="policy.docx"),
        file_extension=".docx",
    )

    assert command.api_version == "v2"
    assert command.parse_track == "chunk"
    assert command.processing_generation == "legacy_chunk"
    assert command.page_memory_config is None


def test_v1_accepts_deprecated_chunk_parse_track_as_noop() -> None:
    from app.services.document_ingestion.service import (
        _validate_public_mode_selector_fields,
    )
    from shared.models.schemas.job_metadata import JobMetadataHelper

    payload = _build_job_create(
        source_type="file",
        file_name="policy.pdf",
        parse_track="chunk",
    )

    _validate_public_mode_selector_fields(payload, api_version="v1")
    metadata = JobMetadataHelper.create_from_request(payload)
    original_request = metadata["original_request"]

    assert isinstance(original_request, dict)
    assert "parse_track" not in original_request


def test_v1_rejects_null_deprecated_parse_track() -> None:
    from app.services.document_ingestion.service import (
        _validate_public_mode_selector_fields,
    )

    payload = _build_job_create(
        source_type="file",
        file_name="policy.pdf",
        parse_track=None,
    )

    with pytest.raises(ValidationException) as exc_info:
        _validate_public_mode_selector_fields(payload, api_version="v1")

    assert "API version" in exc_info.value.user_message


def test_v1_rejects_deprecated_page_memory_parse_track() -> None:
    from app.services.document_ingestion.service import (
        _validate_public_mode_selector_fields,
    )

    payload = _build_job_create(
        source_type="file",
        file_name="policy.pdf",
        parse_track="page_memory",
    )

    with pytest.raises(ValidationException) as exc_info:
        _validate_public_mode_selector_fields(payload, api_version="v1")

    assert "Use /v2/jobs" in exc_info.value.user_message


def test_v2_rejects_public_parse_track_selector() -> None:
    from app.services.document_ingestion.service import (
        _validate_public_mode_selector_fields,
    )

    payload = _build_job_create_v2(
        source_type="file",
        file_name="policy.pdf",
        parse_track="chunk",
    )

    with pytest.raises(ValidationException) as exc_info:
        _validate_public_mode_selector_fields(payload, api_version="v2")

    assert "API version" in exc_info.value.user_message


def test_public_job_create_rejects_unknown_top_level_fields() -> None:
    from app.services.document_ingestion.service import (
        _validate_public_mode_selector_fields,
    )

    payload = _build_job_create(
        source_type="file",
        file_name="policy.pdf",
        processing_generation="page_memory",
    )

    with pytest.raises(ValidationException) as exc_info:
        _validate_public_mode_selector_fields(payload, api_version="v1")

    assert "Unsupported job-create fields" in exc_info.value.user_message
    assert exc_info.value.details["violations"] == [
        {
            "field": "processing_generation",
            "description": "Remove this unsupported top-level field",
        }
    ]


def test_public_job_create_schemas_do_not_advertise_parse_track() -> None:
    v1_schema = JobCreate.model_json_schema()
    v2_schema = JobCreateV2.model_json_schema()

    assert "parse_track" not in v1_schema["properties"]
    assert "parse_track" not in v2_schema["properties"]
    assert "ingestion_mode" not in v1_schema["properties"]
    assert "ingestion_mode" in v2_schema["properties"]
    assert v1_schema["additionalProperties"] is False
    assert v2_schema["additionalProperties"] is False


def test_v2_progressive_ingestion_mode_rejected_for_unsupported_formats() -> None:
    import asyncio
    from unittest.mock import AsyncMock

    from shared.models.schemas.parse_track import allows_progressive_ingestion
    from app.services.document_ingestion.service import DocumentIngestionService
    from app.services.rate_limit.data_structures import CurrentUser
    from shared.models.schemas.job_metadata import JobMetadataHelper

    payload = _build_job_create_v2(
        source_type="file",
        file_name="policy.png",
        ingestion_mode="progressive",
    )
    meta = JobMetadataHelper.create_from_request(payload, api_version="v2")
    assert JobMetadataHelper.get_ingestion_mode(meta) == "progressive"
    assert JobMetadataHelper.get_ingestion_mode({}) == "full"
    assert allows_progressive_ingestion(parse_track="chunk", file_extension=".png") is False

    svc = DocumentIngestionService(
        creation_service=AsyncMock(),
        confirmation_service=AsyncMock(),
        job_admission_service=AsyncMock(),
    )
    with pytest.raises(ValidationException) as exc_info:
        asyncio.run(
            svc.create_v2_job(
                AsyncMock(),
                payload=payload,
                current_user=CurrentUser(user_id="u1", user_tier="pro"),
            )
        )
    assert exc_info.value.details["violations"][0]["field"] == "ingestion_mode"


@pytest.mark.parametrize("file_extension", [".docx", ".md", ".txt"])
def test_v2_progressive_ingestion_mode_allowed_for_chunk_formats(
    file_extension: str,
) -> None:
    from app.services.document_ingestion.command import build_v2_ingestion_command
    from shared.models.schemas.parse_track import allows_progressive_ingestion

    payload = _build_job_create_v2(
        source_type="file",
        file_name=f"policy{file_extension}",
        ingestion_mode="progressive",
    )
    command = build_v2_ingestion_command(
        payload=payload,
        file_extension=file_extension,
    )

    assert command.parse_track == "chunk"
    assert command.ingestion_mode == "progressive"
    assert allows_progressive_ingestion(
        parse_track=command.parse_track,
        file_extension=file_extension,
    )


@pytest.mark.parametrize("file_extension", [".docx", ".md", ".txt"])
def test_v2_service_accepts_progressive_for_chunk_formats(
    file_extension: str,
) -> None:
    import asyncio
    from unittest.mock import AsyncMock

    from app.services.document_ingestion.service import DocumentIngestionService
    from app.services.rate_limit.data_structures import CurrentUser

    payload = _build_job_create_v2(
        source_type="file",
        file_name=f"policy{file_extension}",
        ingestion_mode="progressive",
    )
    creation_service = AsyncMock()
    creation_service.create_job = AsyncMock(return_value={"job_id": "job_ok"})
    svc = DocumentIngestionService(
        creation_service=creation_service,
        confirmation_service=AsyncMock(),
        job_admission_service=AsyncMock(),
    )
    svc._resolve_scope = AsyncMock(return_value=object())  # noqa: SLF001
    asyncio.run(
        svc.create_v2_job(
            AsyncMock(),
            payload=payload,
            current_user=CurrentUser(user_id="u1", user_tier="pro"),
        )
    )
    creation_service.create_job.assert_awaited()


def test_v2_job_polling_system_rule_matches_before_default() -> None:
    from app.services.rate_limit.data_structures import SystemLimitRule
    from app.services.rate_limit.system_limit import find_system_rule

    rules = [
        SystemLimitRule(
            method="GET",
            api_pattern="/v2/jobs/*",
            priority=200,
            limit=200,
        ),
        SystemLimitRule(
            method="*",
            api_pattern="*",
            priority=9999,
            limit=1000,
        ),
    ]

    rule = find_system_rule("GET", "/v2/jobs/job_123", rules)

    assert rule.api_pattern == "/v2/jobs/*"
    assert rule.limit == 200


def test_v2_jobs_documents_and_retrieval_routes_are_registered_in_openapi() -> None:
    from main import app

    paths = set(app.openapi()["paths"])

    assert any(path.endswith("/v2/jobs") for path in paths)
    assert any(path.endswith("/v2/jobs/{job_id}") for path in paths)
    assert any(path.endswith("/v2/jobs/{job_id}/confirm-upload") for path in paths)
    assert any(path.endswith("/v2/documents") for path in paths)
    assert any(
        path.endswith("/v2/documents/{document_id}/files/page-citation-source")
        for path in paths
    )
    assert not any(
        path.endswith("/v1/documents/{document_id}/files/page-citation-source")
        for path in paths
    )
    assert any(path.endswith("/v2/retrieval/query") for path in paths)
    assert any(path.endswith("/v2/retrieval/tools/invoke") for path in paths)


@pytest.mark.parametrize(
    "path",
    [
        "/v2/jobs",
        "/v2/jobs/job_123",
        "/v2/documents",
        "/v2/documents/doc_123",
        "/v2/documents/doc_123/files/page-citation-source",
        "/v2/retrieval/query",
        "/v2/retrieval/tools/invoke",
    ],
)
def test_guest_route_policy_allows_v2_jobs_documents_and_retrieval(path: str) -> None:
    from app.services.rate_limit.data_structures import RouteAdmissionContext
    from app.services.rate_limit.job_admission_route_policy_service import (
        JobAdmissionRoutePolicyService,
    )

    JobAdmissionRoutePolicyService().enforce_guest_api_key_scope(
        route_context=RouteAdmissionContext(
            method="GET",
            path=path,
            limit_identifier=path,
        ),
        user_tier="guest",
    )


@pytest.mark.parametrize("file_extension", [".xlsx", ".xls", ".csv", ".tsv"])
@pytest.mark.parametrize("ingestion_mode", ["full", "progressive"])
def test_spreadsheets_resolve_to_sheet_track(
    file_extension: str,
    ingestion_mode: str,
) -> None:
    from app.services.document_ingestion.command import build_v2_ingestion_command
    from shared.models.schemas.parse_track import allows_progressive_ingestion

    payload = _build_job_create_v2(
        source_type="file",
        file_name=f"budget{file_extension}",
        ingestion_mode=ingestion_mode,
    )
    command = build_v2_ingestion_command(
        payload=payload,
        file_extension=file_extension,
    )

    assert command.parse_track == "sheet"
    assert command.processing_generation == "legacy_chunk"
    assert command.page_memory_config is None
    assert command.ingestion_mode == ingestion_mode
    assert allows_progressive_ingestion(
        parse_track=command.parse_track,
        file_extension=file_extension,
    )


@pytest.mark.parametrize(
    "file_extension",
    [
        ".mp3",
        ".wav",
        ".m4a",
        ".aac",
        ".flac",
        ".ogg",
        ".opus",
        ".mp4",
        ".mov",
        ".webm",
        ".mkv",
    ],
)
@pytest.mark.parametrize("ingestion_mode", ["full", "progressive"])
def test_media_sources_resolve_to_media_track(
    file_extension: str,
    ingestion_mode: str,
) -> None:
    from app.services.document_ingestion.command import (
        build_v1_ingestion_command,
        build_v2_ingestion_command,
    )
    from shared.models.schemas.parse_track import allows_progressive_ingestion

    v1_command = build_v1_ingestion_command(
        payload=_build_job_create(source_type="file", file_name=f"talk{file_extension}"),
        file_extension=file_extension,
    )
    v2_payload = _build_job_create_v2(
        source_type="file",
        file_name=f"talk{file_extension}",
        ingestion_mode=ingestion_mode,
    )
    v2_command = build_v2_ingestion_command(
        payload=v2_payload,
        file_extension=file_extension,
    )

    assert v1_command.parse_track == "media"
    assert v1_command.processing_generation == "legacy_chunk"
    assert v1_command.page_memory_config is None
    assert v2_command.parse_track == "media"
    assert v2_command.processing_generation == "legacy_chunk"
    assert v2_command.page_memory_config is None
    assert v2_command.ingestion_mode == ingestion_mode
    assert allows_progressive_ingestion(
        parse_track=v2_command.parse_track,
        file_extension=file_extension,
    )
