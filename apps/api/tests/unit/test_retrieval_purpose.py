"""The retrieval request's purpose reaches the retrieval plan unchanged."""

from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

# Contract fixtures reload app modules. Keep the router and its patched
# execution module from the same import generation.
from app.api.v1.routes import retrieval
from app.api.v2.routes import retrieval as v2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({}, "explicit"),
        ({"purpose": "explicit"}, "explicit"),
        ({"purpose": "automatic"}, "automatic"),
        ({"purpose": "background"}, "background"),
    ],
)
async def test_purpose_reaches_retrieval(
    monkeypatch: pytest.MonkeyPatch, body: dict[str, str], expected: str
) -> None:
    received: dict[str, Any] = {}

    async def run(**keywords: Any) -> dict[str, Any]:
        received.update(keywords)
        return {}

    monkeypatch.setattr(retrieval, "run_retrieval_query", run)

    await retrieval.execute_retrieval_query(
        v2.RetrievalQueryRequestV2(namespace="ns", query="topic", **body),
        SimpleNamespace(user_id="user"),
        SimpleNamespace(in_transaction=lambda: False),
    )

    assert received["purpose"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("include_urls", [None, True, False])
async def test_v2_page_links_are_independent_of_image_bytes(
    monkeypatch: pytest.MonkeyPatch, include_urls: bool | None
) -> None:
    import httpx
    from fastapi import FastAPI

    app = FastAPI()
    app.include_router(v2.router, prefix="/v2/retrieval")
    app.dependency_overrides[v2.with_current_user] = lambda: SimpleNamespace(user_id="user")
    app.dependency_overrides[v2.get_db] = lambda: SimpleNamespace(in_transaction=lambda: False)

    async def search(**arguments: Any) -> dict[str, Any]:
        assert arguments["include_images"] is False
        assert arguments["include_page_asset_urls"] is (include_urls is not False)
        return {"namespace": "ns", "query": "topic", "router_used": "classic_topk", "results": []}

    monkeypatch.setattr(retrieval, "run_retrieval_query", search)
    body: dict[str, object] = {"query": "topic", "purpose": "automatic", "include_images": False}
    if include_urls is not None:
        body["include_page_asset_urls"] = include_urls
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post("/v2/retrieval/query", json=body)
    assert response.status_code == 200


def test_unknown_purpose_is_rejected() -> None:
    with pytest.raises(ValidationError):
        retrieval.RetrievalQueryRequest(query="topic", purpose="scheduled")
