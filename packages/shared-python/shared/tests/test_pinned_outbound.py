from __future__ import annotations

import os
from pathlib import Path
from typing import Any

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("TMP_PATH", "/tmp/knowhere-test")
os.environ.setdefault("S3_BUCKET_NAME", "test-uploads")
os.environ.setdefault("S3_TEMP_PATH", "/tmp")

import pytest

from shared.core.exceptions.domain_exceptions import ValidationException
from shared.services.http import pinned_outbound


class _FakeResponse:
    def __init__(self, status: int, chunks: list[bytes]) -> None:
        self.status = status
        self._chunks = chunks
        self.released = False
        self.closed = False

    def stream(self, _amt: int = 65536):
        yield from self._chunks

    def release_conn(self) -> None:
        self.released = True

    def close(self) -> None:
        self.closed = True


class _FakePool:
    def __init__(self, response: _FakeResponse | None = None, *, error: Exception | None = None) -> None:
        self._response = response
        self._error = error
        self.closed = False
        self.urlopen_calls: list[dict[str, Any]] = []

    def urlopen(self, method: str, url: str, **kwargs: Any) -> _FakeResponse:
        self.urlopen_calls.append({"method": method, "url": url, "kwargs": kwargs})
        if self._error is not None:
            raise self._error
        assert self._response is not None
        return self._response

    def close(self) -> None:
        self.closed = True


def test_download_pinned_outbound_file_closes_pool_on_success(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    response = _FakeResponse(status=200, chunks=[b"hello ", b"world"])
    pool = _FakePool(response)

    monkeypatch.setattr(
        pinned_outbound,
        "PinnedHTTPSConnectionPool",
        lambda *args, **kwargs: pool,
    )

    result = pinned_outbound.download_pinned_outbound_file(
        url="https://example.com/files/doc.pdf?v=1",
        pinned_ip="93.184.216.34",
        timeout_seconds=10.0,
        user_agent="Knowhere-Test/1.0",
        temp_dir=str(tmp_path),
    )

    assert result.status == 200
    assert Path(result.temp_file_path).read_bytes() == b"hello world"
    assert response.released is True
    assert response.closed is True
    assert pool.closed is True
    assert pool.urlopen_calls[0]["url"] == "/files/doc.pdf?v=1"
    assert pool.urlopen_calls[0]["kwargs"]["headers"]["Host"] == "example.com"


def test_download_pinned_outbound_file_closes_pool_and_removes_temp_file_on_http_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    response = _FakeResponse(status=404, chunks=[])
    pool = _FakePool(response)

    monkeypatch.setattr(
        pinned_outbound,
        "PinnedHTTPConnectionPool",
        lambda *args, **kwargs: pool,
    )

    with pytest.raises(ValidationException):
        pinned_outbound.download_pinned_outbound_file(
            url="http://example.com:8080/missing.pdf",
            pinned_ip="93.184.216.34",
            timeout_seconds=10.0,
            user_agent="Knowhere-Test/1.0",
            temp_dir=str(tmp_path),
        )

    assert response.released is True
    assert response.closed is True
    assert pool.closed is True
    assert list(tmp_path.iterdir()) == []


def test_download_pinned_outbound_file_closes_pool_on_urlopen_exception(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    pool = _FakePool(error=RuntimeError("connection reset"))

    monkeypatch.setattr(
        pinned_outbound,
        "PinnedHTTPSConnectionPool",
        lambda *args, **kwargs: pool,
    )

    with pytest.raises(RuntimeError, match="connection reset"):
        pinned_outbound.download_pinned_outbound_file(
            url="https://example.com/files/doc.pdf",
            pinned_ip="93.184.216.34",
            timeout_seconds=10.0,
            user_agent="Knowhere-Test/1.0",
            temp_dir=str(tmp_path),
        )

    assert pool.closed is True
    assert list(tmp_path.iterdir()) == []
