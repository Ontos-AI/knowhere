"""The API traces requests, not statements, and never builds records nobody keeps."""

from __future__ import annotations

import logging
from collections.abc import Generator

import logfire
import pytest
from loguru import logger


def _set_up_api_logging() -> None:
    # Other contract tests reload the application modules.
    from shared.core.logging import setup_logging

    setup_logging(service_name="knowhere-api")


@pytest.fixture(autouse=True)
def _restore_logging() -> Generator[None, None, None]:
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    root.handlers.clear()  # setup_logging closes the handlers it replaces
    try:
        yield
    finally:
        logger.remove()
        root.handlers[:] = handlers
        root.setLevel(level)


@pytest.fixture
def instrumented(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    from shared.core.config import settings

    calls: list[str] = []
    monkeypatch.setattr(settings, "LOGFIRE_TOKEN", "test-token")
    monkeypatch.setattr(logfire, "configure", lambda **_options: None)
    monkeypatch.setattr(logfire, "loguru_handler", lambda: {"sink": lambda _message: None})
    for library in ("celery", "httpx", "sqlalchemy"):
        monkeypatch.setattr(
            logfire,
            f"instrument_{library}",
            lambda library=library, **_options: calls.append(library),
        )
    return calls


def test_api_sends_no_span_per_sql_statement(instrumented: list[str]) -> None:
    _set_up_api_logging()

    assert instrumented == ["celery", "httpx"]


@pytest.mark.parametrize(
    ("log_level", "expected_level"),
    [("DEBUG", logging.DEBUG), ("INFO", logging.INFO), ("ERROR", logging.INFO)],
)
def test_records_below_every_sink_are_never_created(
    instrumented: list[str],
    monkeypatch: pytest.MonkeyPatch,
    log_level: str,
    expected_level: int,
) -> None:
    from shared.core.config import settings

    monkeypatch.setattr(settings, "LOG_LEVEL", log_level)

    _set_up_api_logging()

    # A name no other test created: Alembic disables the loggers that exist.
    library = logging.getLogger(f"botocore.logging_setup_{log_level}")
    assert library.getEffectiveLevel() == expected_level
    records: list[str] = []
    logger.add(lambda message: records.append(message.record["message"]), level="INFO")
    library.info("library information")
    library.warning("library warning")
    assert records == ["library information", "library warning"]
