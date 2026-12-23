import socket
from collections.abc import Callable

import httpx
import pytest
from pytest import MonkeyPatch

from shared.core.config import app_config, settings
from shared.core.exceptions.domain_exceptions import (
    InvalidByokConfigException,
    TimeoutException,
    UnavailableException,
)
from shared.core.exceptions.knowhere_exception import KnowhereException
from shared.core.exceptions.retryable_exceptions import RETRYABLE_EXCEPTIONS
from shared.models.schemas.llm_config import LLMConfig
from shared.services.ai.byok_validation import validate_byok_config
from shared.services.ai.openai_compatible_client_sync import OpenAICompatibleClientSync

_BASE_URL: str = "https://provider.example.test/v1"
_PUBLIC_ADDRESS: str = "93.184.216.34"
_TEST_KEY: str = "test-byok-key"
AddressRecord = tuple[socket.AddressFamily, socket.SocketKind, int, str, tuple[str, int]]


def _address_record(address: str) -> AddressRecord:
    return (socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0))


def _configure_provider(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "LLM_MOCK_ENABLED", False)
    monkeypatch.setattr(app_config, "ENVIRONMENT", "development")


def _build_client() -> OpenAICompatibleClientSync:
    return OpenAICompatibleClientSync(api_key=_TEST_KEY, api_url=_BASE_URL)


def _fail_if_sent(transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
    pytest.fail("A blocked BYOK request reached the HTTP transport")


def test_byok_resolves_again_before_sending(monkeypatch: MonkeyPatch) -> None:
    _configure_provider(monkeypatch)
    answers: list[AddressRecord] = [_address_record(_PUBLIC_ADDRESS)]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args: list(answers))
    config: LLMConfig = LLMConfig(api_key=_TEST_KEY, base_url=_BASE_URL, model="test-model")
    validate_byok_config(config)

    answers.append(_address_record("127.0.0.1"))
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _fail_if_sent)

    with pytest.raises(InvalidByokConfigException) as caught:
        _build_client().chat_completion_with_usage("classify image")

    assert caught.value.http_status_code == 422
    assert not isinstance(caught.value, RETRYABLE_EXCEPTIONS)


@pytest.mark.parametrize(
    ("base_url", "api_key", "authorization_scheme"),
    [
        (_BASE_URL, _TEST_KEY, "Bearer"),
        (_BASE_URL, "test key", "Bearer"),
        ("https://user:example@provider.example.test/v1", _TEST_KEY, "Basic"),
    ],
)
def test_byok_pins_address_and_preserves_tls_identity(
    monkeypatch: MonkeyPatch, base_url: str, api_key: str, authorization_scheme: str,
) -> None:
    _configure_provider(monkeypatch)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args: [_address_record(_PUBLIC_ADDRESS)])
    validate_byok_config(LLMConfig(api_key=api_key, base_url=base_url, model="test-model"))

    def respond(transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        assert request.url.host == _PUBLIC_ADDRESS
        assert request.url.path == "/v1/chat/completions"
        assert request.headers["Host"] == "provider.example.test"
        assert request.extensions["sni_hostname"] == "provider.example.test"
        assert request.headers["Authorization"].startswith(f"{authorization_scheme} ")
        if authorization_scheme == "Bearer":
            assert request.headers["Authorization"] == f"Bearer {api_key}"
        return httpx.Response(200, json={
            "id": "test-completion",
            "object": "chat.completion",
            "created": 0,
            "model": "test-model",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "image"},
                         "finish_reason": "stop"}],
        })

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    client: OpenAICompatibleClientSync = OpenAICompatibleClientSync(api_url=base_url, api_key=api_key)
    assert client.chat_completion_with_usage("classify image")[0] == "image"


def test_byok_never_falls_back_to_platform_key() -> None:
    with pytest.raises(InvalidByokConfigException):
        OpenAICompatibleClientSync(api_url=_BASE_URL)


