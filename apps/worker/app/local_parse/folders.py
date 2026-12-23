"""Where a stage keeps its work, importable before the settings are read."""

from __future__ import annotations

from pathlib import Path


def work_folder(result: Path) -> Path:
    """The folder beside ``result`` a stage builds its new result in."""
    return result.with_name(f"{result.name}.work")
