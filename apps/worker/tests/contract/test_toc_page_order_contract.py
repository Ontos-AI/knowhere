"""Contract tests for titles whose page breaks the order of the TOC."""

from __future__ import annotations

import os
from unittest.mock import patch

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("TMP_PATH", "/tmp/knowhere-test")
os.environ.setdefault("S3_BUCKET_NAME", "test-uploads")
os.environ.setdefault("S3_ACCESS_KEY_ID", "test")
os.environ.setdefault("S3_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("S3_TEMP_PATH", "/tmp")

from app.services.document_agent.manifest import TocResult, ToolContext
from app.services.document_agent.state import ProfileBlackboard
from app.services.document_agent.structure.anchoring_primitives import (
    SkeletonAnchor,
    deserialize_skeleton_anchor,
)
from app.services.document_agent.structure.hierarchy_locator import (
    TitleMatch,
    TitleNode,
    resolve_hierarchy_page_ranges,
)
from app.services.document_agent.structure.toc_anchoring import (
    run_toc_anchoring,
    write_physical_page_skeleton,
)
from app.services.document_agent.structure.toc_page_order import (
    drop_leaves_out_of_page_order,
    out_of_page_order,
)
from app.services.document_agent.structure.toc_pairing import NestingAnswer


def _match(title: str, page: int) -> TitleMatch:
    return TitleMatch(page=page, source="anchored", matched_line=title, candidates=[page], evidence={})


def _anchor(pages: dict[tuple[str, ...], int]) -> SkeletonAnchor:
    return SkeletonAnchor(
        offset=0,
        offset_status="ok",
        match_overrides={path: _match(path[-1], page) for path, page in pages.items()},
        null_page_report=[],
        bulk_count=len(pages),
    )


def _leaf(title: str, page: int, level: int = 1) -> TitleNode:
    return TitleNode(title=title, level=level, printed_page=page)


def _ctx(*, hierarchies: list[dict], page_count: int) -> ToolContext:
    ctx = ToolContext(
        pdf_path="/tmp/page-order.pdf",
        job_id="page-order-test",
        blackboard=ProfileBlackboard(page_count=page_count),
        trace=None,
        settings={},
    )
    ctx.blackboard.toc_hierarchies = hierarchies
    ctx.blackboard.toc_result = TocResult(method="vlm_batch", toc_pages=[1])
    ctx.blackboard.page_full_text_cache = {page: "body" for page in range(1, page_count + 1)}
    return ctx


def test_the_fewest_titles_are_given_up() -> None:
    # One page far too late: only that title goes, not the ones after it.
    assert out_of_page_order([5, 50, 12, 35]) == {1}
    assert out_of_page_order([5, 15, 12, 35]) == {2}
    assert out_of_page_order([5, 12, 35]) == set()
    assert out_of_page_order([]) == set()


def test_titles_on_the_same_page_are_in_order() -> None:
    assert out_of_page_order([5, 9, 9, 9, 12]) == set()


def test_with_a_choice_the_earlier_title_is_kept() -> None:
    assert out_of_page_order([10, 20, 15]) == {2}
    assert out_of_page_order([10, 20, 15, 18]) == {1}


def test_the_sections_after_a_misplaced_one_stay_under_their_own_chapter() -> None:
    nodes = [
        TitleNode(title="1939", level=1, children=[_leaf("a", 100, 2), _leaf("b", 250, 2)]),
        TitleNode(title="1965", level=1, children=[_leaf("c", 197, 2), _leaf("d", 200, 2)]),
    ]
    anchor = _anchor(
        {("1939", "a"): 100, ("1939", "b"): 250, ("1965", "c"): 197, ("1965", "d"): 200}
    )

    kept, kept_anchor = drop_leaves_out_of_page_order(nodes, anchor)

    assert [(node.title, [child.title for child in node.children]) for node in kept] == [
        ("1939", ["a"]),
        ("1965", ["c", "d"]),
    ]
    assert set(kept_anchor.match_overrides) == {("1939", "a"), ("1965", "c"), ("1965", "d")}
    assert kept_anchor.pruned_count == 1
    ranges = resolve_hierarchy_page_ranges(
        kept, page_count=300, match_overrides=kept_anchor.match_overrides
    )
    # b's pages belong to the title before it.
    assert [(item.path_titles, item.start_page, item.end_page) for item in ranges] == [
        (("1939", "a"), 100, 197),
        (("1965", "c"), 197, 200),
        (("1965", "d"), 200, 300),
    ]


def test_a_tree_in_page_order_is_returned_as_it_is() -> None:
    nodes = [_leaf("A", 10), _leaf("B", 20)]
    anchor = _anchor({("A",): 10, ("B",): 20})

    kept, kept_anchor = drop_leaves_out_of_page_order(nodes, anchor)

    assert kept is nodes
    assert kept_anchor is anchor


def test_a_chapter_left_without_sections_is_checked_with_its_own_page() -> None:
    nodes = [
        TitleNode(
            title="Late", level=1, printed_page=50, children=[_leaf("x", 52, 2), _leaf("y", 55, 2)]
        ),
        _leaf("Q", 12),
        _leaf("R", 35),
        _leaf("S", 40),
    ]
    anchor = _anchor(
        {("Late",): 50, ("Late", "x"): 52, ("Late", "y"): 55, ("Q",): 12, ("R",): 35, ("S",): 40}
    )

    kept, kept_anchor = drop_leaves_out_of_page_order(nodes, anchor)

    assert [node.title for node in kept] == ["Q", "R", "S"]
    assert set(kept_anchor.match_overrides) == {("Q",), ("R",), ("S",)}


def test_the_full_parse_drops_the_misplaced_title_of_a_printed_toc() -> None:
    titles = {"Alpha": 10, "Bravo": 50, "Charlie": 15, "Delta": 30}
    hierarchies = [
        {
            "toc_range": [1, 1],
            "toc_range_unit": "page",
            "toc_with_level": [
                {"heading": title, "level": 1, "page_number": page} for title, page in titles.items()
            ],
        }
    ]
    ctx = _ctx(hierarchies=hierarchies, page_count=60)

    def fake_anchor(**kwargs):
        return (
            [_leaf(title, page) for title, page in titles.items()],
            _anchor({(title,): page for title, page in titles.items()}),
        )

    with patch(
        "app.services.document_agent.calibration.orchestrator.anchor_hierarchy",
        side_effect=fake_anchor,
    ):
        run_toc_anchoring(ctx)

    assert [node["title"] for node in ctx.blackboard.skeleton_nodes] == ["Alpha", "Charlie", "Delta"]
    anchor = deserialize_skeleton_anchor(ctx.blackboard.skeleton_anchor)
    assert {path: match.page for path, match in anchor.match_overrides.items()} == {
        ("Alpha",): 10,
        ("Charlie",): 15,
        ("Delta",): 30,
    }


def test_a_later_toc_drops_its_misplaced_title_before_it_is_hung_under_its_entry() -> None:
    inner_titles = {"Inner": 12, "Stray": 39, "Next": 14, "Last": 20}
    hierarchies = [
        {
            "toc_range": [1, 1],
            "toc_range_unit": "page",
            "toc_with_level": [
                {"heading": "Host", "level": 1, "page_number": 10},
                {"heading": "Tail", "level": 1, "page_number": 40},
            ],
        },
        {
            "toc_range": [5, 5],
            "toc_range_unit": "page",
            "toc_with_level": [
                {"heading": title, "level": 1, "page_number": page}
                for title, page in inner_titles.items()
            ],
        },
    ]
    ctx = _ctx(hierarchies=hierarchies, page_count=50)

    def fake_anchor(**kwargs):
        return [_leaf("Host", 10), _leaf("Tail", 40)], _anchor({("Host",): 10, ("Tail",): 40})

    with (
        patch(
            "app.services.document_agent.calibration.orchestrator.anchor_hierarchy",
            side_effect=fake_anchor,
        ),
        patch("app.services.document_agent.calibration.service.calibrate_offset", return_value=object()),
        patch("app.services.document_agent.calibration.procedure.pick_primary_offset", return_value=0),
        patch(
            "app.services.document_agent.calibration.procedure.finalize_calibration_result",
            return_value=(
                [_leaf(title, page) for title, page in inner_titles.items()],
                _anchor({(title,): page for title, page in inner_titles.items()}),
                True,
            ),
        ),
        patch(
            "app.services.document_agent.structure.toc_pairing.check_toc_nesting",
            return_value=NestingAnswer(inside=True, host_path=("Host",)),
        ),
    ):
        run_toc_anchoring(ctx)

    record = ctx.blackboard.pending_skeleton_anchors[0]
    assert record.get("grafted") is True
    assert record["mount_path"] == ["Host"]
    host = next(node for node in ctx.blackboard.skeleton_nodes if node["title"] == "Host")
    assert [child["title"] for child in host["children"]] == ["Inner", "Next", "Last"]


def test_bookmarks_drop_the_misplaced_title() -> None:
    pages = {"Preface": 3, "Stray": 40, "One": 5, "Two": 20}
    hierarchy = {
        "source": "pdf_outline",
        "toc_with_level": [
            {"heading": title, "level": 1, "physical_page": page} for title, page in pages.items()
        ],
    }
    ctx = _ctx(hierarchies=[], page_count=50)

    assert write_physical_page_skeleton(
        ctx,
        hierarchies=[hierarchy],
        page_texts={page: "body" for page in range(1, 51)},
        body_pages=list(range(1, 51)),
        page_count=50,
        source="pdf_outline",
    )

    assert [node["title"] for node in ctx.blackboard.skeleton_nodes] == ["Preface", "One", "Two"]
    anchor = deserialize_skeleton_anchor(ctx.blackboard.skeleton_anchor)
    assert {path: match.page for path, match in anchor.match_overrides.items()} == {
        ("Preface",): 3,
        ("One",): 5,
        ("Two",): 20,
    }
