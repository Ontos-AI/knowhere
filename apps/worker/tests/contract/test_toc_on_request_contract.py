"""Contract tests for a TOC tree whose pages are found on request."""

from __future__ import annotations

import json
import os
from typing import Any
from unittest.mock import patch

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("TMP_PATH", "/tmp/knowhere-test")
os.environ.setdefault("S3_BUCKET_NAME", "test-uploads")
os.environ.setdefault("S3_ACCESS_KEY_ID", "test")
os.environ.setdefault("S3_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("S3_TEMP_PATH", "/tmp")

_TITLES = ["Intro", "Methods", "Results", "Discussion", "Appendix"]
_PRINTED = {"Intro": 1, "Methods": 11, "Results": 21, "Discussion": 31, "Appendix": 41}
_OFFSET = 4


def _ctx() -> Any:
    from app.services.document_agent.manifest import TocResult, ToolContext
    from app.services.document_agent.pdf_text import page_bands_map
    from app.services.document_agent.state import ProfileBlackboard

    blackboard = ProfileBlackboard()
    blackboard.page_count = 60
    blackboard.page_full_text_cache = page_bands_map({page: f"page {page}" for page in range(1, 61)})
    blackboard.toc_result = TocResult(toc_pages=[2], method="vlm_batch")
    blackboard.toc_hierarchies = [
        {
            "toc_range": [2, 2],
            "toc_range_unit": "page",
            "toc_with_level": [
                {"heading": title, "level": 1, "page_number": _PRINTED[title]} for title in _TITLES
            ],
        }
    ]
    return ToolContext(
        pdf_path="/tmp/doc.pdf",
        job_id="job-on-request",
        blackboard=blackboard,
        trace=None,
        settings={"vlm_model": "test-vlm"},
    )


def _real_pages(ctx: Any) -> dict[str, list[int]]:
    """Where each title starts when every TOC's printed pages are ``_OFFSET`` off."""
    starts: dict[str, list[int]] = {}
    for toc in ctx.blackboard.toc_hierarchies:
        for entry in toc["toc_with_level"]:
            starts.setdefault(entry["heading"], []).append(entry["page_number"] + _OFFSET)
    return starts


def _locate(
    ctx: Any,
    paths: Any,
    *,
    real: dict[str, list[int]] | None = None,
    checked: list[int] | None = None,
    searched: list[tuple[str, list[int], int | None]] | None = None,
    without_range_pages: list[str] | None = None,
) -> set[tuple[str, ...]]:
    """Locate ``paths`` in a document whose titles start on the ``real`` pages.

    A search finds a title on the first of its real pages that is offered,
    or the one nearest the page it is expected on; a look at one page
    confirms the title only on a real page. ``checked`` gets the pages
    looked at and ``searched`` each searched title with the pages offered
    and the expected page, ``without_range_pages`` the titles searched
    without the first pages of their range.
    """
    from app.services.document_agent.structure.hierarchy_locator import TitleMatch
    from app.services.document_agent.structure.toc_on_request import locate_toc_nodes

    starts = _real_pages(ctx) if real is None else real

    def fake_search(**kwargs: Any) -> Any:
        offered = [
            page for page in kwargs["body_pages"] if kwargs["left"] <= page <= kwargs["right"]
        ]
        expected = kwargs.get("reference_page")
        if searched is not None:
            searched.append((kwargs["title"], offered, expected))
        if without_range_pages is not None and not kwargs.get("offer_range_pages", True):
            without_range_pages.append(kwargs["title"])
        pages = [page for page in starts.get(kwargs["title"], []) if page in offered]
        if not pages:
            return None, [], 0, "not_found"
        page = min(pages, key=lambda page: (0 if expected is None else abs(page - expected), page))
        match = TitleMatch(page=page, source="react_line_grep_vlm", matched_line="", candidates=[page])
        return match, [], 1, "found"

    def fake_verify(**kwargs: Any) -> dict[str, Any]:
        if checked is not None:
            checked.append(int(kwargs["page"]))
        confirmed = int(kwargs["page"]) in starts.get(kwargs["title"], [])
        return {"confirmed": confirmed, "reason": "ok"}

    with (
        patch("app.services.document_agent.calibration.phase1.locate_title_start", fake_search),
        patch("app.services.document_agent.structure.toc_on_request.locate_title_start", fake_search),
        patch("app.services.document_agent.structure.anchoring_primitives.locate_title_start", fake_search),
        patch(
            "app.services.document_agent.structure.anchoring_primitives.check_title_start_page",
            fake_verify,
        ),
    ):
        return locate_toc_nodes(ctx, paths=paths)


def _set_located(ctx: Any, pages: dict[tuple[str, ...], int]) -> None:
    """Record ``pages`` as the only titles located so far."""
    from dataclasses import replace

    from app.services.document_agent.structure.anchoring_primitives import (
        deserialize_skeleton_anchor,
        serialize_skeleton_anchor,
    )
    from app.services.document_agent.structure.hierarchy_locator import TitleMatch

    anchor = deserialize_skeleton_anchor(ctx.blackboard.skeleton_anchor)
    ctx.blackboard.skeleton_anchor = serialize_skeleton_anchor(
        replace(
            anchor,
            match_overrides={
                path: TitleMatch(
                    page=page, source="react_line_grep_vlm", matched_line="", candidates=[page]
                )
                for path, page in pages.items()
            },
        )
    )


def _pages(ctx: Any) -> dict[tuple[str, ...], int]:
    from app.services.document_agent.structure.anchoring_primitives import deserialize_skeleton_anchor

    anchor = deserialize_skeleton_anchor(ctx.blackboard.skeleton_anchor)
    return {path: int(match.page) for path, match in anchor.match_overrides.items()}


def test_the_tree_is_kept_without_any_page() -> None:
    from app.services.document_agent.structure.toc_on_request import write_unlocated_toc_tree

    ctx = _ctx()
    write_unlocated_toc_tree(ctx)

    assert [node["title"] for node in ctx.blackboard.skeleton_nodes] == _TITLES
    assert _pages(ctx) == {}
    assert ctx.blackboard.pending_skeleton_anchors == []


def test_the_first_named_node_of_a_toc_gives_every_title_of_the_toc_its_page() -> None:
    from app.services.document_agent.structure.toc_on_request import write_unlocated_toc_tree

    ctx = _ctx()
    write_unlocated_toc_tree(ctx)
    checked: list[int] = []
    searched: list[tuple[str, list[int], int | None]] = []

    gained = _locate(ctx, {("Results",), ("Discussion",)}, checked=checked, searched=searched)

    # The TOC's first title is searched, not the named ones; the last title is looked at.
    assert [title for title, _offered, _expected in searched] == ["Intro"]
    assert checked == [45]
    assert gained == {(title,) for title in _TITLES}
    assert _pages(ctx) == {(title,): _PRINTED[title] + _OFFSET for title in _TITLES}
    assert [node["title"] for node in ctx.blackboard.skeleton_nodes] == _TITLES

    # Nothing of the TOC is left to locate.
    checked.clear()
    searched.clear()
    assert _locate(ctx, {("Methods",), ("Results",)}, checked=checked, searched=searched) == set()
    assert (checked, searched) == ([], [])


def test_where_the_offset_changes_one_bisection_keeps_the_titles_it_holds_for() -> None:
    from app.services.document_agent.structure.toc_on_request import write_unlocated_toc_tree

    titles = [f"T{number}" for number in range(1, 10)]
    ctx = _ctx()
    ctx.blackboard.toc_hierarchies[0]["toc_with_level"] = [
        {"heading": title, "level": 1, "page_number": 5 * number}
        for number, title in enumerate(titles, 1)
    ]
    write_unlocated_toc_tree(ctx)
    # Two unnumbered pages come before T7: the offset is 4 up to T6 and 6 from T7.
    pages = {title: 5 * number + (4 if number < 7 else 6) for number, title in enumerate(titles, 1)}
    real = {title: [page] for title, page in pages.items()}
    checked: list[int] = []
    searched: list[tuple[str, list[int], int | None]] = []

    gained = _locate(ctx, {("T8",), ("T9",)}, real=real, checked=checked, searched=searched)

    body = [page for page in range(1, 61) if page != 2]
    # T1 gives the offset. T9 is not where it says, so T1..T9 are bisected (T5, T7, T6):
    # T1..T6 get their pages. The named T8 is then searched after T6, nearest the page
    # T6's offset gives it, and its own offset is confirmed on the last title, T9.
    assert searched == [
        ("T1", [page for page in body if page >= 3], None),
        ("T8", [page for page in body if page >= 34], 44),
    ]
    assert checked == [49, 29, 39, 34, 51]
    # T7 lies past the change and before the named title: it keeps no page.
    assert gained == {(title,) for title in titles if title != "T7"}
    assert _pages(ctx) == {(title,): pages[title] for title in titles if title != "T7"}
    assert _failed_searches(ctx) == {}

    # Named later, T7 is searched between the located titles around it.
    checked.clear()
    searched.clear()
    assert _locate(ctx, {("T7",)}, real=real, checked=checked, searched=searched) == {("T7",)}
    assert searched == [("T7", [page for page in body if 34 <= page <= 46], 39)]
    # The located T8 follows it and agrees with its offset: nothing is looked at.
    assert checked == []
    assert _pages(ctx) == {(title,): pages[title] for title in titles}


def test_a_title_searched_and_not_found_gets_no_page_from_an_offset() -> None:
    from app.services.document_agent.structure.toc_on_request import write_unlocated_toc_tree

    ctx = _ctx()
    write_unlocated_toc_tree(ctx)
    # The document has no Intro and no Methods: neither search for the offset finds one.
    real = {title: pages for title, pages in _real_pages(ctx).items() if title in _TITLES[2:]}
    searched: list[tuple[str, list[int], int | None]] = []

    gained = _locate(ctx, {("Results",)}, real=real, searched=searched)

    # The named Results is then searched itself, and its offset is carried over the titles after it.
    assert [title for title, _offered, _expected in searched] == ["Intro", "Methods", "Results"]
    assert gained == {("Results",), ("Discussion",), ("Appendix",)}
    assert _failed_searches(ctx) == {("Intro",): 1, ("Methods",): 1}

    # Intro is found when it is named. Its offset is carried up to the located
    # Results, and not over Methods, which a search did not find.
    real["Intro"] = [_PRINTED["Intro"] + _OFFSET]
    assert _locate(ctx, {("Intro",)}, real=real) == {("Intro",)}
    assert ("Methods",) not in _pages(ctx)
    assert _failed_searches(ctx) == {("Methods",): 1}


def test_the_first_title_not_found_keeps_no_page_when_the_second_gives_the_offset() -> None:
    from app.services.document_agent.structure.toc_on_request import write_unlocated_toc_tree

    ctx = _ctx()
    write_unlocated_toc_tree(ctx)
    real = {title: pages for title, pages in _real_pages(ctx).items() if title != "Intro"}

    gained = _locate(ctx, {("Discussion",)}, real=real)

    assert gained == {(title,) for title in _TITLES[1:]}
    assert _pages(ctx) == {(title,): _PRINTED[title] + _OFFSET for title in _TITLES[1:]}
    assert _failed_searches(ctx) == {("Intro",): 1}


def test_a_title_the_toc_repeats_is_found_at_its_first_occurrence() -> None:
    from app.services.document_agent.structure.toc_on_request import write_unlocated_toc_tree

    ctx = _ctx()
    ctx.blackboard.toc_hierarchies[0]["toc_with_level"] = [
        {"heading": "One", "level": 1, "page_number": 1},
        {"heading": "Summary", "level": 2, "page_number": 8},
        {"heading": "Two", "level": 1, "page_number": 11},
        {"heading": "Summary", "level": 2, "page_number": 18},
        {"heading": "Three", "level": 1, "page_number": 21},
    ]
    write_unlocated_toc_tree(ctx)
    real = {"One": [5], "Summary": [12, 22], "Two": [15], "Three": [25]}
    searched: list[tuple[str, list[int], int | None]] = []

    gained = _locate(ctx, {("Two", "Summary"), ("Three",)}, real=real, searched=searched)

    # The search starts after the TOC, so the first "Summary" it meets is the first one listed.
    assert [title for title, _offered, _expected in searched] == ["Summary"]
    assert len(gained) == 5
    assert _pages(ctx) == {
        ("One",): 5,
        ("One", "Summary"): 12,
        ("Two",): 15,
        ("Two", "Summary"): 22,
        ("Three",): 25,
    }


def test_only_the_page_numbering_of_the_named_nodes_gets_its_pages() -> None:
    from app.services.document_agent.structure.toc_on_request import write_unlocated_toc_tree

    ctx = _ctx()
    ctx.blackboard.toc_hierarchies[0]["toc_with_level"] = [
        {"heading": "Preface", "level": 1, "page_number": "iii"},
        {"heading": "Foreword", "level": 1, "page_number": "v"},
        {"heading": "One", "level": 1, "page_number": 1},
        {"heading": "Two", "level": 1, "page_number": 11},
        {"heading": "Three", "level": 1, "page_number": 21},
    ]
    write_unlocated_toc_tree(ctx)
    real = {"Preface": [4], "Foreword": [6], "One": [9], "Two": [19], "Three": [29]}
    checked: list[int] = []

    gained = _locate(ctx, {("One",), ("Two",)}, real=real, checked=checked)

    # Only the last title of the arabic numbering is looked at.
    assert checked == [29]
    assert gained == {("One",), ("Two",), ("Three",)}


def test_a_chapter_gets_its_page_with_its_first_section() -> None:
    from app.services.document_agent.structure.toc_on_request import write_unlocated_toc_tree

    ctx = _ctx()
    ctx.blackboard.toc_hierarchies[0]["toc_with_level"] = [
        {"heading": "Part", "level": 1, "page_number": 11},
        {"heading": "First", "level": 2, "page_number": 11},
        {"heading": "Second", "level": 2, "page_number": 21},
    ]
    write_unlocated_toc_tree(ctx)

    gained = _locate(ctx, {("Part", "Second")})

    assert gained == {("Part",), ("Part", "First"), ("Part", "Second")}
    assert _pages(ctx) == {("Part",): 15, ("Part", "First"): 15, ("Part", "Second"): 25}


def test_a_located_node_keeps_its_page_and_bounds_later_searches() -> None:
    from app.services.document_agent.structure.anchoring_primitives import (
        deserialize_skeleton_anchor,
        serialize_skeleton_anchor,
    )
    from app.services.document_agent.structure.hierarchy_locator import TitleMatch
    from app.services.document_agent.structure.toc_on_request import write_unlocated_toc_tree
    from dataclasses import replace

    ctx = _ctx()
    write_unlocated_toc_tree(ctx)
    anchor = deserialize_skeleton_anchor(ctx.blackboard.skeleton_anchor)
    # Results was confirmed on page 27 earlier; the offset alone would say 25.
    # Appendix was confirmed on page 30.
    known = {
        ("Results",): TitleMatch(page=27, source="react_line_grep_vlm", matched_line="", candidates=[27]),
        ("Appendix",): TitleMatch(page=30, source="react_line_grep_vlm", matched_line="", candidates=[30]),
    }
    ctx.blackboard.skeleton_anchor = serialize_skeleton_anchor(replace(anchor, match_overrides=known))

    gained = _locate(ctx, {("Results",), ("Discussion",)})

    # Discussion starts on page 35, after the located Appendix: it is not found between them.
    assert gained == set()
    assert _pages(ctx) == {("Results",): 27, ("Appendix",): 30}


def test_a_named_node_is_searched_only_between_the_located_titles_around_it() -> None:
    from app.services.document_agent.structure.toc_on_request import write_unlocated_toc_tree

    ctx = _ctx()
    write_unlocated_toc_tree(ctx)
    # Results was confirmed on page 12, earlier than the offset says.
    _set_located(ctx, {("Results",): 12})
    searched: list[tuple[str, list[int], int | None]] = []
    without_range_pages: list[str] = []

    gained = _locate(
        ctx,
        {("Methods",), ("Discussion",)},
        searched=searched,
        without_range_pages=without_range_pages,
    )

    # Methods starts on page 15, after Results: it is not found before it.
    # Discussion is expected where the offset of Results gives it, and carries its own on.
    assert searched == [
        ("Methods", [page for page in range(1, 13) if page != 2], None),
        ("Discussion", list(range(12, 61)), 22),
    ]
    # Only Methods has no page to be expected on, so its range is not walked from the front.
    assert without_range_pages == ["Methods"]
    assert gained == {("Discussion",), ("Appendix",)}
    assert _pages(ctx) == {("Results",): 12, ("Discussion",): 35, ("Appendix",): 45}
    assert _failed_searches(ctx) == {("Methods",): 1}


def test_of_the_pages_found_together_the_fewest_are_refused() -> None:
    from app.services.document_agent.structure.hierarchy_locator import TitleMatch
    from app.services.document_agent.structure.toc_on_request import (
        locate_toc_nodes,
        write_unlocated_toc_tree,
    )

    ctx = _ctx()
    write_unlocated_toc_tree(ctx)
    # Methods comes back far too late; the titles after it are right.
    pages = {"Intro": 5, "Methods": 50, "Results": 12, "Discussion": 35}

    def fake_part(part: Any, **kwargs: Any) -> Any:
        return (
            {
                (title,): (
                    TitleMatch(page=page, source="anchored", matched_line=title, candidates=[page]),
                    3,
                    60,
                )
                for title, page in pages.items()
            },
            [],
            set(),
        )

    with patch("app.services.document_agent.structure.toc_on_request._locate_part", fake_part):
        gained = locate_toc_nodes(ctx, paths={(title,) for title in pages})

    assert gained == {("Intro",), ("Results",), ("Discussion",)}
    assert _pages(ctx) == {("Intro",): 5, ("Results",): 12, ("Discussion",): 35}


def test_every_unlocated_node_is_found_when_no_node_is_named() -> None:
    from app.services.document_agent.structure.toc_on_request import write_unlocated_toc_tree

    ctx = _ctx()
    write_unlocated_toc_tree(ctx)
    _set_located(ctx, {("Methods",): 15})

    gained = _locate(ctx, None)

    assert gained == {(title,) for title in _TITLES if title != "Methods"}
    assert _pages(ctx) == {(title,): _PRINTED[title] + _OFFSET for title in _TITLES}


def test_only_a_pass_over_every_title_gives_up_the_ones_not_found() -> None:
    from app.services.document_agent.structure.anchoring_primitives import (
        deserialize_skeleton_anchor,
        serialize_skeleton_anchor,
    )
    from app.services.document_agent.structure.hierarchy_locator import TitleMatch
    from app.services.document_agent.structure.toc_on_request import write_unlocated_toc_tree
    from dataclasses import replace

    def searched(ctx: Any) -> bool:
        return deserialize_skeleton_anchor(ctx.blackboard.skeleton_anchor).every_title_searched

    ctx = _ctx()
    write_unlocated_toc_tree(ctx)
    assert "every_title_searched" not in ctx.blackboard.skeleton_anchor
    anchor = deserialize_skeleton_anchor(ctx.blackboard.skeleton_anchor)
    # Appendix was confirmed on page 30, so Discussion, on page 35, is not found before it.
    known = {("Appendix",): TitleMatch(page=30, source="react_line_grep_vlm", matched_line="", candidates=[30])}
    ctx.blackboard.skeleton_anchor = serialize_skeleton_anchor(replace(anchor, match_overrides=known))

    # Named and not found: it is searched again the next time it is named.
    assert _locate(ctx, {("Discussion",)}) == set()
    assert not searched(ctx)

    gained = _locate(ctx, None)
    assert ("Discussion",) not in gained and ("Results",) in gained
    assert searched(ctx)
    # A later request by name keeps the mark.
    _locate(ctx, {("Discussion",)})
    assert searched(ctx)


def _ctx_where_discussion_is_not_found() -> Any:
    from dataclasses import replace

    from app.services.document_agent.structure.anchoring_primitives import (
        deserialize_skeleton_anchor,
        serialize_skeleton_anchor,
    )
    from app.services.document_agent.structure.hierarchy_locator import TitleMatch
    from app.services.document_agent.structure.toc_on_request import write_unlocated_toc_tree

    ctx = _ctx()
    write_unlocated_toc_tree(ctx)
    anchor = deserialize_skeleton_anchor(ctx.blackboard.skeleton_anchor)
    # Appendix was confirmed on page 30, so Discussion, on page 35, is not found before it.
    known = {("Appendix",): TitleMatch(page=30, source="react_line_grep_vlm", matched_line="", candidates=[30])}
    ctx.blackboard.skeleton_anchor = serialize_skeleton_anchor(replace(anchor, match_overrides=known))
    return ctx


def _failed_searches(ctx: Any) -> dict[tuple[str, ...], int]:
    from app.services.document_agent.structure.anchoring_primitives import deserialize_skeleton_anchor

    return deserialize_skeleton_anchor(ctx.blackboard.skeleton_anchor).failed_searches


def test_a_title_is_no_longer_searched_after_its_searches_ended_without_a_page() -> None:
    from app.services.document_agent.structure import toc_on_request
    from app.services.document_agent.structure.toc_on_request import TITLE_SEARCH_ATTEMPTS

    ctx = _ctx_where_discussion_is_not_found()
    searched: list[list[tuple[str, ...]]] = []
    locate_part = toc_on_request._locate_part

    def recorded(part: Any, **kwargs: Any) -> Any:
        searched.append(list(kwargs["wanted"]))
        return locate_part(part, **kwargs)

    with patch.object(toc_on_request, "_locate_part", recorded):
        for attempt in range(1, TITLE_SEARCH_ATTEMPTS + 1):
            assert _locate(ctx, {("Discussion",)}) == set()
            assert _failed_searches(ctx) == {("Discussion",): attempt}
        assert searched == [[("Discussion",)]] * TITLE_SEARCH_ATTEMPTS

        assert _locate(ctx, {("Discussion",)}) == set()
        assert len(searched) == TITLE_SEARCH_ATTEMPTS
        # A pass over every title leaves it out as well.
        gained = _locate(ctx, None)
        assert ("Results",) in gained
        assert ("Discussion",) not in searched[-1]
    assert _failed_searches(ctx) == {("Discussion",): TITLE_SEARCH_ATTEMPTS}
    # The count is kept with the tree, which is stored as JSON between requests.
    ctx.blackboard.skeleton_anchor = json.loads(json.dumps(ctx.blackboard.skeleton_anchor))
    assert _failed_searches(ctx) == {("Discussion",): TITLE_SEARCH_ATTEMPTS}


def test_a_pass_cut_short_leaves_the_titles_it_did_not_search_for_the_next_one() -> None:
    from app.services.document_agent.structure import null_page_react
    from app.services.document_agent.structure.anchoring_primitives import deserialize_skeleton_anchor
    from app.services.document_agent.structure.hierarchy_locator import TitleMatch
    from app.services.document_agent.structure.toc_on_request import write_unlocated_toc_tree
    from app.services.document_agent.title_search_session import (
        TIME_BUDGET_SPENT,
        TitleSearchSession,
    )

    unprinted = {"Methods", "Results", "Discussion"}
    ctx = _ctx()
    for entry in ctx.blackboard.toc_hierarchies[0]["toc_with_level"]:
        if entry["heading"] in unprinted:
            entry["page_number"] = None
    write_unlocated_toc_tree(ctx)
    real = {title: [printed + _OFFSET] for title, printed in _PRINTED.items()}

    def pass_over_every_title(*, finds: set[str], budget_seconds: float) -> set[tuple[str, ...]]:
        """The search of Methods always ends; the other ones end only within the budget."""
        ctx.title_search = TitleSearchSession(budget_seconds=budget_seconds)

        def search(**kwargs: Any) -> Any:
            title = kwargs["title"]
            if title != "Methods" and kwargs["ctx"].title_search.is_out_of_time():
                return None, [], 0, TIME_BUDGET_SPENT
            if title not in finds:
                return None, [], 1, "react_loop_limit"
            page = real[title][0]
            match = TitleMatch(page=page, source="react_line_grep_vlm", matched_line="", candidates=[page])
            return match, [], 1, "react_line_grep_vlm"

        with patch.object(null_page_react, "locate_title_start", search):
            return _locate(ctx, None, real=real)

    # The pages found are kept, and only the title whose search ended counts one.
    assert pass_over_every_title(finds=set(), budget_seconds=0) == {("Intro",), ("Appendix",)}
    assert _failed_searches(ctx) == {("Methods",): 1}
    assert not deserialize_skeleton_anchor(ctx.blackboard.skeleton_anchor).every_title_searched

    gained = pass_over_every_title(finds=unprinted, budget_seconds=60)

    assert gained == {(title,) for title in unprinted}
    assert _pages(ctx) == {(title,): real[title][0] for title in _TITLES}
    assert deserialize_skeleton_anchor(ctx.blackboard.skeleton_anchor).every_title_searched


_SEARCH_SECONDS = 10 * 60


def _locate_with_slow_searches(
    ctx: Any, paths: Any, *, real: dict[str, int], budget_seconds: float = 3 * _SEARCH_SECONDS
) -> tuple[set[tuple[str, ...]], list[str]]:
    """One request whose title searches take ten minutes each; three fit in its time by default.

    Returns the titles that gained a page and the ones searched. A search
    that starts when the time is spent is refused, as ``locate_title_start``
    does.
    """
    from types import SimpleNamespace

    from app.services.document_agent import title_search_session
    from app.services.document_agent.structure.hierarchy_locator import TitleMatch
    from app.services.document_agent.structure.toc_on_request import locate_toc_nodes

    now = 0.0
    searched: list[str] = []

    def search(**kwargs: Any) -> Any:
        nonlocal now
        if kwargs["ctx"].title_search.is_out_of_time():
            return None, [], 0, title_search_session.TIME_BUDGET_SPENT
        now += _SEARCH_SECONDS
        searched.append(kwargs["title"])
        page = real.get(kwargs["title"])
        if page is None or not kwargs["left"] <= page <= kwargs["right"]:
            return None, [], 1, "react_loop_limit"
        match = TitleMatch(page=page, source="react_line_grep_vlm", matched_line="", candidates=[page])
        return match, [], 1, "react_line_grep_vlm"

    def verify(**kwargs: Any) -> dict[str, Any]:
        return {"confirmed": real.get(kwargs["title"]) == kwargs["page"], "reason": "ok"}

    package = "app.services.document_agent"
    ctx.title_search = title_search_session.TitleSearchSession(budget_seconds=budget_seconds)
    with (
        patch.object(title_search_session, "time", SimpleNamespace(monotonic=lambda: now)),
        patch(f"{package}.calibration.phase1.locate_title_start", search),
        patch(f"{package}.structure.toc_on_request.locate_title_start", search),
        patch(f"{package}.structure.anchoring_primitives.locate_title_start", search),
        patch(f"{package}.structure.anchoring_primitives.check_title_start_page", verify),
    ):
        return locate_toc_nodes(ctx, paths=paths), searched


def test_titles_that_are_not_found_do_not_keep_later_ones_from_being_searched() -> None:
    from app.services.document_agent.structure.toc_on_request import (
        TITLE_SEARCH_ATTEMPTS,
        write_unlocated_toc_tree,
    )

    ctx = _ctx()
    write_unlocated_toc_tree(ctx)
    # Methods and Results are not in the document; the offset changes before Discussion.
    real = {"Intro": 5, "Discussion": 40, "Appendix": 50}

    for attempt in range(1, TITLE_SEARCH_ATTEMPTS + 1):
        gained, searched = _locate_with_slow_searches(ctx, None, real=real)
        assert searched == ["Intro", "Methods", "Results"]
        assert gained == ({("Intro",)} if attempt == 1 else set())
        assert _failed_searches(ctx) == {("Methods",): attempt, ("Results",): attempt}

    gained, searched = _locate_with_slow_searches(ctx, None, real=real)
    assert searched == ["Intro", "Discussion"]
    assert gained == {("Discussion",), ("Appendix",)}
    assert _pages(ctx) == {(title,): page for title, page in real.items()}


def test_a_named_pass_cut_short_counts_the_searches_that_ended() -> None:
    from app.services.document_agent.structure.toc_on_request import write_unlocated_toc_tree

    ctx = _ctx()
    write_unlocated_toc_tree(ctx)

    gained, searched = _locate_with_slow_searches(ctx, {("Results",), ("Discussion",)}, real={})

    # The first two titles are searched for the offset, then the named ones until the time is spent.
    assert searched == ["Intro", "Methods", "Results"]
    assert gained == set()
    assert _failed_searches(ctx) == {("Intro",): 1, ("Methods",): 1, ("Results",): 1}


def test_a_title_searched_for_an_offset_when_the_time_is_spent_counts_no_search() -> None:
    from app.services.document_agent.structure.toc_on_request import write_unlocated_toc_tree

    ctx = _ctx()
    write_unlocated_toc_tree(ctx)

    gained, searched = _locate_with_slow_searches(ctx, None, real={"Intro": 5}, budget_seconds=0)

    assert (gained, searched, _failed_searches(ctx)) == (set(), [], {})


def test_a_title_found_on_a_later_search_keeps_no_count() -> None:
    from dataclasses import replace

    from app.services.document_agent.structure.anchoring_primitives import (
        deserialize_skeleton_anchor,
        serialize_skeleton_anchor,
    )

    ctx = _ctx_where_discussion_is_not_found()
    _locate(ctx, {("Discussion",), ("Methods",)})
    assert _failed_searches(ctx) == {("Discussion",): 1}

    # Appendix turns out to be on its offset page: Discussion fits before it now.
    anchor = deserialize_skeleton_anchor(ctx.blackboard.skeleton_anchor)
    appendix = replace(anchor.match_overrides[("Appendix",)], page=41 + _OFFSET)
    ctx.blackboard.skeleton_anchor = serialize_skeleton_anchor(
        replace(anchor, match_overrides={**anchor.match_overrides, ("Appendix",): appendix})
    )

    assert _locate(ctx, {("Discussion",)}) == {("Discussion",)}
    assert _failed_searches(ctx) == {}


def test_a_title_given_up_ends_no_range_and_is_settled_with_the_title_before_it() -> None:
    from app.services.document_agent.structure.toc_on_request import settled_paths

    nodes = _two_levels()
    whole_a = {("A",), ("A", "A1"), ("A", "A1", "A1a"), ("A", "A2")}

    # A waits for B. With B given up it ends at C, and B shares its last pages.
    located = {("A",): 1, ("C",): 1}
    assert settled_paths(nodes, located) == {("C",)}
    assert settled_paths(nodes, located, {("B",)}) == {("C",)}
    assert settled_paths(nodes, located, {("B",), ("B", "B1")}) == whole_a | {
        ("B",), ("B", "B1"), ("C",),
    }
    # A's own pages end at its first subsection that is not given up.
    assert settled_paths(nodes, {("A",): 1, ("A", "A2"): 1}, {("A", "A1"), ("A", "A1", "A1a")}) == {
        ("A",), ("A", "A1"), ("A", "A1", "A1a"),
    }
    # Before every located title there are no settled pages to share.
    assert settled_paths(nodes, {("C",): 1}, {("A",)}) == {("C",)}


def _toc(start: int, entries: dict[str, int]) -> dict[str, Any]:
    return {
        "toc_range": [start, start],
        "toc_range_unit": "page",
        "toc_with_level": [
            {"heading": title, "level": 1, "page_number": printed} for title, printed in entries.items()
        ],
    }


def _ctx_with_later_tocs() -> Any:
    """Four later TOCs: one inside ``Results``, a copy of it, one inside none, and one with no answer."""
    from app.services.document_agent.manifest import TocResult
    from app.services.document_agent.structure.toc_on_request import write_unlocated_toc_tree
    from app.services.document_agent.structure.toc_pairing import NestingAnswer

    ctx = _ctx()
    ctx.blackboard.toc_result = TocResult(toc_pages=[2, 26, 27, 40, 50], method="vlm_batch")
    ctx.blackboard.toc_hierarchies = [
        *ctx.blackboard.toc_hierarchies,
        _toc(26, {"R.1": 1, "R.2": 5}),
        _toc(27, {"R.1 (en)": 1, "R.2 (en)": 5}),
        _toc(40, {"Loose": 1}),
        _toc(50, {"Intro": 1, "Annex": 5}),
    ]
    answers = {
        (2, 26): NestingAnswer(inside=True, host_path=("Results",)),
        (26, 27): NestingAnswer(inside=False, is_copy=True),
        (26, 40): NestingAnswer(inside=None),
    }

    def nesting(toc_a: dict[str, Any], toc_b: dict[str, Any], **_kwargs: Any) -> NestingAnswer:
        key = (toc_a["toc_range"][0], toc_b["toc_range"][0])
        return answers.get(key, NestingAnswer(inside=False))

    with patch("app.services.document_agent.structure.toc_pairing.check_toc_nesting", nesting):
        write_unlocated_toc_tree(ctx)
    return ctx


def test_later_tocs_take_their_place_in_the_tree_without_any_page() -> None:
    ctx = _ctx_with_later_tocs()

    nodes = ctx.blackboard.skeleton_nodes
    # The parallel TOC's "Intro" repeats a top-level key, so it gets its own.
    assert [node.get("occurrence_key") or node["title"] for node in nodes] == [*_TITLES, "Intro#1", "Annex"]
    results = nodes[2]
    assert [(child["title"], child["level"]) for child in results["children"]] == [("R.1", 2), ("R.2", 2)]
    assert _pages(ctx) == {}
    records = ctx.blackboard.pending_skeleton_anchors
    # The TOC with no answer has no record: its titles are not used.
    assert [record["toc"]["toc_range"][0] for record in records] == [26, 27, 50]
    assert records[0] == {
        "toc": records[0]["toc"],
        "relationship": "contained",
        "grafted": True,
        "host": "root",
        "mount_path": ["Results"],
    }
    assert (records[1]["relationship"], records[1]["host"]) == ("paired", 0)
    assert records[2] == {
        "toc": records[2]["toc"],
        "relationship": "parallel",
        "grafted": True,
        "root_keys": ["Intro#1", "Annex"],
    }


def test_each_title_is_located_with_the_toc_that_lists_it() -> None:
    ctx = _ctx_with_later_tocs()
    # Each TOC numbers its own pages. "Intro" is listed by two of them.
    real = {
        "Intro": [5, 51],
        "Methods": [15],
        "Results": [25],
        "Discussion": [35],
        "Appendix": [45],
        "R.1": [28],
        "R.2": [32],
        "Annex": [55],
    }
    searched: list[tuple[str, list[int], int | None]] = []
    checked: list[int] = []

    gained = _locate(
        ctx,
        {("Results", "R.2"), ("Annex",), ("Discussion",)},
        real=real,
        searched=searched,
        checked=checked,
    )

    body = [page for page in range(1, 61) if page not in {2, 26, 27, 40, 50}]
    # Each TOC's first title is searched on the pages its content can be on: the contained
    # TOC's content ends before the parallel TOC; the TOC that was left out ends nothing.
    assert sorted(searched) == [
        ("Intro", [page for page in body if page >= 3], None),
        ("Intro", [page for page in body if page >= 51], None),
        ("R.1", [page for page in body if 27 <= page <= 49], None),
    ]
    # The last title of each TOC is looked at.
    assert sorted(checked) == [32, 45, 55]
    pages = _pages(ctx)
    assert {("Results", "R.2"), ("Annex",), ("Discussion",)} <= gained
    assert pages[("Results", "R.1")] == 28
    assert pages[("Results", "R.2")] == 32
    assert pages[("Discussion",)] == 35
    assert pages[("Annex",)] == 55


def test_the_chapter_list_reads_later_tocs_from_the_tree() -> None:
    from app.services.document_agent.pdf_text import page_content_map
    from app.services.page_memory.skeleton_extractor import extract_section_skeletons

    ctx = _ctx_with_later_tocs()
    _locate(ctx, None)

    skeletons = extract_section_skeletons(
        anatomy=ctx.blackboard,
        filename="doc.pdf",
        page_texts=page_content_map(ctx.blackboard.page_full_text_cache),
    )

    paths = [skeleton.section_path for skeleton in skeletons]
    assert "doc.pdf/Results/R.2" in paths
    assert "doc.pdf/Annex" in paths
    assert "doc.pdf/Intro#1" in paths


def _two_levels() -> list[Any]:
    from app.services.document_agent.structure.hierarchy_locator import TitleNode

    return [
        TitleNode(
            title="A",
            level=1,
            children=[
                TitleNode(title="A1", level=2, children=[TitleNode(title="A1a", level=3)]),
                TitleNode(title="A2", level=2),
            ],
        ),
        TitleNode(title="B", level=1, children=[TitleNode(title="B1", level=2)]),
        TitleNode(title="C", level=1),
    ]


def test_a_title_is_settled_with_the_next_title_of_its_level_located() -> None:
    from app.services.document_agent.structure.toc_on_request import settled_paths

    nodes = _two_levels()
    located = {("A", "A1", "A1a"): 1, ("A", "A2"): 1, ("B", "B1"): 1, ("C",): 1}

    # A1a ends at A2 and B1 at C; the last title ends with the document.
    assert settled_paths(nodes, located) == {("A", "A1", "A1a"), ("B", "B1"), ("C",)}
    del located[("C",)]
    assert settled_paths(nodes, located) == {("A", "A1", "A1a")}


def test_a_chapter_with_a_range_settles_the_titles_below_it() -> None:
    from app.services.document_agent.structure.toc_on_request import settled_paths

    nodes = _two_levels()
    whole_a = {("A",), ("A", "A1"), ("A", "A1", "A1a"), ("A", "A2")}

    # A alone has no range yet.
    assert settled_paths(nodes, {("A",): 1}) == set()
    assert settled_paths(nodes, {("A",): 1, ("B",): 1}) == whole_a
    # A title located below A divides its pages; they stay in units.
    assert settled_paths(nodes, {("A",): 1, ("A", "A2"): 1, ("B",): 1}) == whole_a
    # A2 is the last of its level: its range ends at B, which has no page.
    assert settled_paths(nodes, {("A", "A1"): 1, ("A", "A2"): 1}) == {
        ("A", "A1"), ("A", "A1", "A1a"),
    }


def test_a_chapter_s_own_pages_end_at_its_first_subsection() -> None:
    from app.services.document_agent.structure.toc_on_request import settled_paths

    nodes = _two_levels()

    # A has no range, but the pages before A1 are its own.
    assert settled_paths(nodes, {("A",): 1, ("A", "A1"): 1}) == {("A",)}
    # A later subsection does not say where A's own pages end.
    assert settled_paths(nodes, {("A",): 1, ("A", "A2"): 1}) == set()


def test_the_titles_inside_a_chapter_get_their_pages_with_its_range() -> None:
    from app.services.document_agent.structure.toc_on_request import write_unlocated_toc_tree

    ctx = _ctx()
    ctx.blackboard.toc_hierarchies[0]["toc_with_level"] = [
        {"heading": "Part", "level": 1, "page_number": 11},
        {"heading": "First", "level": 2, "page_number": 11},
        {"heading": "Second", "level": 2, "page_number": 21},
        {"heading": "Next", "level": 1, "page_number": 31},
    ]
    write_unlocated_toc_tree(ctx)

    checked: list[int] = []
    # Part and Next agree on the offset, so the titles between them need no look.
    assert _locate(ctx, {("Part",), ("Next",)}, checked=checked) == {
        ("Part",), ("Part", "First"), ("Part", "Second"), ("Next",),
    }
    assert checked == [35]
    assert _locate(ctx, {("Part", "Second")}) == set()
    assert _pages(ctx) == {
        ("Part",): 15, ("Part", "First"): 15, ("Part", "Second"): 25, ("Next",): 35,
    }
