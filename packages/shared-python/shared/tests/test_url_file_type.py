from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("TMP_PATH", "/tmp/knowhere-test")
os.environ.setdefault("S3_BUCKET_NAME", "test-uploads")
os.environ.setdefault("S3_TEMP_PATH", "/tmp")

import pytest

from shared.core.exceptions.domain_exceptions import ValidationException
from shared.services.http import url_file_type
from shared.services.http.url_security import HTTPURLValidationResult


@dataclass
class _FakeResponse:
    status_code: int
    headers: dict[str, str] = field(default_factory=dict)


def test_content_type_to_extension_keys_are_all_lowercase() -> None:
    mixed_case_keys = [
        mime for mime in url_file_type.CONTENT_TYPE_TO_EXTENSION if mime != mime.lower()
    ]
    assert mixed_case_keys == []


@pytest.mark.parametrize(
    ("content_type", "expected"),
    [
        ("application/vnd.ms-word.document.macroEnabled.12", ".docx"),
        ("application/vnd.ms-word.template.macroEnabled.12", ".docx"),
        (
            "APPLICATION/VND.MS-WORD.DOCUMENT.MACROENABLED.12; charset=binary",
            ".docx",
        ),
        ("application/pdf; charset=utf-8", ".pdf"),
    ],
)
def test_extension_from_content_type_handles_case_insensitive_mime(
    content_type: str,
    expected: str,
) -> None:
    assert url_file_type._extension_from_content_type(content_type) == expected


@pytest.mark.asyncio
async def test_resolve_file_extension_async_uses_async_url_validation_and_follows_redirects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    validated_urls: list[str] = []

    def _fail_sync_validation(*_args: Any, **_kwargs: Any) -> HTTPURLValidationResult:
        raise AssertionError("sync URL validation should not be called in async path")

    async def _fake_async_validation(url: str) -> HTTPURLValidationResult:
        validated_urls.append(url)
        return HTTPURLValidationResult(
            is_valid=True,
            url=url,
            hostname="example.com",
            validated_ip="93.184.216.34",
        )

    class _FakeAsyncClient:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def head(self, url: str, *, follow_redirects: bool = False) -> _FakeResponse:
            assert follow_redirects is False
            self.calls.append(str(url))
            if len(self.calls) == 1:
                return _FakeResponse(
                    status_code=302,
                    headers={"location": "/download/final"},
                )
            return _FakeResponse(
                status_code=200,
                headers={
                    "content-type": "application/vnd.ms-word.document.macroEnabled.12"
                },
            )

    fake_client = _FakeAsyncClient()
    monkeypatch.setattr(
        url_file_type, "validate_http_url_and_resolve_ip", _fail_sync_validation
    )
    monkeypatch.setattr(
        url_file_type, "validate_http_url_and_resolve_ip_async", _fake_async_validation
    )
    monkeypatch.setattr(
        "shared.services.http.client_pool.get_async_client",
        lambda: fake_client,
    )

    ext = await url_file_type.resolve_file_extension_async(
        "https://example.com/files/report"
    )

    assert ext == ".docx"
    assert validated_urls == [
        "https://example.com/files/report",
        "https://example.com/download/final",
    ]
    assert fake_client.calls == [
        "https://example.com/files/report",
        "https://example.com/download/final",
    ]


@pytest.mark.asyncio
async def test_resolve_file_extension_async_rejects_blocked_redirect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _fake_async_validation(url: str) -> HTTPURLValidationResult:
        if "127.0.0.1" in url:
            return HTTPURLValidationResult(
                is_valid=False,
                url=url,
                error_message="Hostname 127.0.0.1 failed validation",
                failure_reason="hostname_not_allowed",
            )
        return HTTPURLValidationResult(
            is_valid=True,
            url=url,
            hostname="example.com",
            validated_ip="93.184.216.34",
        )

    class _FakeAsyncClient:
        async def head(self, url: str, *, follow_redirects: bool = False) -> _FakeResponse:
            return _FakeResponse(
                status_code=302,
                headers={"location": "http://127.0.0.1/secret.pdf"},
            )

    monkeypatch.setattr(
        url_file_type, "validate_http_url_and_resolve_ip_async", _fake_async_validation
    )
    monkeypatch.setattr(
        "shared.services.http.client_pool.get_async_client",
        lambda: _FakeAsyncClient(),
    )

    with pytest.raises(ValidationException):
        await url_file_type.resolve_file_extension_async(
            "https://example.com/files/report"
        )


def test_resolve_file_extension_sync_resolves_macroenabled_word_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        url_file_type,
        "validate_http_url_and_resolve_ip",
        lambda url: HTTPURLValidationResult(
            is_valid=True,
            url=url,
            hostname="example.com",
            validated_ip="93.184.216.34",
        ),
    )

    class _FakeSyncClient:
        def head(self, url: str, *, follow_redirects: bool = False) -> _FakeResponse:
            assert follow_redirects is False
            return _FakeResponse(
                status_code=200,
                headers={
                    "content-type": "application/vnd.ms-word.template.macroEnabled.12"
                },
            )

    monkeypatch.setattr(
        "shared.services.http.client_pool.get_sync_client",
        lambda: _FakeSyncClient(),
    )

    ext = url_file_type.resolve_file_extension_sync("https://example.com/files/template")
    assert ext == ".docx"
