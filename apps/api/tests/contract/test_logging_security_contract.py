from __future__ import annotations

from dataclasses import dataclass


@dataclass
class _FakeLogfireExceptionHelper:
    exception: BaseException
    is_recording_exception: bool = True

    def no_record_exception(self) -> None:
        self.is_recording_exception = False


def test_redact_sensitive_text_masks_postgresql_url_credentials() -> None:
    from shared.core.logging import redact_sensitive_text

    message = (
        "invalid dsn after "
        "postgresql+psycopg2://postgres:super-secret@database.example:5432/knowhere"
    )

    redacted = redact_sensitive_text(message)

    assert "super-secret" not in redacted
    assert "postgresql+psycopg2://[REDACTED]@database.example:5432/knowhere" in redacted


def test_logfire_callback_does_not_export_exception_with_database_credentials() -> None:
    from shared.core.logging import _downgrade_expected_logfire_exception

    helper = _FakeLogfireExceptionHelper(
        exception=RuntimeError(
            "invalid dsn: postgresql://postgres:super-secret@database.example/knowhere"
        )
    )

    _downgrade_expected_logfire_exception(helper)  # pyright: ignore[reportArgumentType]

    assert helper.is_recording_exception is False


def test_request_span_records_no_search_text() -> None:
    from pydantic import ValidationError

    from app.api.v1.routes.retrieval import RetrievalQueryRequest
    from shared.core.logging import omit_user_text_from_request_attributes

    payload = RetrievalQueryRequest(namespace="notes", query="my salary next year")
    try:
        RetrievalQueryRequest.model_validate({"query": "my salary next year", "top_k": "many"})
    except ValidationError as rejected:
        errors = rejected.errors(include_url=False)
    else:
        raise AssertionError("the body was expected to be rejected")

    recorded = omit_user_text_from_request_attributes(
        None, {"values": {"payload": payload, "document_id": "doc_1"}, "errors": errors}
    )

    assert "salary" not in repr(recorded)
    assert recorded["values"]["payload"].namespace == "notes"
    assert recorded["values"]["document_id"] == "doc_1"
    assert [error["type"] for error in recorded["errors"]] == [error["type"] for error in errors]
    # The request itself is untouched.
    assert payload.query == "my salary next year"
