"""``published/map_units.json``: the keyword index of a local document, and the ``index`` stage.

It holds what the cloud keeps in its map-unit rows (``replace_document_map_units``).
Every stage writes it with the chunks it indexes (``save_published``). The
``index`` stage writes it for a result parsed before there was one, or whose
index an older tokenizer built.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from shared.services.retrieval.map_units import MapUnitStatistics, iterate_map_units
from shared.services.retrieval.scoring.knowhere_hybrid import MAP_UNIT_INDEX_FORMAT_VERSION
from shared.services.retrieval.scoring.knowhere_provider import SectionRow, UnitRow

SEARCH_INDEX_FILE = "map_units.json"


def build_search_index(
    *, sections: Sequence[SectionRow], chunks: Sequence[UnitRow]
) -> dict[str, Any]:
    """The index of one document. A section's id is its path."""
    statistics = MapUnitStatistics()
    units: list[dict[str, Any]] = []
    # The document's id only names its tree while the units are built.
    for unit in iterate_map_units(document_id="document", sections=sections, chunks=chunks):
        statistics.add(unit)
        units.append(
            {
                "section_path": unit.section_id,
                "kind": unit.kind,
                "path_frequencies": dict(unit.path_frequencies),
                "content_frequencies": dict(unit.content_frequencies),
            }
        )
    return {
        "format_version": MAP_UNIT_INDEX_FORMAT_VERSION,
        "unit_count": statistics.unit_count,
        **{
            channel: {
                "average_idf": channel_statistics.average_idf(statistics.unit_count),
                "document_count": channel_statistics.document_count,
                "total_length": channel_statistics.total_length,
            }
            for channel, channel_statistics in (
                ("path", statistics.path),
                ("content", statistics.content),
            )
        },
        "units": units,
    }


def load_search_index(published: Path) -> dict[str, Any] | None:
    """The validated index in ``published``; None when missing or built for an older format.

    Raises ``OSError``, ``ValueError``, ``KeyError``, or ``TypeError`` when the
    file exists at the current format version but is corrupt or incomplete.
    """
    path = published / SEARCH_INDEX_FILE
    if not path.is_file():
        return None
    index: Any = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(index, dict):
        raise ValueError("search index must be a JSON object")
    if index.get("format_version") != MAP_UNIT_INDEX_FORMAT_VERSION:
        return None
    if not isinstance(index["unit_count"], int):
        raise TypeError("unit_count must be an int")
    for channel in ("path", "content"):
        summary = index[channel]
        if not isinstance(summary, dict):
            raise TypeError(f"{channel} summary must be a JSON object")
        float(summary["average_idf"])
        int(summary["document_count"])
        int(summary["total_length"])
    if not isinstance(index["units"], list):
        raise TypeError("units must be a list")
    return index


def run_index(*, source: Path, result: Path) -> None:
    # ``published`` writes the index with this module.
    from app.local_parse.published import PUBLISHED_DIR, load_published, save_published
    from app.local_parse.result_folder import commit_folder, copy_result, open_result, start_work

    work = start_work(result)
    open_result(source=source, result=result)
    try:
        current = load_search_index(result / PUBLISHED_DIR)
    except (OSError, ValueError, KeyError, TypeError):
        current = None
    if current is not None:
        shutil.rmtree(work)
        return
    new_result = work / "result"
    copy_result(result, new_result)
    save_published(new_result, load_published(result))
    commit_folder(new_result, result)
