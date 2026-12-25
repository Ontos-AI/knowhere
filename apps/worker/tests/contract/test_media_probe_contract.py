from __future__ import annotations

import os

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("TMP_PATH", "/tmp/knowhere-test")
os.environ.setdefault("S3_BUCKET_NAME", "test-uploads")
os.environ.setdefault("S3_ACCESS_KEY_ID", "test")
os.environ.setdefault("S3_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("S3_TEMP_PATH", "/tmp")

import pytest

from app.services.document_parser.formats.media.probe import (
    media_info_from_ffprobe_payload,
)
from app.services.document_parser.formats.media.toolchain import require_media_toolchain
from shared.core.exceptions.domain_exceptions import DependencyMissingException


def test_ffprobe_payload_with_audio_stream() -> None:
    info = media_info_from_ffprobe_payload(
        {
            "format": {"duration": "12.5"},
            "streams": [
                {"codec_type": "video", "codec_name": "h264"},
                {"codec_type": "audio", "codec_name": "aac", "channels": 2},
            ],
        }
    )
    assert info.has_audio is True
    assert info.duration_ms == 12500
    assert info.codec == "aac"
    assert info.channels == 2


def test_ffprobe_payload_without_audio_stream() -> None:
    info = media_info_from_ffprobe_payload(
        {
            "format": {"duration": "1.0"},
            "streams": [{"codec_type": "video", "codec_name": "h264"}],
        }
    )
    assert info.has_audio is False
    assert info.codec is None
    assert info.channels is None
    assert info.duration_ms == 1000


def test_ffprobe_payload_rejects_non_finite_duration() -> None:
    info = media_info_from_ffprobe_payload(
        {
            "format": {"duration": "nan"},
            "streams": [{"codec_type": "audio", "codec_name": "mp3", "channels": 1}],
        }
    )
    assert info.has_audio is True
    assert info.duration_ms is None


def test_require_media_toolchain_fails_when_ffmpeg_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "app.services.document_parser.formats.media.toolchain.shutil.which",
        lambda _name: None,
    )
    with pytest.raises(DependencyMissingException) as exc_info:
        require_media_toolchain()
    assert "ffmpeg" in exc_info.value.internal_message
    assert "ffprobe" in exc_info.value.internal_message
