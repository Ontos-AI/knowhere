"""Which published rows stand in for a picked chunk that was replaced."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from shared.services.retrieval.agent_explore import replaced_chunks
from shared.services.retrieval.agent_explore.evidence_pool import Candidate, ChunkPlace


def _place(section: str, kind: str, *, scope: str = "", pages: tuple[int, ...] = ()) -> ChunkPlace:
    return ChunkPlace(section_path=section, chunk_type=kind, scope_id=scope, page_nums=pages)


def _follow(
    monkeypatch: pytest.MonkeyPatch, picked: ChunkPlace, published: dict[str, ChunkPlace],
) -> tuple[str, ...]:
    async def load(db: Any, **options: Any) -> dict[str, list[replaced_chunks._PublishedChunk]]:
        return {"doc": [replaced_chunks._PublishedChunk(
            document_id="doc", chunk_id=chunk_id, place=place, is_unrefined=False)
            for chunk_id, place in published.items()]}

    monkeypatch.setattr(replaced_chunks, "_load_published_chunks", load)
    entry = Candidate(handle="E1", kind="read", document_id="doc", source_file_name="file",
        section_path=picked.section_path, chunk_ids=("old",), places={"old": picked})
    db: Any = object()
    [followed] = asyncio.run(replaced_chunks.follow_replaced_chunks(
        db, user_id="user", namespace="default", entries=[entry], resolved_rows=[]))
    return followed.chunk_ids


def test_text_without_pages_follows_its_section_only(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _follow(monkeypatch, _place("Setup", "text"), {
        "same": _place("Setup", "text"),
        "child": _place("Setup / Linux", "text"),
        "prefix": _place("Setup Guide", "text"),
        "other": _place("Usage", "text"),
    }) == ("same", "child")


def test_text_without_pages_is_lost_when_its_section_is_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _follow(monkeypatch, _place("Setup", "text"), {"other": _place("Usage", "text")}) == ()


def test_a_table_follows_tables_and_not_body_text(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _follow(monkeypatch, _place("Sheet1", "table"), {
        "body": _place("Sheet1", "text"), "table": _place("Sheet1 / Costs", "table")}) == ("table",)


def test_a_moved_section_prefers_the_scope_it_was_read_from(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _follow(monkeypatch, _place("Old title", "page", scope="p1-2", pages=(2,)), {
        "same-scope": _place("New title", "text", scope="p1-2", pages=(2,)),
        "neighbour": _place("Next", "page", scope="p2-4", pages=(2, 3, 4)),
    }) == ("same-scope",)
