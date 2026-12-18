"""Refuse lexical work on a database that serves another backend."""

from shared.services.retrieval.lexical.error import LexicalIndexError


def requireServingBackend(*, backend: str, mode: str, expected: str) -> None:
    """Compare the control row with the configured backend.

    The control row decides which backend holds a database's search index, so a
    setting that disagrees with it must fail and say which value to change. Both
    cases stay retryable: during a backend transition, tasks of the previous
    release run with the previous setting until they are replaced.
    """
    if mode != "serving":
        raise LexicalIndexError(
            f"Lexical backend transition is in progress: {backend} is {mode}", isRetryable=True
        )
    if backend != expected:
        raise LexicalIndexError(
            f"This database serves lexical search from {backend}, but KNOWHERE_LEXICAL_BACKEND is "
            f"{expected}. Set KNOWHERE_LEXICAL_BACKEND={backend} for the API and the worker",
            isRetryable=True,
        )
