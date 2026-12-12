from __future__ import annotations

import sys
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock

import pytest

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from tests.support.import_environment import (
    configure_import_environment,
    ensure_import_paths,
)

configure_import_environment()
ensure_import_paths()


def _prepare_api_app_imports() -> None:
    api_root = str(Path(__file__).resolve().parents[2])
    if api_root in sys.path:
        sys.path.remove(api_root)
    sys.path.insert(0, api_root)


def _create_post_only_app() -> FastAPI:
    _prepare_api_app_imports()

    from app.core.exception_handlers import setup_exception_handlers

    app = FastAPI()

    @app.post("/v2/retrieval/query")
    async def query_retrieval() -> dict[str, bool]:
        return {"ok": True}

    setup_exception_handlers(app)
    return app


def _create_invalid_webhook_app() -> FastAPI:
    _prepare_api_app_imports()

    from app.core.exception_handlers import setup_exception_handlers
    from shared.core.exceptions.webhook_exceptions import WebhookConfigException

    app = FastAPI()

    @app.post("/v2/jobs")
    async def create_job() -> dict[str, bool]:
        raise WebhookConfigException(
            user_message="Invalid webhook URL",
            internal_message=(
                "Webhook validation failed: Hostname localhost failed validation"
            ),
        )

    setup_exception_handlers(app)
    return app


async def test_invalid_webhook_config_returns_client_error() -> None:
    app = _create_invalid_webhook_app()
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/v2/jobs")

    assert response.status_code == 400
    response_json = cast(dict[str, object], response.json())
    error = cast(dict[str, object], response_json["error"])
    assert response_json["success"] is False
    assert error["code"] == "INVALID_ARGUMENT"
    assert error["message"] == "Invalid webhook URL"


async def test_get_to_post_only_route_returns_method_not_allowed() -> None:
    app = _create_post_only_app()
    transport = ASGITransport(app=app)

    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/v2/retrieval/query")

    assert response.status_code == 405
    assert response.headers["allow"] == "POST"

    response_json = cast(dict[str, object], response.json())
    error = cast(dict[str, object], response_json["error"])
    assert response_json["success"] is False
    assert error["code"] == "METHOD_NOT_ALLOWED"
    assert error["message"] == "Method not allowed"


@pytest.mark.parametrize(
    "base_url",
    ["https://localhost/v1", "https://user:example@localhost/v1", "http://provider.example.test/v1"],
)
async def test_create_job_rejects_unsafe_byok_before_creating_job(
    monkeypatch: pytest.MonkeyPatch,
    base_url: str,
) -> None:
    _prepare_api_app_imports()
    from app.api.v2.routes import jobs
    from app.core.exception_handlers import setup_exception_handlers
    from app.services.rate_limit.data_structures import CurrentUser

    app: FastAPI = FastAPI()
    app.include_router(jobs.router, prefix="/v2/jobs")
    setup_exception_handlers(app)
    app.dependency_overrides[jobs.get_db] = lambda: None
    app.dependency_overrides[jobs.require_billing_limits] = lambda: CurrentUser("test-user", "guest")
    app.dependency_overrides[jobs.require_write_permission] = lambda: None
    create_job: AsyncMock = AsyncMock()
    monkeypatch.setattr(jobs._document_ingestion_service._creation_service, "create_job", create_job)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/v2/jobs", json={
            "source_type": "file",
            "file_name": "example.png",
            "llm_config": {
                "vision": {"api_key": "test-key", "model": "test-model", "base_url": base_url},
            },
        })

    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "INVALID_ARGUMENT"
    assert error["details"]["reason"] == "INVALID_BYOK_CONFIG"
    assert error["details"]["field"] == "llm_config.vision.base_url"
    create_job.assert_not_awaited()
