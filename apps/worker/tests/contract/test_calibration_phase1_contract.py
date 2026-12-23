"""Contract tests for deterministic calibration Phase-1 (regimes + title locate)."""

from __future__ import annotations

import os
from typing import Any

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("TMP_PATH", "/tmp/knowhere-test")
os.environ.setdefault("S3_BUCKET_NAME", "test-uploads")
os.environ.setdefault("S3_ACCESS_KEY_ID", "test")
os.environ.setdefault("S3_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("S3_TEMP_PATH", "/tmp")

import pytest

from app.services.document_agent.calibration import phase1 as phase1_module
from app.services.document_agent.calibration.phase1 import (
    PROBES_PER_REGIME,
    run_calibration_phase1,
)
from app.services.document_agent.calibration.types import (
    CHAPTER_BEGIN_VISUAL_PREFIX,
    FAILURE_NO_OFFSET,
    FAILURE_PAGE_COUNT_MISSING,
    FAILURE_TOC_EMPTY,
    UnfoundProbe,
)
from app.services.document_agent.manifest import ToolContext
from app.services.document_agent.state import ProfileBlackboard
from app.services.document_agent.structure.hierarchy_locator import TitleMatch

_BODY_PAGES = list(range(4, 61))


def _ctx(page_count: int = 60) -> ToolContext:
    blackboard = ProfileBlackboard()
    blackboard.page_count = page_count
    return ToolContext(
        pdf_path="/tmp/doc.pdf",
        job_id="job-phase1",
        blackboard=blackboard,
        trace=None,
        settings={"vlm_model": "test-vlm"},
    )


def _hierarchy(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"toc_range": [1, 3], "toc_with_level": entries}]


def _located(page: int) -> TitleMatch:
    return TitleMatch(
        page=page,
        source="react_line_grep_vlm",
        matched_line="",
        candidates=[page],
    )


class _FakeLocate:
    """Answers each title from ``hits``; records probe order and scope."""

    def __init__(self, hits: dict[str, int]) -> None:
        self.hits = hits
        self.calls: list[tuple[str, int]] = []
        self.kwargs: list[dict[str, Any]] = []

    def __call__(
        self,
        *,
        ctx: ToolContext,
        title: str,
        left: int,
        **kwargs: Any,
    ) -> tuple[TitleMatch | None, list[dict[str, Any]], int, str]:
        self.calls.append((title, left))
        self.kwargs.append(kwargs)
        found_page = self.hits.get(title)
        if found_page is None:
            return None, [], 1, "react_give_up"
        return _located(found_page), [], 1, "react_line_grep_vlm"


@pytest.fixture
def patch_locate(monkeypatch: pytest.MonkeyPatch):
    def _apply(fake: _FakeLocate) -> _FakeLocate:
        monkeypatch.setattr(phase1_module, "locate_title_start", fake)
        return fake

    return _apply


def test_offset_is_found_page_minus_printed(patch_locate) -> None:
    fake = patch_locate(_FakeLocate({"Chapter 1": 15}))
    hierarchies = _hierarchy(
        [
            {"heading": "Chapter 1", "page_number": "10", "level": 1},
            {"heading": "Chapter 2", "page_number": "20", "level": 1},
        ]
    )

    result = run_calibration_phase1(
        ctx=_ctx(), toc_hierarchies=hierarchies, body_pages=_BODY_PAGES, page_count=60
    )

    assert result.status == "ok"
    assert [(r.kind, r.offset) for r in result.regimes] == [("decimal", 5)]
    # toc_range=[1, 3] → search starts at toc_end + 1 (not printed).
    assert fake.calls == [("Chapter 1", 4)]
    # Search runs to the last page with the chapter-begin visual prefix.
    assert fake.kwargs[0]["right"] == 60
    assert fake.kwargs[0]["body_pages"] == _BODY_PAGES
    assert fake.kwargs[0]["parent_titles"] == ()
    assert fake.kwargs[0]["visual_query_prefix"] == CHAPTER_BEGIN_VISUAL_PREFIX
    assert result.tool_calls == 1
    assert result.scans[0]["found_page"] == 15


def test_first_hit_stops_the_regime(patch_locate) -> None:
    fake = patch_locate(_FakeLocate({"Chapter 1": 15, "Chapter 2": 25}))
    hierarchies = _hierarchy(
        [
            {"heading": "Chapter 1", "page_number": "10", "level": 1},
            {"heading": "Chapter 2", "page_number": "20", "level": 1},
        ]
    )

    run_calibration_phase1(ctx=_ctx(), toc_hierarchies=hierarchies, body_pages=_BODY_PAGES, page_count=60)

    assert fake.calls == [("Chapter 1", 4)]


