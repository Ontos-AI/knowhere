"""The parser's one model call API: requests, messages, model names, JSON replies."""

from __future__ import annotations

import base64
import os
from pathlib import Path
from typing import Any

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("TMP_PATH", "/tmp/knowhere-test")
os.environ.setdefault("S3_BUCKET_NAME", "test-uploads")
os.environ.setdefault("S3_ACCESS_KEY_ID", "test")
os.environ.setdefault("S3_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("S3_TEMP_PATH", "/tmp")

import pytest

from shared.core.config import settings
from shared.services.ai import llm_overrides
from shared.services.ai.model_call import (
    ModelImage,
    ModelReplyFormatError,
    ModelRequest,
    asset_model,
    build_messages,
    call_model,
    default_model,
    hierarchy_model,
    parse_json_reply,
    uses_request_credentials,
)

_BYOK_CONFIG: dict[str, str] = {
    "api_key": "test-byok-key",
    "model": "byok-model",
    "base_url": "https://provider.example.test/v1",
}


class _RecordingClient:
    def __init__(self, reply: str = "ok") -> None:
        self.reply = reply
        self.calls: list[dict[str, Any]] = []

    def chat_completion_with_usage(self, **kwargs: Any) -> tuple[str, dict[str, int]]:
        self.calls.append(kwargs)
        return self.reply, {"total_tokens": 3}


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> tuple[_RecordingClient, list[dict[str, Any]]]:
    recording = _RecordingClient()
    resolved: list[dict[str, Any]] = []

    def get_client(**kwargs: Any) -> _RecordingClient:
        resolved.append(kwargs)
        return recording

    monkeypatch.setattr(
        "shared.services.ai.openai_compatible_client_sync.get_openai_client", get_client
    )
    return recording, resolved


@pytest.fixture
def byok() -> Any:
    token = llm_overrides.set_llm_overrides_async(_BYOK_CONFIG)
    yield
    llm_overrides.reset_llm_overrides_async(token)


def test_text_prompt_is_one_string_message_after_the_system_message() -> None:
    request = ModelRequest(
        usage_task="parser.test", channel="text", system="be brief", prompt=["hello"]
    )

    assert build_messages(request) == [
        {"role": "system", "content": "be brief"},
        {"role": "user", "content": "hello"},
    ]


def test_images_and_text_keep_their_order() -> None:
    request = ModelRequest(
        usage_task="parser.test",
        channel="vision",
        prompt=["look", "--- Page 1 ---", ModelImage.from_base64("AAA"), "end"],
    )

    assert build_messages(request) == [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "look"},
                {"type": "text", "text": "--- Page 1 ---"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}},
                {"type": "text", "text": "end"},
            ],
        }
    ]


@pytest.mark.parametrize(
    ("suffix", "mime"),
    [(".png", "image/png"), (".JPG", "image/jpeg"), (".webp", "image/webp"), (".bin", "image/png")],
)
def test_image_from_path_follows_its_suffix(tmp_path: Path, suffix: str, mime: str) -> None:
    path = tmp_path / f"page{suffix}"
    path.write_bytes(b"image-bytes")

    image = ModelImage.from_path(path)

    assert image.url == f"data:{mime};base64,{base64.b64encode(b'image-bytes').decode()}"
    assert image.path == str(path)


def test_call_sends_only_the_options_the_request_sets(
    client: tuple[_RecordingClient, list[dict[str, Any]]],
) -> None:
    recording, _resolved = client

    reply = call_model(ModelRequest(usage_task="parser.test", channel="text", prompt=["hi"]))

    assert reply.content == "ok"
    assert reply.usage == {"total_tokens": 3}
    assert recording.calls == [
        {
            "messages": [{"role": "user", "content": "hi"}],
            "model": settings.NORMOL_MODEL,
            "temperature": 0.1,
            "max_tokens": 4096,
            "usage_task": "parser.test",
        }
    ]


def test_call_passes_top_p_timeout_and_json_mode(
    client: tuple[_RecordingClient, list[dict[str, Any]]],
) -> None:
    recording, _resolved = client

    call_model(
        ModelRequest(
            usage_task="parser.test",
            channel="vision",
            prompt=["hi"],
            model="named-vlm",
            temperature=0.0,
            max_tokens=12,
            top_p=0.5,
            timeout=60,
            json_mode=True,
        )
    )

    sent = recording.calls[0]
    assert sent["model"] == "named-vlm"
    assert sent["temperature"] == 0.0
    assert sent["max_tokens"] == 12
    assert sent["top_p"] == 0.5
    assert sent["timeout"] == 60
    assert sent["response_format"] == {"type": "json_object"}


def test_vision_requests_default_to_the_image_model(
    client: tuple[_RecordingClient, list[dict[str, Any]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recording, _resolved = client
    monkeypatch.setattr(settings, "IMAGE_MODEL", "vision-a")

    call_model(ModelRequest(usage_task="parser.test", channel="vision", prompt=["hi"]))

    assert recording.calls[0]["model"] == "vision-a"


@pytest.mark.usefixtures("byok")
def test_request_credentials_replace_the_server_model(
    client: tuple[_RecordingClient, list[dict[str, Any]]],
) -> None:
    recording, resolved = client

    reply = call_model(
        ModelRequest(usage_task="parser.test", channel="text", prompt=["hi"], model="server")
    )

    assert reply.model == "byok-model"
    assert recording.calls[0]["model"] == "byok-model"
    assert resolved == [
        {
            "model": "byok-model",
            "api_key": "test-byok-key",
            "api_url": "https://provider.example.test/v1",
        }
    ]
    assert uses_request_credentials("text")
    assert uses_request_credentials("vision")


def test_server_credentials_are_not_request_credentials() -> None:
    assert not uses_request_credentials("text")
    assert not uses_request_credentials("vision")


@pytest.mark.parametrize(
    "content",
    [
        '{"a": 1}',
        '```json\n{"a": 1}\n```',
        'Here it is:\n```json\n{"a": 1}\n```',
        '```\n{"a": 1}\n```',
        '{"a":\x01 1}',
    ],
)
def test_json_reply_tolerates_fences_and_control_characters(content: str) -> None:
    assert parse_json_reply(content) == {"a": 1}


@pytest.mark.parametrize("content", ["", "not json", '{"a": 1'])
def test_unparseable_json_reply_raises(content: str) -> None:
    with pytest.raises(ModelReplyFormatError):
        parse_json_reply(content)


def test_model_names_follow_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "NORMOL_MODEL", "text-a")
    monkeypatch.setattr(settings, "IMAGE_MODEL", "vision-a")
    monkeypatch.setattr(settings, "HIERARCHY_LLM_MODEL", "")

    assert default_model("text") == "text-a"
    assert default_model("vision") == "vision-a"
    assert hierarchy_model() == "text-a"

    monkeypatch.setattr(settings, "HIERARCHY_LLM_MODEL", "outline-a")
    assert hierarchy_model() == "outline-a"


def test_asset_model_follows_image_model_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "IMAGE_MODEL", "vision-a")
    monkeypatch.setattr(settings, "ASSET_MODEL", "")

    assert asset_model() == "vision-a"


def test_asset_model_uses_asset_model_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "IMAGE_MODEL", "vision-a")
    monkeypatch.setattr(settings, "ASSET_MODEL", "vision-b")

    assert asset_model() == "vision-b"
