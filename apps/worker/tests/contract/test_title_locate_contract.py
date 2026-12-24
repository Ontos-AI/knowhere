"""Contract tests for the shared section-start search (``locate_title_start``)."""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any
from unittest.mock import patch

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("TMP_PATH", "/tmp/knowhere-test")
os.environ.setdefault("S3_BUCKET_NAME", "test-uploads")
os.environ.setdefault("S3_ACCESS_KEY_ID", "test")
os.environ.setdefault("S3_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("S3_TEMP_PATH", "/tmp")

from app.services.document_agent.manifest import (  # noqa: E402
    VISUAL_PAGE_QUERY_SETTING,
    ToolContext,
)
from app.services.document_agent.state import ProfileBlackboard  # noqa: E402


@pytest.fixture(autouse=True)
def _no_page_rendering(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests have no PDF; the ones about page images render through a fake."""
    from app.services.document_agent import visual

    monkeypatch.setattr(visual, "render_pages", lambda *_args, **_kwargs: [])


def _ctx(
    page_texts: dict[int, str] | None = None,
    *,
    settings: dict[str, Any] | None = None,
) -> ToolContext:
    from app.services.document_agent.pdf_text import PageTextBands

    blackboard = ProfileBlackboard()
    blackboard.page_count = 60
    blackboard.page_full_text_cache = {
        page: PageTextBands.from_text(text) for page, text in (page_texts or {}).items()
    }
    return ToolContext(
        pdf_path="/tmp/doc.pdf",
        job_id="job-locate",
        blackboard=blackboard,
        trace=None,
        settings=dict(settings or {}),
    )


def _page_checks(confirmed: set[int], asked: list[int]) -> Callable[..., Any]:
    from app.services.document_agent.structure.null_page_react import (
        TitleStartPageCheck,
    )

    def check(**kwargs: Any) -> TitleStartPageCheck:
        page = int(kwargs["page"])
        asked.append(page)
        return TitleStartPageCheck(
            page=page,
            confirmed=page in confirmed,
            reason="",
            tokens_used=0,
        )

    return check


# ── Text search: whole page with line breaks collapsed, or whole line ─────────


@pytest.mark.parametrize(
    ("query", "page_text"),
    [
        ("Married. And Mobile", "Married.\nAnd Mobile\nbody text"),
        ("第十章 新的开始", "第十章\n新的开始\n正文"),
    ],
)
def test_title_grep_joins_lines_when_switch_is_on(
    monkeypatch: pytest.MonkeyPatch,
    query: str,
    page_text: str,
) -> None:
    from app.services.document_agent.structure import null_page_react as npr

    ctx = _ctx({5: page_text, 6: "unrelated"})
    monkeypatch.setattr(npr.settings, "TITLE_LOCATE_JOIN_SPLIT_LINES", True)
    status, _needle, joined_hits, _count = npr._grep_title_text(
        ctx=ctx, query=query, left=1, right=10, body_pages=list(range(1, 11))
    )
    monkeypatch.setattr(npr.settings, "TITLE_LOCATE_JOIN_SPLIT_LINES", False)
    _status, _needle, line_hits, _count = npr._grep_title_text(
        ctx=ctx, query=query, left=1, right=10, body_pages=list(range(1, 11))
    )

    assert status == "ok"
    assert joined_hits == [5]
    assert line_hits == []


def test_title_grep_whole_line_mode_still_matches_a_complete_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.document_agent.structure import null_page_react as npr

    ctx = _ctx({5: "Chapter Ten\nbody", 6: "see Chapter Ten later"})
    monkeypatch.setattr(npr.settings, "TITLE_LOCATE_JOIN_SPLIT_LINES", False)
    _status, _needle, hits, _count = npr._grep_title_text(
        ctx=ctx, query="Chapter Ten", left=1, right=10, body_pages=list(range(1, 11))
    )
    assert hits == [5]


def test_title_grep_without_page_text_keeps_the_query() -> None:
    """A scanned page range with no text still yields a usable query, so the
    page-image channel can run."""
    from app.services.document_agent.structure import null_page_react as npr

    status, needle, hits, count = npr._grep_title_text(
        ctx=_ctx({}), query="Chapter Ten", left=1, right=10, body_pages=[1, 2]
    )
    assert (status, needle, hits, count) == ("ok", "chapter ten", [], 0)


# ── One round: K text hits, then vectors with the next K range pages ────────


def _visual_ctx(
    page_texts: dict[int, str],
    visual_calls: list[tuple[list[str], int | None, int | None]],
    visual_pages: set[int],
) -> ToolContext:
    def visual_query(
        queries: list[str],
        *,
        start_page: int | None = None,
        end_page: int | None = None,
    ) -> set[int]:
        visual_calls.append((list(queries), start_page, end_page))
        return set(visual_pages)

    return _ctx(page_texts, settings={VISUAL_PAGE_QUERY_SETTING: visual_query})


def test_round_checks_text_hits_then_vectors_with_the_range_front() -> None:
    from app.services.document_agent.structure import null_page_react as npr

    asked: list[int] = []
    visual_calls: list[tuple[list[str], int | None, int | None]] = []
    with patch.object(
        npr, "confirm_title_start_page", side_effect=_page_checks({12}, asked)
    ):
        match, attempts, calls, result = npr.locate_title_start(
            ctx=_visual_ctx(
                {20: "Chapter Ten\nbody", 30: "Chapter Ten"}, visual_calls, {12, 30}
            ),
            title="Chapter Ten",
            parent_titles=(),
            left=10,
            right=40,
            body_pages=list(range(10, 41)),
            visual_query_prefix="chapter begin: ",
        )

    assert match is not None and match.page == 12
    assert result == "react_line_grep_vlm"
    assert asked == [20, 30, 10, 11, 12], "30 was rejected as a text hit"
    assert calls == len(asked)
    assert visual_calls == [(["chapter begin: Chapter Ten"], 10, 40)]
    assert attempts[0]["text_checked_pages"] == [20, 30]
    assert attempts[0]["visual_pages"] == [12, 30]
    assert attempts[0]["range_pages"] == [10, 11, 12]
    assert match.evidence["range_pages"] == [10, 11, 12]


def test_the_range_front_is_left_out_when_range_pages_are_not_offered() -> None:
    from app.services.document_agent.structure import null_page_react as npr

    asked: list[int] = []
    visual_calls: list[tuple[list[str], int | None, int | None]] = []
    with patch.object(
        npr, "confirm_title_start_page", side_effect=_page_checks({12}, asked)
    ):
        match, attempts, _calls, _result = npr.locate_title_start(
            ctx=_visual_ctx(
                {20: "Chapter Ten\nbody", 30: "Chapter Ten"}, visual_calls, {12, 30}
            ),
            title="Chapter Ten",
            parent_titles=(),
            left=10,
            right=40,
            body_pages=list(range(10, 41)),
            visual_query_prefix="chapter begin: ",
            offer_range_pages=False,
        )

    assert match is not None and match.page == 12
    assert asked == [20, 30, 12], "pages 10 and 11 are not asked"
    assert attempts[0]["range_pages"] == []


def test_vectors_are_not_queried_when_a_text_hit_is_confirmed() -> None:
    from app.services.document_agent.structure import null_page_react as npr

    asked: list[int] = []
    visual_calls: list[tuple[list[str], int | None, int | None]] = []
    with patch.object(
        npr, "confirm_title_start_page", side_effect=_page_checks({30}, asked)
    ):
        match, attempts, _calls, _result = npr.locate_title_start(
            ctx=_visual_ctx({20: "Chapter Ten", 30: "Chapter Ten"}, visual_calls, {12}),
            title="Chapter Ten",
            parent_titles=(),
            left=10,
            right=40,
            body_pages=list(range(10, 41)),
            visual_query_prefix="",
        )

    assert match is not None and match.page == 30
    assert asked == [20, 30]
    assert visual_calls == []
    assert "visual_pages" not in attempts[0]


def test_only_the_lowest_k_text_hits_are_asked_in_a_round(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.document_agent.structure import null_page_react as npr
    from shared.services.retrieval.page_embedding_index import (
        VISUAL_CANDIDATES_PER_KEYWORD,
    )

    monkeypatch.setattr(npr.settings, "TITLE_LOCATE_QUERY_REWRITE", True)
    asked: list[int] = []
    with (
        patch.object(
            npr,
            "_propose_react_query",
            return_value=({"action": "give_up", "query": ""}, {}),
        ),
        patch.object(
            npr, "confirm_title_start_page", side_effect=_page_checks(set(), asked)
        ),
    ):
        match, attempts, visual_calls, result = npr.locate_title_start(
            ctx=_ctx({page: "Appendix" for page in range(20, 25)}),
            title="Appendix",
            parent_titles=(),
            left=10,
            right=40,
            body_pages=list(range(10, 41)),
            visual_query_prefix="",
        )

    assert VISUAL_CANDIDATES_PER_KEYWORD == 3
    assert match is None and result == "react_give_up"
    assert asked == [20, 21, 22, 10, 11, 12], "23 and 24 wait for a later round"
    assert visual_calls == len(asked)
    assert attempts[0]["text_hit_pages"] == [20, 21, 22, 23, 24]
    assert attempts[0]["observation"] == "visual_rejected"


def test_text_hits_only_come_from_body_pages_but_visual_pages_do_not() -> None:
    from app.services.document_agent.structure import null_page_react as npr

    asked: list[int] = []
    visual_calls: list[tuple[list[str], int | None, int | None]] = []
    with patch.object(
        npr, "confirm_title_start_page", side_effect=_page_checks({11}, asked)
    ):
        match, attempts, _calls, _result = npr.locate_title_start(
            ctx=_visual_ctx({11: "Chapter Ten", 20: "Chapter Ten"}, visual_calls, {11}),
            title="Chapter Ten",
            parent_titles=(),
            left=10,
            right=40,
            body_pages=[page for page in range(10, 41) if page != 11],
            visual_query_prefix="",
        )

    assert match is not None and match.page == 11
    assert attempts[0]["text_hit_pages"] == [20]
    assert attempts[0]["range_pages"] == [10, 12, 13]
    assert asked == [20, 10, 11, 12, 13]


def test_a_round_without_text_hits_still_asks_vectors_and_range_pages() -> None:
    """A scanned range has no text; the round goes straight to step two."""
    from app.services.document_agent.structure import null_page_react as npr

    asked: list[int] = []
    visual_calls: list[tuple[list[str], int | None, int | None]] = []
    with patch.object(
        npr, "confirm_title_start_page", side_effect=_page_checks({33}, asked)
    ):
        match, attempts, _calls, _result = npr.locate_title_start(
            ctx=_visual_ctx({}, visual_calls, {33}),
            title="Chapter Ten",
            parent_titles=(),
            left=10,
            right=40,
            body_pages=list(range(10, 41)),
            visual_query_prefix="chapter begin: ",
        )

    assert match is not None and match.page == 33
    assert asked == [10, 11, 12, 33]
    assert visual_calls == [(["chapter begin: Chapter Ten"], 10, 40)]
    assert attempts[0]["text_checked_pages"] == []


def test_locate_checks_text_then_vectors_in_the_same_round() -> None:
    from app.services.document_agent.structure import null_page_react as npr

    asked: list[int] = []
    visual_calls: list[tuple[list[str], int | None, int | None]] = []
    with (
        patch.object(
            npr,
            "_propose_react_query",
            side_effect=AssertionError("found before the planner is asked"),
        ),
        patch.object(
            npr, "confirm_title_start_page", side_effect=_page_checks({30}, asked)
        ),
    ):
        match, _attempts, _calls, result = npr.locate_title_start(
            ctx=_visual_ctx({20: "Chapter Ten"}, visual_calls, {30}),
            title="Chapter Ten",
            parent_titles=(),
            left=10,
            right=40,
            body_pages=list(range(10, 41)),
            visual_query_prefix="",
        )
    assert match is not None and match.page == 30
    assert result == "react_line_grep_vlm"
    assert asked == [20, 10, 11, 12, 30]
    assert visual_calls == [(["Chapter Ten"], 10, 40)]


# ── Rejected pages are never re-asked for the same title ─────────────────────


def test_rejected_page_is_not_asked_again_for_the_same_title() -> None:
    from app.services.document_agent.structure import null_page_react as npr

    asked: list[int] = []
    grep_hits = iter([[10], [10, 12]])

    def fake_grep(**kwargs: Any) -> tuple[str, str, list[int], int]:
        return "ok", str(kwargs["query"]).lower(), next(grep_hits), 1

    with (
        patch.object(npr, "_grep_title_text", side_effect=fake_grep),
        patch.object(
            npr,
            "_propose_react_query",
            return_value=({"action": "grep", "query": "Ten"}, {}),
        ),
        patch.object(
            npr, "confirm_title_start_page", side_effect=_page_checks({12}, asked)
        ),
    ):
        match, attempts, visual_calls, result = npr.locate_title_start(
            ctx=_ctx(),
            title="Chapter Ten",
            parent_titles=("Part II",),
            left=5,
            right=40,
            body_pages=list(range(5, 41)),
            visual_query_prefix="",
        )

    assert match is not None and match.page == 12
    assert result == "react_line_grep_vlm"
    assert asked == [10, 5, 6, 7, 12]
    assert visual_calls == 5
    assert attempts[0]["observation"] == "visual_rejected"
    assert attempts[1]["text_checked_pages"] == [12]
    assert [row["page"] for row in attempts[1]["page_checks"]] == [12]


def test_planner_sees_parent_path_and_text_hit_count() -> None:
    from app.services.document_agent.structure import null_page_react as npr

    seen: list[dict[str, Any]] = []

    def fake_propose(**kwargs: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        seen.append(kwargs)
        return {"action": "give_up", "query": ""}, {}

    ctx = _ctx(
        {20: "Chapter Ten"},
        settings={VISUAL_PAGE_QUERY_SETTING: lambda queries, **_kw: {15}},
    )
    with (
        patch.object(npr, "_propose_react_query", side_effect=fake_propose),
        patch.object(
            npr, "confirm_title_start_page", side_effect=_page_checks(set(), [])
        ),
    ):
        _match, _attempts, _calls, result = npr.locate_title_start(
            ctx=ctx,
            title="Chapter Ten",
            parent_titles=("Part II",),
            left=10,
            right=40,
            body_pages=list(range(10, 41)),
            visual_query_prefix="",
        )

    assert result == "react_give_up"
    assert seen[0]["parent_titles"] == ("Part II",)
    history = [npr._react_history_item(item) for item in seen[0]["attempts"]]
    assert history[0]["hit_page_count"] == 1, "vector pages are not text hits"


def test_query_rewrite_switch_off_stops_after_the_full_title(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.document_agent.structure import null_page_react as npr

    monkeypatch.setattr(npr.settings, "TITLE_LOCATE_QUERY_REWRITE", False)

    def fail_propose(**_kwargs: Any) -> Any:
        raise AssertionError("planner must not run when query rewrite is off")

    with (
        patch.object(npr, "_propose_react_query", side_effect=fail_propose),
        patch.object(
            npr, "confirm_title_start_page", side_effect=_page_checks(set(), [])
        ),
    ):
        match, attempts, _calls, result = npr.locate_title_start(
            ctx=_ctx({20: "Chapter Ten"}),
            title="Chapter Ten",
            parent_titles=(),
            left=10,
            right=40,
            body_pages=list(range(10, 41)),
            visual_query_prefix="",
        )

    assert match is None
    assert result == "query_rewrite_off"
    assert len(attempts) == 1


def test_query_rewrite_switch_on_asks_the_planner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.document_agent.structure import null_page_react as npr

    monkeypatch.setattr(npr.settings, "TITLE_LOCATE_QUERY_REWRITE", True)
    asked: list[int] = []
    with (
        patch.object(
            npr,
            "_propose_react_query",
            return_value=({"action": "grep", "query": "Ten"}, {}),
        ),
        patch.object(
            npr, "confirm_title_start_page", side_effect=_page_checks({21}, asked)
        ),
    ):
        match, _attempts, _calls, _result = npr.locate_title_start(
            ctx=_ctx({20: "Chapter Ten", 21: "Ten"}),
            title="Chapter Ten",
            parent_titles=(),
            left=10,
            right=40,
            body_pages=list(range(10, 41)),
            visual_query_prefix="",
        )

    assert match is not None and match.page == 21
    assert asked == [20, 10, 11, 12, 21]


def test_an_inspect_error_does_not_reject_the_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A page that could not be inspected is asked again in the next round."""
    from app.services.document_agent.structure import null_page_react as npr

    monkeypatch.setattr(npr.settings, "TITLE_LOCATE_QUERY_REWRITE", True)
    asked: list[int] = []

    def check(**kwargs: Any) -> Any:
        page = int(kwargs["page"])
        asked.append(page)
        failed = len(asked) == 1
        return npr.TitleStartPageCheck(
            page=page,
            confirmed=not failed,
            reason="",
            tokens_used=0,
            inspect_error=failed,
        )

    with (
        patch.object(
            npr,
            "_propose_react_query",
            return_value=({"action": "grep", "query": "Ten"}, {}),
        ),
        patch.object(npr, "confirm_title_start_page", side_effect=check),
    ):
        match, attempts, _calls, _result = npr.locate_title_start(
            ctx=_ctx({20: "Chapter Ten"}),
            title="Chapter Ten",
            parent_titles=(),
            left=10,
            right=40,
            body_pages=[20],
            visual_query_prefix="",
        )

    assert attempts[0]["observation"] == "visual_tool_error"
    assert attempts[0]["range_pages"] == [20], "not asked twice in one round"
    assert asked == [20, 20]
    assert match is not None and match.page == 20


def test_the_checked_page_is_shown_with_its_neighbours_inside_the_search_range() -> None:
    from app.services.document_agent.structure import null_page_react as npr

    seen: list[dict[str, Any]] = []

    def check(**kwargs: Any) -> Any:
        seen.append(kwargs)
        return npr.TitleStartPageCheck(
            page=int(kwargs["page"]), confirmed=True, reason="", tokens_used=0
        )

    with patch.object(npr, "confirm_title_start_page", side_effect=check):
        npr.locate_title_start(
            ctx=_ctx({38: "Chapter Ten"}),
            title="Chapter Ten",
            parent_titles=(),
            left=10,
            right=40,
            body_pages=list(range(10, 41)),
            visual_query_prefix="",
        )

    assert seen[0]["page"] == 38
    assert seen[0]["context_pages"] == [37, 39, 40]


@pytest.mark.parametrize(
    ("page", "right", "expected"),
    [
        (20, 40, [19, 21, 22, 23]),
        (1, 40, [2, 3, 4]),
        (39, 40, [38, 40]),
        (40, 40, [39]),
    ],
)
def test_title_start_context_pages_stay_in_the_document_and_the_range(
    page: int, right: int, expected: list[int]
) -> None:
    from app.services.document_agent.structure.section_page_verify import (
        title_start_context_pages,
    )

    assert title_start_context_pages(page=page, right=right) == expected


_NO_SIGNALS = {
    "title_as_heading": False,
    "title_in_header_footer": False,
    "title_in_contents_list": False,
    "title_in_body_text": False,
    "section_starts_here": False,
    "content_matches": False,
}


@pytest.mark.parametrize(
    ("signals", "confirmed"),
    [
        # A chapter opening page.
        ({"title_as_heading": True, "section_starts_here": True, "content_matches": True}, True),
        # The title only in a margin, but the section starts here.
        ({"title_in_header_footer": True, "section_starts_here": True, "content_matches": True}, True),
        # A later page of the section under the same heading or margin label.
        ({"title_as_heading": True, "title_in_header_footer": True, "content_matches": True}, False),
        # The section starts here, but its title is only a contents line or a mention.
        ({"title_in_contents_list": True, "section_starts_here": True, "content_matches": True}, False),
        ({"title_in_body_text": True, "section_starts_here": True, "content_matches": True}, False),
        # New material starts, but it is another section.
        ({"title_as_heading": True, "section_starts_here": True}, False),
    ],
)
def test_title_start_rule_needs_a_start_matching_content_and_a_visible_title(
    signals: dict[str, bool], confirmed: bool
) -> None:
    from app.services.document_agent.calibration.prompts import title_start_confirmed

    assert title_start_confirmed({**_NO_SIGNALS, **signals}) is confirmed


def test_title_start_question_names_the_title_in_every_signal() -> None:
    from app.services.document_agent.calibration.prompts import (
        build_title_start_question,
        title_start_signal_keys,
    )

    keys = title_start_signal_keys("Appendix", 525)
    assert set(keys) == set(_NO_SIGNALS)
    assert all(value["type"] == "boolean" for value in keys.values())
    assert all(
        '"Appendix"' in value["description"] and "525" in value["description"]
        for value in keys.values()
    )
    question = build_title_start_question("Appendix", 525, [524, 526], "SKILL NOTE")
    assert "Judge only page 525" in question
    assert "524, 526" in question
    assert question.endswith("SKILL NOTE")


def test_check_title_start_page_decides_from_the_signals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from app.services.document_agent.structure import section_page_verify as spv
    from app.services.document_agent.tools import inspect_pages as inspect_module

    captured: dict[str, Any] = {}

    def fake_inspect(_ctx: Any, args: dict[str, Any]) -> Any:
        captured.update(args)
        return SimpleNamespace(
            status="ok",
            payload={
                "answer": "appendix begins",
                "fields": {
                    "title_as_heading": "true",
                    "section_starts_here": True,
                    "content_matches": True,
                },
            },
            tokens_used=11,
            error=None,
        )

    monkeypatch.setattr(inspect_module, "inspect_pages", fake_inspect)
    result = spv.check_title_start_page(
        ctx=_ctx(), title="Appendix", page=525, context_pages=[524, 526]
    )

    assert captured["pages"] == [524, 525, 526]
    assert set(captured["answer_keys"]) == set(_NO_SIGNALS)
    assert result["confirmed"] is True
    assert result["inspect_error"] is False
    assert result["signals"] == {
        **_NO_SIGNALS,
        "title_as_heading": True,
        "section_starts_here": True,
        "content_matches": True,
    }


def test_check_title_start_page_reports_an_inspect_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    from app.services.document_agent.structure import section_page_verify as spv
    from app.services.document_agent.tools import inspect_pages as inspect_module

    monkeypatch.setattr(
        inspect_module,
        "inspect_pages",
        lambda _ctx, _args: SimpleNamespace(
            status="error", payload=None, tokens_used=0, error="render failed"
        ),
    )
    result = spv.check_title_start_page(
        ctx=_ctx(), title="Appendix", page=525, context_pages=[524]
    )

    assert result["confirmed"] is False
    assert result["inspect_error"] is True
    assert result["reason"] == "render failed"


def test_page_confirm_records_the_signals_and_context_pages() -> None:
    from app.services.document_agent.structure import null_page_react as npr

    captured: dict[str, Any] = {}

    def fake_check(**kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {
            "confirmed": True,
            "signals": {"section_starts_here": True},
            "reason": "heading",
            "inspect_error": False,
            "tokens_used": 11,
        }

    with patch.object(npr, "check_title_start_page", side_effect=fake_check):
        check = npr.confirm_title_start_page(
            ctx=_ctx(), title="Chapter Ten", page=7, context_pages=[6, 8]
        )

    assert captured["context_pages"] == [6, 8]
    assert check.to_dict() == {
        "page": 7,
        "confirmed": True,
        "reason": "heading",
        "tokens_used": 11,
        "inspect_error": False,
        "signals": {"section_starts_here": True},
        "context_pages": [6, 8],
    }


# ── Separator-free supplement to the title text search ──────────────────────


@pytest.mark.parametrize("join_lines", [True, False])
def test_title_grep_adds_pages_matching_with_separators_ignored(
    monkeypatch: pytest.MonkeyPatch,
    join_lines: bool,
) -> None:
    from app.services.document_agent.structure import null_page_react as npr

    ctx = _ctx(
        {
            8: "Part A\nA.1\t Purpose\nbody text",
            12: "see A1 Purposeful planning",
            20: "Bench∕Seat\nbody",
            30: "A1 Purpose\nbody",
        }
    )
    monkeypatch.setattr(npr.settings, "TITLE_LOCATE_JOIN_SPLIT_LINES", join_lines)
    status, needle, hits, count = npr._grep_title_text(
        ctx=ctx, query="A1 Purpose", left=1, right=40, body_pages=list(range(1, 41))
    )
    assert status == "ok" and needle == "a1 purpose"
    # 12 is not a word-boundary match; the substring search alone never hit 8.
    assert hits == ([8, 12, 30] if join_lines else [8, 30])
    assert count == len(hits)

    _status, _needle, slash_hits, _count = npr._grep_title_text(
        ctx=ctx, query="Bench/Seat", left=1, right=40, body_pages=list(range(1, 41))
    )
    assert slash_hits == [20]


@pytest.mark.parametrize(
    ("text", "tokens"),
    [
        ("A.1\t Purpose", ["a", "1", "purpose"]),
        ("第１章 总则", ["第", "1", "章", "总", "则"]),
        ("Ｃｈａｐｔｅｒ １", ["chapter", "1"]),
        ("第3章 はじめに", ["第", "3", "章", "はじめに"]),
        ("Глава 1", ["глава", "1"]),
        ("C++ Primer", ["c++", "primer"]),
    ],
)
def test_title_word_tokens_follow_the_shared_rule_for_every_script(
    text: str, tokens: list[str]
) -> None:
    from app.services.document_agent.structure import null_page_react as npr

    assert npr._title_word_tokens(text) == tokens


def test_separator_free_match_stays_on_word_boundaries() -> None:
    from app.services.document_agent.structure import null_page_react as npr

    assert npr._separator_free_matches(["a", "1", "purpose"], "a1purpose") == 1
    assert npr._separator_free_matches(["ba", "1", "purpose"], "a1purpose") == 0
    assert npr._separator_free_matches(["a1", "purposes"], "a1purpose") == 0


# ── Recalibration: candidates nearest the predicted page first ──────────────


def test_reference_page_checks_the_nearest_candidate_first() -> None:
    from app.services.document_agent.structure import null_page_react as npr

    asked: list[int] = []
    with (
        patch.object(
            npr, "_grep_title_text", return_value=("ok", "needle", [48, 128, 131], 3)
        ),
        patch.object(
            npr, "confirm_title_start_page", side_effect=_page_checks({131}, asked)
        ),
        patch.object(
            npr,
            "_propose_react_query",
            return_value=({"action": "grep", "query": "Footpaths"}, {}),
        ),
    ):
        match, _attempts, _calls, _result = npr.locate_title_start(
            ctx=_ctx(),
            title="E4 Footpaths",
            parent_titles=(),
            left=40,
            right=200,
            body_pages=list(range(40, 201)),
            visual_query_prefix="",
            reference_page=130,
        )
    assert match is not None and match.page == 131
    assert asked == [131, 128, 48], "131 is one page from the prediction"


def test_reference_page_decides_between_two_confirmed_pages() -> None:
    from app.services.document_agent.structure import null_page_react as npr

    with (
        patch.object(
            npr, "_grep_title_text", return_value=("ok", "needle", [48, 128, 131], 3)
        ),
        patch.object(
            npr, "confirm_title_start_page", side_effect=_page_checks({48, 131}, [])
        ),
    ):
        match, _attempts, _calls, _result = npr.locate_title_start(
            ctx=_ctx(),
            title="E4 Footpaths",
            parent_titles=(),
            left=40,
            right=200,
            body_pages=list(range(40, 201)),
            visual_query_prefix="",
            reference_page=130,
        )
    assert match is not None and match.page == 131


def test_reference_page_breaks_ties_toward_the_lower_page() -> None:
    from app.services.document_agent.structure import null_page_react as npr

    asked: list[int] = []
    with (
        patch.object(
            npr, "_grep_title_text", return_value=("ok", "needle", [128, 132], 2)
        ),
        patch.object(
            npr, "confirm_title_start_page", side_effect=_page_checks({128, 132}, asked)
        ),
    ):
        match, _attempts, _calls, _result = npr.locate_title_start(
            ctx=_ctx(),
            title="T",
            parent_titles=(),
            left=100,
            right=200,
            body_pages=list(range(100, 201)),
            visual_query_prefix="",
            reference_page=130,
        )
    assert asked == [128, 132]
    assert match is not None and match.page == 128


def test_reference_page_orders_vector_and_range_pages_by_distance() -> None:
    """Recalibration takes its range pages nearest the predicted page."""
    from app.services.document_agent.structure import null_page_react as npr

    asked: list[int] = []
    visual_calls: list[tuple[list[str], int | None, int | None]] = []
    with (
        patch.object(
            npr,
            "_propose_react_query",
            return_value=({"action": "give_up", "query": ""}, {}),
        ),
        patch.object(
            npr, "confirm_title_start_page", side_effect=_page_checks(set(), asked)
        ),
    ):
        _match, attempts, _calls, _result = npr.locate_title_start(
            ctx=_visual_ctx({}, visual_calls, {125, 150}),
            title="L.1",
            parent_titles=(),
            left=100,
            right=200,
            body_pages=list(range(100, 201)),
            visual_query_prefix="",
            reference_page=130,
        )
    assert attempts[0]["range_pages"] == [130, 129, 131]
    assert asked == [130, 129, 131, 125, 150]


def test_recalibration_predicts_from_the_old_offset() -> None:
    from app.services.document_agent.structure import anchoring_primitives as ap
    from app.services.document_agent.structure.hierarchy_locator import TitleNode

    seen: dict[str, Any] = {}

    def fake_locate(**kwargs: Any) -> tuple[None, list[Any], int, str]:
        seen.update(kwargs)
        return None, [], 0, "react_loop_limit"

    with patch.object(ap, "locate_title_start", side_effect=fake_locate):
        ap._recalibrate_after_breakpoint(
            entry_path=("L.1",),
            entry_node=TitleNode(title="L.1", level=1, printed_page=94),
            old_offset=12,
            start_page=100,
            ctx=_ctx(),
            page_count=154,
            body_pages=list(range(1, 155)),
            searched=set(),
        )
    assert seen["reference_page"] == 106
    assert (seen["left"], seen["right"]) == (100, 154)


# ── Range pages: the next K pages of the search range each round ────────────


def test_range_pages_advance_by_k_each_round() -> None:
    """Round n offers pages K*(n-1)+1..K*n of the range, the seed round first."""
    from app.services.document_agent.structure import null_page_react as npr

    asked: list[int] = []
    queries = iter(["q1", "q2", "q3"])
    with (
        patch.object(
            npr,
            "_grep_title_text",
            side_effect=lambda **kw: ("ok", str(kw["query"]), [], 0),
        ),
        patch.object(
            npr,
            "_propose_react_query",
            side_effect=lambda **_kw: ({"action": "grep", "query": next(queries)}, {}),
        ),
        patch.object(
            npr, "confirm_title_start_page", side_effect=_page_checks(set(), asked)
        ),
    ):
        match, attempts, visual_calls, result = npr.locate_title_start(
            ctx=_ctx(),
            title="F Public Domain Manual",
            parent_titles=(),
            left=356,
            right=443,
            body_pages=[*range(356, 361), *range(362, 444)],
            visual_query_prefix="",
        )

    assert match is None and result == "react_loop_limit"
    assert asked == [
        356, 357, 358, 359, 360, 362, 363, 364, 365, 366, 367, 368
    ], "361 is not a body page"
    assert visual_calls == len(asked)
    assert [a["range_pages"] for a in attempts] == [
        [356, 357, 358],
        [359, 360, 362],
        [363, 364, 365],
        [366, 367, 368],
    ]


def test_range_pages_confirm_a_cover_page_neither_search_finds() -> None:
    """Sydney appendix F: the cover page prints the name without the label."""
    from app.services.document_agent.structure import null_page_react as npr

    asked: list[int] = []
    visual_calls: list[tuple[list[str], int | None, int | None]] = []
    with (
        patch.object(
            npr,
            "_propose_react_query",
            side_effect=AssertionError("found before the planner is asked"),
        ),
        patch.object(
            npr, "confirm_title_start_page", side_effect=_page_checks({357}, asked)
        ),
    ):
        match, _attempts, _calls, result = npr.locate_title_start(
            ctx=_visual_ctx(
                {356: "Appendix E Under Preparation", 357: "Public Domain Manual"},
                visual_calls,
                {360},
            ),
            title="F Public Domain Manual",
            parent_titles=("Appendices",),
            left=356,
            right=443,
            body_pages=list(range(356, 444)),
            visual_query_prefix="",
        )

    assert match is not None and match.page == 357
    assert result == "react_line_grep_vlm"
    assert match.evidence["text_hit_pages"] == []
    assert match.evidence["visual_pages"] == [360]
    assert match.evidence["range_pages"] == [356, 357, 358]
    assert asked == [356, 357, 358, 360]


def test_range_pages_skip_pages_rejected_earlier_in_the_round() -> None:
    import json

    from app.services.document_agent.structure import null_page_react as npr

    asked: list[int] = []
    prompts: list[str] = []

    from shared.services.ai.model_call import ModelReply, ModelRequest

    def fake_call_model(request: ModelRequest) -> ModelReply:
        prompts.append(str(request.prompt[0]))
        return ModelReply(
            content=json.dumps({"action": "give_up", "query": ""}),
            usage={},
            model="model",
        )

    with (
        patch.object(npr, "_grep_title_text", return_value=("ok", "t", [11], 1)),
        patch.object(
            npr, "confirm_title_start_page", side_effect=_page_checks(set(), asked)
        ),
        patch("shared.services.ai.model_call.call_model", side_effect=fake_call_model),
    ):
        _match, attempts, _calls, _result = npr.locate_title_start(
            ctx=_ctx(),
            title="T",
            parent_titles=(),
            left=10,
            right=40,
            body_pages=list(range(10, 41)),
            visual_query_prefix="",
        )

    assert asked == [11, 10, 12], "11 was rejected as the text hit"
    assert attempts[0]["range_pages"] == [10, 11, 12]
    state = json.loads(prompts[0].split("Current state:\n", 1)[1])
    assert [item["action"] for item in state["previous_attempts"]] == ["grep"]
    assert state["previous_attempts"][0]["observation"] == "visual_rejected"


# ── Shared search session: concurrency, page images and time budget ─────────


def test_a_batch_is_checked_at_once_and_the_first_confirmed_page_in_order_wins() -> None:
    import gevent

    from app.services.document_agent.structure import null_page_react as npr

    running = 0
    most_running = 0

    def check(**kwargs: Any) -> Any:
        nonlocal running, most_running
        page = int(kwargs["page"])
        running += 1
        most_running = max(most_running, running)
        # The later page answers first.
        gevent.sleep(0.05 if page == 11 else 0.01)
        running -= 1
        return npr.TitleStartPageCheck(
            page=page, confirmed=page in {11, 12}, reason="", tokens_used=0
        )

    with patch.object(npr, "confirm_title_start_page", side_effect=check):
        match, attempts, visual_calls, _result = npr.locate_title_start(
            ctx=_ctx(),
            title="Chapter Ten",
            parent_titles=(),
            left=10,
            right=40,
            body_pages=list(range(10, 41)),
            visual_query_prefix="",
        )

    assert match is not None and match.page == 11
    assert most_running == 3
    assert visual_calls == 3
    assert [row["page"] for row in attempts[0]["page_checks"]] == [10, 11, 12]


def test_page_checks_of_one_document_stay_within_the_shared_limit() -> None:
    import gevent

    from app.services.document_agent.manifest import fork_tool_context
    from app.services.document_agent.title_search_session import (
        TITLE_CHECK_CONCURRENCY,
    )

    ctx = _ctx()
    running = 0
    most_running = 0

    def check(page: int) -> int:
        nonlocal running, most_running
        running += 1
        most_running = max(most_running, running)
        gevent.sleep(0.01)
        running -= 1
        return page

    searches = [
        gevent.spawn(
            fork_tool_context(ctx).title_search.run_page_checks, check, list(range(6))
        )
        for _ in range(5)
    ]
    gevent.joinall(searches, raise_error=True)

    assert [search.value for search in searches] == [list(range(6))] * 5
    assert most_running == TITLE_CHECK_CONCURRENCY


def test_searches_of_one_document_render_each_page_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from types import SimpleNamespace

    import gevent

    from app.services.document_agent import visual
    from app.services.document_agent.manifest import fork_tool_context
    from app.services.document_agent.structure import null_page_react as npr
    from app.services.document_agent.tools import inspect_pages as inspect_module

    rendered: list[int] = []
    shown: list[tuple[list[int], list[int]]] = []

    def render(_ctx: Any, pages: list[int], **_kwargs: Any) -> list[dict[str, Any]]:
        gevent.sleep(0.02)
        rendered.extend(pages)
        return [{"page": page, "png_path": f"/tmp/{page}.png"} for page in pages]

    def inspect(_ctx: Any, args: dict[str, Any]) -> Any:
        shown.append(
            (args["pages"], [int(item["page"]) for item in args["rendered_pages"]])
        )
        return SimpleNamespace(
            status="ok", payload={"fields": {}}, tokens_used=0, error=None
        )

    monkeypatch.setattr(visual, "render_pages", render)
    monkeypatch.setattr(inspect_module, "inspect_pages", inspect)
    monkeypatch.setattr(npr.settings, "TITLE_LOCATE_QUERY_REWRITE", False)
    ctx = _ctx()
    searches = [
        gevent.spawn(
            npr.locate_title_start,
            ctx=fork_tool_context(ctx),
            title=title,
            parent_titles=(),
            left=left,
            right=40,
            body_pages=list(range(10, 41)),
            visual_query_prefix="",
        )
        for title, left in (("One", 10), ("Two", 12))
    ]
    gevent.joinall(searches, raise_error=True)

    assert sorted(rendered) == list(range(9, 18)), "each page once"
    assert len(shown) == 6
    assert all(pages == images for pages, images in shown)


def test_a_failed_render_is_tried_again_by_the_search_waiting_for_it() -> None:
    import gevent

    from app.services.document_agent.title_search_session import TitleSearchSession

    session = TitleSearchSession()

    def render(pages: list[int]) -> list[dict[str, Any]]:
        gevent.sleep(0.01)
        if 1 in pages:
            raise RuntimeError("render child died")
        return [{"page": page, "png_path": f"{page}.png"} for page in pages]

    first = gevent.spawn(session.load_page_images, [1, 2], render)
    second = gevent.spawn(session.load_page_images, [2, 3], render)
    gevent.joinall([first, second])

    assert isinstance(first.exception, RuntimeError)
    assert second.value == [
        {"page": 2, "png_path": "2.png"},
        {"page": 3, "png_path": "3.png"},
    ]


def test_search_stops_asking_once_the_document_time_is_spent() -> None:
    from app.services.document_agent.structure import null_page_react as npr
    from app.services.document_agent.title_search_session import TitleSearchSession

    ctx = _ctx({20: "Chapter Ten"})
    ctx.title_search = TitleSearchSession(budget_seconds=0)
    with (
        patch.object(npr, "confirm_title_start_page", side_effect=AssertionError),
        patch.object(npr, "_propose_react_query", side_effect=AssertionError),
    ):
        match, attempts, visual_calls, result = npr.locate_title_start(
            ctx=ctx,
            title="Chapter Ten",
            parent_titles=(),
            left=10,
            right=40,
            body_pages=list(range(10, 41)),
            visual_query_prefix="",
        )

    assert (match, attempts, visual_calls) == (None, [], 0)
    assert result == "time_budget_spent"