def test_second_probe_runs_when_the_first_misses(patch_locate) -> None:
    fake = patch_locate(_FakeLocate({"Chapter 2": 25}))
    hierarchies = _hierarchy(
        [
            {"heading": "Chapter 1", "page_number": "10", "level": 1},
            {"heading": "Chapter 2", "page_number": "20", "level": 1},
            {"heading": "Chapter 3", "page_number": "30", "level": 1},
        ]
    )

    result = run_calibration_phase1(
        ctx=_ctx(), toc_hierarchies=hierarchies, body_pages=_BODY_PAGES, page_count=60
    )

    assert fake.calls == [("Chapter 1", 4), ("Chapter 2", 4)]
    assert [r.offset for r in result.regimes] == [5]
    # The title searched and not found is reported: no offset gives it a page.
    assert result.unfound_probes == [UnfoundProbe(kind="decimal", title="Chapter 1", printed=10)]


def test_probes_use_distinct_printed_pages(patch_locate) -> None:
    fake = patch_locate(_FakeLocate({"Chapter 2": 25}))
    hierarchies = _hierarchy(
        [
            {"heading": "Chapter 1", "page_number": "10", "level": 1},
            {"heading": "Chapter 1 Detail", "page_number": "10", "level": 1},
            {"heading": "Chapter 2", "page_number": "20", "level": 1},
        ]
    )

    result = run_calibration_phase1(
        ctx=_ctx(), toc_hierarchies=hierarchies, body_pages=_BODY_PAGES, page_count=60
    )

    assert fake.calls == [("Chapter 1", 4), ("Chapter 2", 4)]
    assert [r.offset for r in result.regimes] == [5]


def test_probe_prefers_leaf_within_a_printed_page(patch_locate) -> None:
    fake = patch_locate(_FakeLocate({"A1 Purpose": 15}))
    hierarchies = _hierarchy(
        [
            {"heading": "Part A", "page_number": "10", "level": 1},
            {"heading": "A1 Purpose", "page_number": "10", "level": 2},
            {"heading": "A2 Scope", "page_number": "20", "level": 2},
        ]
    )

    result = run_calibration_phase1(
        ctx=_ctx(), toc_hierarchies=hierarchies, body_pages=_BODY_PAGES, page_count=60
    )

    assert fake.calls == [("A1 Purpose", 4)]
    assert [r.offset for r in result.regimes] == [5]


def test_probe_count_per_regime_is_capped(patch_locate) -> None:
    fake = patch_locate(_FakeLocate({}))
    hierarchies = _hierarchy(
        [
            {"heading": f"Chapter {i}", "page_number": str(i), "level": 1}
            for i in range(1, 8)
        ]
    )

    result = run_calibration_phase1(
        ctx=_ctx(), toc_hierarchies=hierarchies, body_pages=_BODY_PAGES, page_count=60
    )

    assert len(fake.calls) == PROBES_PER_REGIME
    assert result.status == "failed"
    assert result.failure_kind == FAILURE_NO_OFFSET


def test_roman_and_decimal_regimes_calibrate_independently(patch_locate) -> None:
    fake = patch_locate(_FakeLocate({"Preface": 4, "Chapter 1": 15}))
    hierarchies = _hierarchy(
        [
            {"heading": "Preface", "page_number": "ii", "level": 1},
            {"heading": "Foreword", "page_number": "iv", "level": 1},
            {"heading": "Acknowledgments", "page_number": "xxv", "level": 1},
            {"heading": "Chapter 1", "page_number": "10", "level": 1},
            {"heading": "Chapter 2", "page_number": "20", "level": 1},
        ]
    )

    result = run_calibration_phase1(
        ctx=_ctx(), toc_hierarchies=hierarchies, body_pages=_BODY_PAGES, page_count=60
    )

    assert {(r.kind, r.offset) for r in result.regimes} == {
        ("roman", 2),
        ("decimal", 5),
    }
    # Roman confirms offset=2 (xxv=25 -> physical 27), so decimal starts at 28
    # instead of re-searching the 20+ roman front-matter pages from toc_end + 1.
    assert fake.calls == [("Preface", 4), ("Chapter 1", 28)]


