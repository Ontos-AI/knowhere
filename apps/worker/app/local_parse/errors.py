"""The failures a local parse stage reports to Hipo."""

from __future__ import annotations

from typing import Literal

LocalParseErrorCode = Literal[
    "refused",
    "file_missing",
    "file_changed",
    "too_large",
    "libreoffice_missing",
    "agent_unavailable",
    "not_allowed",
    "parse_failed",
]


class LocalParseError(Exception):
    """A stage that did not complete: a code for Hipo and a message for the user."""

    def __init__(self, code: LocalParseErrorCode, message: str) -> None:
        super().__init__(message)
        self.code: LocalParseErrorCode = code
        self.message: str = message

    def as_line(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message}
