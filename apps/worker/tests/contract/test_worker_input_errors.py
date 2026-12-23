import base64
import io
import os
from pathlib import Path

import httpx
import pytest
from PIL import Image

from shared.core.exceptions.domain_exceptions import ImageParsingException, TextParsingException
from shared.core.exceptions import RETRYABLE_EXCEPTIONS


def test_invalid_text_is_actionable(tmp_path: Path) -> None:
    from app.services.document_parser.formats.text.parser import parse_texts

    path = tmp_path / "text.txt"
    path.write_bytes(b"invalid\xff")
    with pytest.raises(TextParsingException) as error:
        parse_texts(str(path))
    assert "UTF-8" in error.value.user_message
    assert not isinstance(error.value, RETRYABLE_EXCEPTIONS)


@pytest.mark.parametrize("status", [200, 413, 400])
def test_provider_rejection_changes_input_once(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    from shared.services.ai import openai_compatible_client_sync as module

    requests: list[bytes] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request.content)
        if len(requests) == 1 or status != 200:
            return httpx.Response(413 if status == 200 else status, json={"error": {"message": "Unsupported image format"}})
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as transport:
        monkeypatch.setattr(module, "get_sync_client", lambda: transport)
        monkeypatch.setattr(module, "_should_mock_llm_calls", lambda: False)
        client = module.OpenAICompatibleClientSync(api_key="test", default_model="deepseek-flash")
        stream = io.BytesIO()
        Image.frombytes("RGB", (256, 256), os.urandom(256 * 256 * 3)).save(stream, "PNG")
        original = "data:image/png;base64," + base64.b64encode(stream.getvalue()).decode()
        part = {"type": "image_url", "image_url": {"url": original}}
        messages = [{"role": "user", "content": [part]}]
        if status == 200:
            assert client.chat_completion_with_usage(messages=messages)[0] == "ok"
        else:
            with pytest.raises(ImageParsingException) as error:
                client.chat_completion_with_usage(messages=messages)
            assert not isinstance(error.value, RETRYABLE_EXCEPTIONS)
        assert len(requests) == 2
        assert len(requests[1]) < len(requests[0])
        assert part["image_url"]["url"] == original


def test_body_budget_counts_text_and_preserves_original_image(monkeypatch: pytest.MonkeyPatch) -> None:
    from shared.services.ai import vision_input

    output = io.BytesIO()
    Image.frombytes("RGB", (256, 256), os.urandom(256 * 256 * 3)).save(output, "PNG")
    uri = "data:image/png;base64," + base64.b64encode(output.getvalue()).decode()
    part = {"type": "image_url", "image_url": {"url": uri}}
    messages = [{"role": "user", "content": [part, {"type": "text", "text": "hello" * 1024}]}]
    monkeypatch.setattr(vision_input.settings, "MANAGED_VISION_MAX_REQUEST_BYTES", len(uri))
    requests: list[int] = []

    def send(**kwargs: object) -> str:
        requests.append(len(httpx.Request("POST", "https://example.invalid", json=kwargs).content))
        return "ok"

    assert vision_input.create_completion(send, byok=False, messages=messages) == "ok"
    assert len(requests) == 1 and requests[0] < len(uri)
    assert part["image_url"]["url"] == uri
    monkeypatch.setattr(vision_input.settings, "MANAGED_VISION_MAX_REQUEST_BYTES", 100)
    with pytest.raises(ImageParsingException):
        vision_input.create_completion(send, byok=False, messages=messages)
    assert len(requests) == 1


def test_invalid_image_never_reaches_provider() -> None:
    from shared.services.ai.vision_input import create_completion

    part = {"type": "image_url", "image_url": {"url": "data:image/png;base64,YWJj"}}
    with pytest.raises(ImageParsingException):
        create_completion(
            lambda **kwargs: pytest.fail("Corrupt input reached the model"),
            byok=False, messages=[{"role": "user", "content": [part]}],
        )
