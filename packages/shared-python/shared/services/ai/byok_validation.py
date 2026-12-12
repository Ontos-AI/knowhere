"""Validate BYOK destinations before using a caller's provider credentials."""

from __future__ import annotations

from typing import TYPE_CHECKING

import httpx

from shared.core.exceptions.domain_exceptions import (
    InvalidByokConfigException,
    UnavailableException,
)
from shared.services.http.url_security import (
    HTTPURLValidationResult,
    validate_http_url_and_resolve_ip,
)

if TYPE_CHECKING:
    from shared.models.schemas.llm_config import LLMConfig, LLMProviderConfig


def validate_byok_key(api_key: str | None, *, field: str = "llm_config") -> None:
    """Require a value that can be sent as a bearer credential."""
    if not api_key or not api_key.isascii() or not api_key.isprintable() or " " in api_key:
        raise InvalidByokConfigException("The BYOK API key is invalid.", field=field)


def validate_byok_url(url: str, *, field: str = "llm_config") -> str:
    """Return a public address for the exact HTTPS destination used by HTTPX."""
    try:
        parsed_url: httpx.URL = httpx.URL(url)
    except httpx.InvalidURL:
        raise InvalidByokConfigException("The BYOK base URL is invalid.", field=field) from None
    if (
        parsed_url.scheme != "https"
        or not parsed_url.host
        or parsed_url.userinfo
        or parsed_url.query
        or parsed_url.fragment
        or (parsed_url.port is not None and not 1 <= parsed_url.port <= 65535)
    ):
        raise InvalidByokConfigException(
            "Use a public HTTPS base URL for BYOK, without credentials, a query, or a fragment.",
            field=field,
            internal_message="The BYOK URL scheme or authority failed validation.",
        )

    result: HTTPURLValidationResult = validate_http_url_and_resolve_ip(
        str(parsed_url), allow_private_hosts=False,
    )
    if result.is_valid and result.validated_ip is not None:
        return result.validated_ip
    if result.failure_reason == "temporary_resolution_failure":
        raise UnavailableException(
            internal_message="Temporary DNS failure resolving the BYOK provider.",
            user_message="The BYOK provider could not be resolved right now. Try again later.",
            retry_after=1,
        )
    raise InvalidByokConfigException(
        "The BYOK base URL must resolve to a public address.",
        field=field,
        internal_message=f"BYOK URL rejected: {result.failure_reason}.",
    )


def validate_byok_config(config: LLMConfig) -> None:
    """Check each declared provider URL once before admission."""
    providers: tuple[tuple[str, LLMConfig | LLMProviderConfig | None], ...] = (
        ("llm_config", config),
        ("llm_config.text", config.text),
        ("llm_config.vision", config.vision),
    )
    checked_urls: set[str] = set()
    for field, provider in providers:
        if provider is None or provider.base_url is None:
            continue
        validate_byok_key(provider.api_key, field=f"{field}.api_key")
        if provider.base_url not in checked_urls:
            validate_byok_url(provider.base_url, field=f"{field}.base_url")
            checked_urls.add(provider.base_url)
