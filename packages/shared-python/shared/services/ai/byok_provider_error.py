"""Classify failures from a caller-configured OpenAI-compatible provider."""

from json import JSONDecodeError
from ssl import SSLCertVerificationError

import httpx
import openai

from shared.core.exceptions.domain_exceptions import (
    InvalidByokConfigException,
    TimeoutException,
    UnavailableException,
    UnknownException,
)
from shared.core.exceptions.knowhere_exception import KnowhereException

_TRANSIENT_STATUSES: frozenset[int] = frozenset({408, 429, 500, 502, 503, 504})
_QUOTA_EXHAUSTED_CODES: frozenset[str] = frozenset({
    "insufficient_quota", "billing_hard_limit_reached",
})


def classify_byok_provider_error(error: Exception) -> KnowhereException:
    """Preserve URL policy failures and retry only recognized transient errors."""
    if isinstance(error, UnicodeEncodeError) or (
        isinstance(error, openai.APIConnectionError)
        and isinstance(error.__cause__, httpx.LocalProtocolError)
    ):
        return InvalidByokConfigException("The BYOK request could not be encoded for HTTP.")
    if isinstance(error, openai.APITimeoutError):
        return TimeoutException(
            internal_message="The BYOK provider request timed out.",
            user_message="The BYOK provider timed out. Try again later.",
            retry_after=1,
        )
    if isinstance(error, openai.APIConnectionError):
        cause: BaseException | None = error.__cause__
        if isinstance(cause, KnowhereException):
            return cause
        while cause is not None:
            if isinstance(cause, SSLCertVerificationError):
                return InvalidByokConfigException(
                    "The BYOK endpoint must have a valid HTTPS certificate."
                )
            cause = cause.__cause__
        if isinstance(error.__cause__, (httpx.NetworkError, httpx.RemoteProtocolError)):
            return _build_provider_unavailable("The BYOK provider connection failed.")
    if isinstance(error, openai.APIStatusError):
        return _classify_provider_status(error)
    if isinstance(error, (JSONDecodeError, openai.APIResponseValidationError, httpx.DecodingError)):
        return InvalidByokConfigException(
            "The BYOK endpoint did not return a valid OpenAI-compatible response."
        )
    return UnknownException(
        original_exception=RuntimeError(f"Unexpected BYOK request failure ({type(error).__name__})."),
    )


def _classify_provider_status(error: openai.APIStatusError) -> KnowhereException:
    status: int = error.status_code
    if status == 402 or (isinstance(error.code, str) and error.code in _QUOTA_EXHAUSTED_CODES):
        return InvalidByokConfigException("The BYOK provider account has insufficient quota.")
    if status in _TRANSIENT_STATUSES:
        return _build_provider_unavailable(f"The BYOK provider returned HTTP {status}.")
    if status in {401, 403}:
        return InvalidByokConfigException("The BYOK provider rejected the API key or access to the model.")
    return InvalidByokConfigException(
        f"The BYOK provider returned HTTP {status}. Check the base URL and model."
    )


def _build_provider_unavailable(internal_message: str) -> UnavailableException:
    return UnavailableException(
        internal_message=internal_message,
        user_message="The BYOK provider is temporarily unavailable. Try again later.",
        retry_after=1,
    )