def test_long_roman_front_matter_advances_cursor_for_decimal_body(
    patch_locate,
) -> None:
    """SICP shape: TOC pages 3..8, roman ix..xxv (9..25), decimal body at p35."""
    fake = patch_locate(
        _FakeLocate(
            {
                "Unofficial Texinfo Format": 9,
                "1.1.1 Expressions": 35,
            }
        )
    )
    hierarchies = [
        {
            "toc_range": [3, 8],
            "toc_with_level": [
                {"heading": "Unofficial Texinfo Format", "page_number": "ix", "level": 1},
                {"heading": "Dedication", "page_number": "xii", "level": 1},
                {"heading": "Acknowledgments", "page_number": "xxv", "level": 1},
                {"heading": "1 Building Abstractions", "page_number": "1", "level": 1},
                {"heading": "1.1 The Elements of Programming", "page_number": "6", "level": 2},
                {"heading": "1.1.1 Expressions", "page_number": "7", "level": 3},
            ],
        }
    ]

    result = run_calibration_phase1(
        ctx=_ctx(page_count=883), toc_hierarchies=hierarchies, body_pages=_BODY_PAGES, page_count=883
    )

    assert [(r.kind, r.offset) for r in result.regimes] == [
        ("roman", 0),
        ("decimal", 28),
    ]
    # Roman starts at toc_end+1=9, spans through xxv+0=25 → decimal starts at 26.
    assert fake.calls == [
        ("Unofficial Texinfo Format", 9),
        ("1.1.1 Expressions", 26),
    ]


def test_scan_starts_after_toc_so_negative_offset_is_allowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Confirming on the first post-TOC page can yield physical < printed.

    Restore ``max(region_scan_start, probe.printed)`` in phase1 to bring back
    ``test_scan_floor_is_the_printed_page_so_offset_is_never_negative`` behavior.
    """

    class _ConfirmFirstPage:
        def __init__(self) -> None:
            self.calls: list[tuple[str, int]] = []

        def __call__(
            self,
            *,
            ctx: ToolContext,
            title: str,
            left: int,
            **kwargs: Any,
        ) -> tuple[TitleMatch | None, list[dict[str, Any]], int, str]:
            self.calls.append((title, left))
            return _located(left), [], 1, "react_line_grep_vlm"

    fake = _ConfirmFirstPage()
    monkeypatch.setattr(phase1_module, "locate_title_start", fake)
    hierarchies = _hierarchy(
        [{"heading": "Chapter 1", "page_number": "10", "level": 1}]
    )

    result = run_calibration_phase1(
        ctx=_ctx(), toc_hierarchies=hierarchies, body_pages=_BODY_PAGES, page_count=60
    )

    assert fake.calls == [("Chapter 1", 4)]
    assert [r.offset for r in result.regimes] == [-6]


def test_confirmed_anchor_is_reported_as_a_sample(patch_locate) -> None:
    patch_locate(_FakeLocate({"Chapter 1": 15}))
    hierarchies = _hierarchy(
        [{"heading": "Chapter 1", "page_number": "10", "level": 1}]
    )

    result = run_calibration_phase1(
        ctx=_ctx(), toc_hierarchies=hierarchies, body_pages=_BODY_PAGES, page_count=60
    )

    sample = result.regimes[0].samples[0]
    assert (sample.title, sample.physical) == ("Chapter 1", 15)


def test_entries_without_a_parseable_printed_page_are_skipped(patch_locate) -> None:
    fake = patch_locate(_FakeLocate({"Chapter 1": 15}))
    hierarchies = _hierarchy(
        [
            {"heading": "Cover", "page_number": None, "level": 1},
            {"heading": "Chapter 1", "page_number": "10", "level": 1},
        ]
    )

    run_calibration_phase1(ctx=_ctx(), toc_hierarchies=hierarchies, body_pages=_BODY_PAGES, page_count=60)

    assert fake.calls == [("Chapter 1", 4)]


def test_empty_toc_fails_without_locating(patch_locate) -> None:
    fake = patch_locate(_FakeLocate({}))

    result = run_calibration_phase1(ctx=_ctx(), toc_hierarchies=[], body_pages=_BODY_PAGES, page_count=60)

    assert result.failure_kind == FAILURE_TOC_EMPTY
    assert fake.calls == []


def test_missing_page_count_fails_without_locating(patch_locate) -> None:
    fake = patch_locate(_FakeLocate({}))
    hierarchies = _hierarchy(
        [{"heading": "Chapter 1", "page_number": "10", "level": 1}]
    )

    result = run_calibration_phase1(
        ctx=_ctx(page_count=0), toc_hierarchies=hierarchies, body_pages=_BODY_PAGES, page_count=0
    )

    assert result.failure_kind == FAILURE_PAGE_COUNT_MISSING
    assert fake.calls == []
