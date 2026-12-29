from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
import requests

from app.services.document_parser.formats.pptx import parser
from app.services.document_parser.formats.pptx.retry_after import retry_after_seconds


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, 60), ("", 60), ("not-a-date", 60), ("1.5", 60), (" 120 ", 120), ("0", 0), ("-10", -10)],
)
def test_retry_after_delay_or_default(value, expected):
    assert retry_after_seconds(value) == expected


def test_retry_after_http_date():
    now = datetime(2026, 11, 28, 12, 0, 0, 500000, tzinfo=timezone.utc)
    future = now + timedelta(seconds=90)
    assert retry_after_seconds(format_datetime(future, usegmt=True), now=now) == 90
    assert retry_after_seconds(format_datetime(now - timedelta(seconds=10), usegmt=True), now=now) == 1


def _response(status, payload=None, retry_after=None):
    response = requests.Response()
    response.status_code = status
    response.url = "https://example.invalid/officepdf"
    response._content = b"{}"
    response.json = Mock(return_value=payload or {})
    if retry_after is not None:
        response.headers["Retry-After"] = retry_after
    return response


@pytest.mark.parametrize("failed_step", range(4))
@pytest.mark.parametrize("retry_after", ["invalid", "Wed, 21 Oct 2015 07:28:00 GMT"])
def test_rate_limit_keeps_http_error_and_releases_slot(failed_step, retry_after):
    responses = [
        _response(200, {"server": "example.invalid", "task": "task"}),
        _response(200, {"server_filename": "slides.pptx"}),
        _response(200),
        _response(200),
    ]
    failed_response = _response(429, retry_after=retry_after)
    responses[failed_step] = failed_response
    queued = iter(responses)
    quota = Mock()
    quota.acquire_inflight.return_value = True
    lease = SimpleNamespace(token_id="token")
    with (
        patch(
            "shared.services.ai.iloveapi_quota_manager.get_iloveapi_quota_manager",
            return_value=quota,
        ),
        patch.object(parser, "_get_iloveapi_token_lease", return_value=("jwt", lease)),
        patch.object(parser.requests, "get", side_effect=lambda *a, **kw: next(queued)),
        patch.object(parser.requests, "post", side_effect=lambda *a, **kw: next(queued)),
        pytest.raises(requests.exceptions.HTTPError) as error,
    ):
        parser._pptx_bytes_to_pdf_bytes(b"slides", "slides.pptx")

    assert error.value.response is failed_response
    expected = 60 if retry_after == "invalid" else 1
    quota.mark_rate_limited.assert_called_with("token", expected)
    quota.release_inflight.assert_called_once_with()


def test_successful_conversion_is_unchanged():
    responses = iter(
        [
            _response(200, {"server": "example.invalid", "task": "task"}),
            _response(200, {"server_filename": "slides.pptx"}),
            _response(200),
            _response(200),
        ]
    )
    quota = Mock()
    quota.acquire_inflight.return_value = True
    lease = SimpleNamespace(token_id="token")
    with (
        patch(
            "shared.services.ai.iloveapi_quota_manager.get_iloveapi_quota_manager",
            return_value=quota,
        ),
        patch.object(parser, "_get_iloveapi_token_lease", return_value=("jwt", lease)),
        patch.object(parser.requests, "get", side_effect=lambda *a, **kw: next(responses)),
        patch.object(parser.requests, "post", side_effect=lambda *a, **kw: next(responses)),
    ):
        assert parser._pptx_bytes_to_pdf_bytes(b"slides", "slides.pptx") == b"{}"
    quota.mark_rate_limited.assert_not_called()
    quota.release_inflight.assert_called_once_with()
