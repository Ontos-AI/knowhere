"""The default search backend and the error for a database that serves another one."""

import pytest

from shared.core.config.publication import PublicationConfig
from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.servingbackend import requireServingBackend


def test_opensearch_is_the_default_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KNOWHERE_LEXICAL_BACKEND", raising=False)
    assert PublicationConfig().KNOWHERE_LEXICAL_BACKEND == "opensearch"


@pytest.mark.parametrize("backend", ["postgresql", "opensearch"])
def test_matching_serving_backend_is_accepted(backend: str) -> None:
    requireServingBackend(backend=backend, mode="serving", expected=backend)


def test_mismatch_names_both_backends_and_the_setting_to_change() -> None:
    with pytest.raises(LexicalIndexError) as caught:
        requireServingBackend(backend="postgresql", mode="serving", expected="opensearch")
    message = str(caught.value)
    assert "serves lexical search from postgresql" in message
    assert "KNOWHERE_LEXICAL_BACKEND is opensearch" in message
    assert "Set KNOWHERE_LEXICAL_BACKEND=postgresql" in message
    assert caught.value.isRetryable


def test_gated_backend_reports_the_transition() -> None:
    with pytest.raises(LexicalIndexError, match="transition is in progress: opensearch is gated") as caught:
        requireServingBackend(backend="opensearch", mode="gated", expected="opensearch")
    assert caught.value.isRetryable
