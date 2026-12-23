from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from app.services.document_ingestion import media_duration_policy
from app.services.document_ingestion.media_duration_policy import (
    build_local_embedded_media_rejection,
)
from app.services.document_parser.formats.pptx.embedded_media import (
    EmbeddedMediaSeparationError,
)

from shared.core.config import settings
from shared.core.exceptions.domain_exceptions import ValidationException


def _separation(monkeypatch: pytest.MonkeyPatch, outcome: object) -> None:
    def separate(_data: bytes, *, source_name: str) -> object:
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(media_duration_policy, "separate_embedded_media", separate)


def test_embedded_recordings_are_refused_in_the_local_runtime(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    deck = tmp_path / "deck.pptx"
    deck.write_bytes(b"pptx")
    _separation(monkeypatch, SimpleNamespace(media_parts=("ppt/media/media1.mp4",)))

    monkeypatch.setattr(settings, "KNOWHERE_RUNTIME", "cloud")
    assert build_local_embedded_media_rejection(file_extension=".pptx", local_file_path=str(deck)) is None

    monkeypatch.setattr(settings, "KNOWHERE_RUNTIME", "local")
    rejection = build_local_embedded_media_rejection(file_extension=".PPTX", local_file_path=str(deck))
    assert isinstance(rejection, ValidationException)
    assert rejection.details["violations"][0]["field"] == "file"


@pytest.mark.parametrize(
    "outcome",
    [SimpleNamespace(media_parts=()), EmbeddedMediaSeparationError("not a package")],
)
def test_decks_without_embedded_recordings_pass(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, outcome: object
) -> None:
    monkeypatch.setattr(settings, "KNOWHERE_RUNTIME", "local")
    deck = tmp_path / "deck.pptx"
    deck.write_bytes(b"pptx")
    _separation(monkeypatch, outcome)
    assert build_local_embedded_media_rejection(file_extension=".pptx", local_file_path=str(deck)) is None


def test_other_formats_are_not_opened(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "KNOWHERE_RUNTIME", "local")
    assert build_local_embedded_media_rejection(file_extension=".pdf", local_file_path="/no/such.pdf") is None