def test_byok_unencodable_header_is_a_client_error(monkeypatch: MonkeyPatch) -> None:
    _configure_provider(monkeypatch)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _fail_if_sent)
    config: LLMConfig = LLMConfig(api_key="tést", base_url=_BASE_URL, model="test-model")
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args: [_address_record(_PUBLIC_ADDRESS)])
    validate_byok_config(config)
    client: OpenAICompatibleClientSync = OpenAICompatibleClientSync(
        api_url=config.base_url, api_key=config.api_key,
    )
    with pytest.raises(InvalidByokConfigException) as caught:
        client.chat_completion_with_usage("classify image")
    assert caught.value.http_status_code == 422
    assert not isinstance(caught.value, RETRYABLE_EXCEPTIONS)


def test_byok_http_header_rejection_is_a_client_error(monkeypatch: MonkeyPatch) -> None:
    _configure_provider(monkeypatch)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args: [_address_record(_PUBLIC_ADDRESS)])

    def reject(transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        raise httpx.LocalProtocolError("Invalid header value", request=request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", reject)
    with pytest.raises(InvalidByokConfigException) as caught:
        _build_client().chat_completion_with_usage("classify image")
    assert not isinstance(caught.value, RETRYABLE_EXCEPTIONS)


@pytest.mark.parametrize(
    ("response_factory", "expected"),
    [
        (lambda: httpx.Response(401, json={"error": {"message": "bad key"}}), InvalidByokConfigException),
        (lambda: httpx.Response(404), InvalidByokConfigException),
        (lambda: httpx.Response(302, headers={"location": "https://redirect.example.test"}), InvalidByokConfigException),
        (lambda: httpx.Response(200, text="not a chat completion"), InvalidByokConfigException),
        (lambda: httpx.Response(200, json={"choices": []}), InvalidByokConfigException),
        (lambda: httpx.Response(429, json={"error": {"code": "insufficient_quota"}}), InvalidByokConfigException),
        (lambda: httpx.Response(429), UnavailableException),
        (lambda: httpx.Response(503), UnavailableException),
    ],
)
@pytest.mark.parametrize("raw", [False, True])
def test_byok_retries_only_transient_provider_responses(
    monkeypatch: MonkeyPatch,
    response_factory: Callable[[], httpx.Response],
    expected: type[KnowhereException],
    raw: bool,
) -> None:
    _configure_provider(monkeypatch)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args: [_address_record(_PUBLIC_ADDRESS)])
    requests: list[httpx.Request] = []

    def respond(transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return response_factory()

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    client: OpenAICompatibleClientSync = _build_client()

    with pytest.raises(expected) as caught:
        if raw:
            client.chat_completion_raw_with_usage("classify image")
        else:
            client.chat_completion_with_usage("classify image")

    assert len(requests) == 1
    assert isinstance(caught.value, RETRYABLE_EXCEPTIONS) == (expected is UnavailableException)


def test_byok_timeout_is_retryable_by_the_worker(monkeypatch: MonkeyPatch) -> None:
    _configure_provider(monkeypatch)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args: [_address_record(_PUBLIC_ADDRESS)])

    def time_out(transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("provider did not respond", request=request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", time_out)
    with pytest.raises(TimeoutException) as caught:
        _build_client().chat_completion_with_usage("classify image")

    assert isinstance(caught.value, RETRYABLE_EXCEPTIONS)


def test_temporary_byok_dns_failure_is_retryable(monkeypatch: MonkeyPatch) -> None:
    _configure_provider(monkeypatch)

    def fail_resolution(hostname: str, port: int | None) -> list[AddressRecord]:
        raise socket.gaierror(socket.EAI_AGAIN, "temporary DNS failure")

    monkeypatch.setattr(socket, "getaddrinfo", fail_resolution)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _fail_if_sent)
    with pytest.raises(UnavailableException) as caught:
        _build_client().chat_completion_with_usage("classify image")

    assert isinstance(caught.value, RETRYABLE_EXCEPTIONS)
