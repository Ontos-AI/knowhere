"""OUTLINE route inside run_toc_anchoring: skip calibrate VLM when outline wins."""

from __future__ import annotations

import os
from typing import Any
from unittest.mock import patch

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("TMP_PATH", "/tmp/knowhere-test")
os.environ.setdefault("S3_BUCKET_NAME", "test-uploads")
os.environ.setdefault("S3_ACCESS_KEY_ID", "test")
os.environ.setdefault("S3_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("S3_TEMP_PATH", "/tmp")

from app.services.document_agent.manifest import TocResult, ToolContext, ToolResult
from app.services.document_agent.state import ProfileBlackboard
from app.services.document_agent.structure.toc_anchoring import run_toc_anchoring
from app.services.page_memory.skeleton_extractor import (
    SectionSkeleton,
    extract_section_skeletons,
)


def _outline_roots() -> list[dict[str, Any]]:
    return [
        {
            "title": "第一章",
            "level": 1,
            "page": 10,
            "children": [
                {
                    "title": "第二章",
                    "level": 2,
                    "page": 15,
                    "children": [],
                },
                {
                    "title": "截断章节",
                    "level": 2,
                    "page": None,
                    "children": [],
                },
            ],
        }
    ]


def _ctx(*, toc_pages: list[int] | None = None) -> ToolContext:
    pages = [2, 3, 4, 5] if toc_pages is None else toc_pages
    blackboard = ProfileBlackboard(page_count=20)
    blackboard.page_full_text_cache = {
        2: "目录\n第一章 ...... 3\n第二章 ...... 8",
        3: "目录续\n更多条目",
        4: "目录续\n再多条目",
        5: "目录尾",
        10: "第一章\n正文",
        15: "第二章\n正文",
    }
    # Written by find-stage probe.outline; anchoring only consumes it.
    blackboard.pdf_outline_roots = _outline_roots()
    blackboard.toc_result = TocResult(
        method="vlm_batch",
        toc_pages=pages,
        notes="confirmed toc pages from extract",
    )
    blackboard.toc_hierarchies = [
        {
            "source": "vlm",
            "toc_range": [2, 5],
            "toc_range_unit": "page",
            "toc_with_level": [
                {"heading": "第一章", "level": 1, "page_number": 3},
                {"heading": "第二章", "level": 1, "page_number": 8},
            ],
        }
    ]
    return ToolContext(
        pdf_path="/tmp/doc.pdf",
        job_id="job-outline-anchor",
        blackboard=blackboard,
        trace=None,
        settings={},
    )


def _no_null_parent_locate(**kwargs: Any) -> tuple[dict[Any, Any], list[Any]]:
    return dict(kwargs["match_overrides"]), []


def test_outline_wins_skips_calibrate_and_keeps_confirmed_toc_pages() -> None:
    ctx = _ctx()
    calibrate_calls = {"count": 0}
    judge_calls: list[dict[str, Any]] = []
    probe_calls = {"count": 0}

    def fake_judge(tool_ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        del tool_ctx
        judge_calls.append(args)
        return ToolResult(
            status="ok",
            payload={"choice": "outline", "reason": "broader coverage"},
        )

    def fake_probe(tool_ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        del tool_ctx, args
        probe_calls["count"] += 1
        return ToolResult(status="ok", payload={"roots": []})

    def fake_calibrate(*args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        calibrate_calls["count"] += 1
        raise AssertionError("calibrate_offset must not run when outline wins")

    with (
        patch(
            "app.services.document_agent.tools.probe_outline.probe_outline",
            side_effect=fake_probe,
        ),
        patch(
            "app.services.document_agent.tools.judge_toc_source.judge_toc_source",
            side_effect=fake_judge,
        ),
        patch(
            "app.services.document_agent.calibration.service.calibrate_offset",
            side_effect=fake_calibrate,
        ),
        patch(
            "app.services.document_agent.structure.anchoring_primitives."
            "locate_null_page_overrides",
            side_effect=_no_null_parent_locate,
        ),
    ):
        run_toc_anchoring(ctx)

    assert probe_calls["count"] == 0
    assert calibrate_calls["count"] == 0
    assert len(judge_calls) == 1
    assert judge_calls[0]["toc_pages"] == [2, 3, 4, 5]
    # Null outline destinations stay in the judge digest…
    assert "截断章节" in str(judge_calls[0].get("outline_digest") or "")
    assert ctx.blackboard.toc_result is not None
    assert ctx.blackboard.toc_result.toc_pages == [2, 3, 4, 5]
    assert ctx.blackboard.toc_result.method == "pdf_outline"
    assert ctx.blackboard.skeleton_anchor is not None
    assert ctx.blackboard.skeleton_anchor["source"] == "pdf_outline"
    assert ctx.blackboard.skeleton_anchor["offset_status"] == "ok"
    assert ctx.blackboard.toc_hierarchies is not None
    assert ctx.blackboard.toc_hierarchies[0]["source"] == "pdf_outline"
    # …but are omitted from the anchoring hierarchy (no null-page ReAct targets).
    anchored_rows = ctx.blackboard.toc_hierarchies[0]["toc_with_level"]
    assert [row["heading"] for row in anchored_rows] == ["第一章", "第二章"]
    assert all("physical_page" in row for row in anchored_rows)


def test_outline_without_toc_pages_adopts_without_judge() -> None:
    ctx = _ctx(toc_pages=[])
    judge_calls = {"count": 0}

    def fake_judge(tool_ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        del tool_ctx, args
        judge_calls["count"] += 1
        return ToolResult(status="ok", payload={"choice": "outline"})

    with (
        patch(
            "app.services.document_agent.tools.judge_toc_source.judge_toc_source",
            side_effect=fake_judge,
        ),
        patch(
            "app.services.document_agent.structure.anchoring_primitives."
            "locate_null_page_overrides",
            side_effect=_no_null_parent_locate,
        ),
    ):
        run_toc_anchoring(ctx)

    assert judge_calls["count"] == 0
    assert ctx.blackboard.skeleton_anchor is not None
    assert ctx.blackboard.skeleton_anchor["source"] == "pdf_outline"


def test_printed_toc_wins_uses_vlm_calibrate_path() -> None:
    ctx = _ctx()
    vlm_anchor_calls = {"count": 0}

    def fake_judge(tool_ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        del tool_ctx, args
        return ToolResult(
            status="ok",
            payload={"choice": "printed_toc", "reason": "printed finer"},
        )

    def fake_anchor_hierarchy(**kwargs: Any) -> Any:
        del kwargs
        vlm_anchor_calls["count"] += 1
        from app.services.document_agent.structure.anchoring_primitives import (
            SkeletonAnchor,
        )

        return [], SkeletonAnchor(
            offset=0,
            offset_status="ok",
            match_overrides={},
            null_page_report=[],
            bulk_count=0,
        )

    with (
        patch(
            "app.services.document_agent.tools.judge_toc_source.judge_toc_source",
            side_effect=fake_judge,
        ),
        patch(
            "app.services.document_agent.calibration.orchestrator.anchor_hierarchy",
            side_effect=fake_anchor_hierarchy,
        ),
    ):
        run_toc_anchoring(ctx)

    assert vlm_anchor_calls["count"] == 1
    assert ctx.blackboard.toc_result is not None
    assert ctx.blackboard.toc_result.method == "vlm_batch"
    assert ctx.blackboard.toc_hierarchies is not None
    assert ctx.blackboard.toc_hierarchies[0]["source"] == "vlm"


def test_merge_printed_toc_texts_drops_lines_shared_across_pages() -> None:
    from app.services.document_agent.tools.judge_toc_source import (
        merge_printed_toc_texts,
    )

    merged = merge_printed_toc_texts(
        [
            "Manual Title\nCONTENTS\nChapter 1 ...... 10",
            "Manual Title\nCONTENTS\nChapter 2 ...... 20",
            "Manual Title\nChapter 3 ...... 30",
        ]
    )
    assert merged == "Chapter 1 ...... 10\nChapter 2 ...... 20\nChapter 3 ...... 30"


def test_merge_printed_toc_texts_single_page_unchanged() -> None:
    from app.services.document_agent.tools.judge_toc_source import (
        merge_printed_toc_texts,
    )

    text = "CONTENTS\nChapter 1 ...... 10\nChapter 1 ...... 10"
    assert merge_printed_toc_texts([text]) == text


def _unnumbered_toc(start: int, end: int) -> dict[str, Any]:
    return {
        "source": "vlm",
        "toc_range": [start, end],
        "toc_range_unit": "page",
        "toc_with_level": [{"heading": "小节", "level": 1, "page_number": None}],
    }


def _run_with_outline_judge(ctx: ToolContext) -> list[dict[str, Any]]:
    judge_calls: list[dict[str, Any]] = []

    def fake_judge(tool_ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        del tool_ctx
        judge_calls.append(args)
        return ToolResult(status="ok", payload={"choice": "outline"})

    with (
        patch(
            "app.services.document_agent.tools.judge_toc_source.judge_toc_source",
            side_effect=fake_judge,
        ),
        patch(
            "app.services.document_agent.structure.anchoring_primitives."
            "locate_null_page_overrides",
            side_effect=_no_null_parent_locate,
        ),
    ):
        run_toc_anchoring(ctx)
    return judge_calls


def test_judge_reads_only_numbered_toc_pages() -> None:
    ctx = _ctx(toc_pages=[2, 3, 4, 5, 12])
    assert ctx.blackboard.toc_hierarchies is not None
    ctx.blackboard.toc_hierarchies.append(_unnumbered_toc(12, 12))

    judge_calls = _run_with_outline_judge(ctx)

    assert [call["toc_pages"] for call in judge_calls] == [[2, 3, 4, 5]]
    assert ctx.blackboard.toc_result is not None
    assert ctx.blackboard.toc_result.toc_pages == [2, 3, 4, 5, 12]
    assert ctx.blackboard.skeleton_anchor is not None
    assert ctx.blackboard.skeleton_anchor["source"] == "pdf_outline"


def test_outline_with_only_unnumbered_tocs_adopts_without_judge() -> None:
    ctx = _ctx()
    ctx.blackboard.toc_hierarchies = [_unnumbered_toc(2, 5)]

    judge_calls = _run_with_outline_judge(ctx)

    assert judge_calls == []
    assert ctx.blackboard.toc_result is not None
    assert ctx.blackboard.toc_result.toc_pages == [2, 3, 4, 5]
    assert ctx.blackboard.skeleton_anchor is not None
    assert ctx.blackboard.skeleton_anchor["source"] == "pdf_outline"


def _resolve_occurrences(
    rows: list[tuple[int, str, int]],
    texts: dict[int, str],
    *,
    numbered_toc_page: int | None = None,
) -> list[SectionSkeleton]:
    """Anchor an outline; ``numbered_toc_page`` adds a printed TOC it beats."""
    toc_pages = [] if numbered_toc_page is None else [numbered_toc_page]
    ctx = _ctx(toc_pages=toc_pages)
    board = ctx.blackboard
    board.toc_hierarchies = [] if numbered_toc_page is None else [{
        "source": "vlm",
        "toc_range": [numbered_toc_page, numbered_toc_page],
        "toc_range_unit": "page",
        "toc_with_level": [{"heading": "Chapter", "level": 1, "page_number": 1}],
    }]
    board.page_full_text_cache = texts
    board.pdf_outline_roots = []
    stack: list[dict[str, Any]] = []
    for level, title, page in rows:
        while stack and stack[-1]["level"] >= level:
            stack.pop()
        node = {"level": level, "title": title, "page": page, "children": []}
        (stack[-1]["children"] if stack else board.pdf_outline_roots).append(node)
        stack.append(node)
    if numbered_toc_page is None:
        run_toc_anchoring(ctx)
    else:
        assert _run_with_outline_judge(ctx)
    return extract_section_skeletons(anatomy=board, filename="Book", page_texts=texts)


def test_outline_occurrences_keep_each_note_under_its_own_report() -> None:
    rows = [(1, "Appendix", 2)]
    texts = {2: "Appendix"}
    for page in (3, 6, 9, 12):
        rows.extend([
            (2, "Report", page),
            (3, f"Comment {page}", page + 1),
            (3, "Notes", page + 2),
        ])
        texts.update({
            page: "Report", page + 1: f"Comment {page}", page + 2: "Notes",
        })

    skeletons = _resolve_occurrences(rows, texts)
    for page in (3, 6, 9, 12):
        label = f"Report（第{page}页）"
        path = f"Book/Appendix/{label}"
        branch = [item for item in skeletons if item.parent_path == path]
        assert [(item.title, item.start_page) for item in branch] == [
            (f"Comment {page}", page + 1), ("Notes", page + 2)
        ]
        assert branch[1].evidence["section_title_overrides"] == {label: "Report"}
        assert any(item.title == "Report" and item.section_path == path for item in skeletons)


def test_outline_occurrences_share_a_page_without_coalescing_or_renaming_literals() -> None:
    literal = "Notes(第4页,第1处)"
    rows = [(1, "Notes", 4), (1, "Notes", 4), (1, literal, 7)]
    skeletons = _resolve_occurrences(rows, {4: "Notes\nFirst\nNotes\nSecond", 7: literal})
    notes = [item for item in skeletons if item.title == "Notes"]
    assert len({item.section_path for item in notes}) == 2
    assert all("第4页" in item.section_path and item.section_path != f"Book/{literal}" for item in notes)
    assert any(item.section_path == f"Book/{literal}" and item.title == literal for item in skeletons)


def test_same_page_reports_keep_their_own_children_in_bookmark_order() -> None:
    skeletons: list[SectionSkeleton] = _resolve_occurrences(
        [(1, "Appendix", 2),
         (2, "Report", 4), (3, "Mooring", 4),
         (2, "Report", 4), (3, "Inventory", 4),
         (1, "End", 5)],
        {2: "Appendix", 4: "Report\nMooring\nReport\nInventory", 5: "End"},
    )
    # A parent that starts with its first child is represented by that child's path.
    children: list[SectionSkeleton] = [item for item in skeletons if item.start_page == 4]
    assert [item.section_path for item in children] == [
        "Book/Appendix/Report（第4页，第1处）/Mooring",
        "Book/Appendix/Report（第4页，第2处）/Inventory",
    ]
    for index, child in enumerate(children, 1):
        label: str = f"Report（第4页，第{index}处）"
        assert child.parent_path == f"Book/Appendix/{label}"
        assert child.evidence["section_title_overrides"] == {label: "Report"}


_UNVERIFIED_VOLUME_ROWS = [
    (1, "Volume", 2), (2, "Essays", 3), (3, "Report", 3), (4, "Notes", 3),
    (1, "End", 6),
]
_UNVERIFIED_VOLUME_TEXTS = {
    1: "Front", 2: "Separator", 3: "Essays\nReport\nNotes",
    4: "Body one", 5: "Body two", 6: "End",
}


def test_outline_keeps_verified_descendants_when_a_volume_is_unverified() -> None:
    skeletons: list[SectionSkeleton] = _resolve_occurrences(
        _UNVERIFIED_VOLUME_ROWS, _UNVERIFIED_VOLUME_TEXTS, numbered_toc_page=19,
    )
    assert any(item.section_path == "Book/Essays/Report/Notes" and item.start_page == 3
               for item in skeletons)
    assert any(item.section_path == "Book/End" and item.start_page == 6 for item in skeletons)
    assert all("Volume" not in item.section_path for item in skeletons)


def test_outline_without_numbered_toc_keeps_every_bookmark_as_given() -> None:
    skeletons: list[SectionSkeleton] = _resolve_occurrences(
        _UNVERIFIED_VOLUME_ROWS, _UNVERIFIED_VOLUME_TEXTS,
    )
    assert any(item.section_path == "Book/Volume" and item.start_page == 2
               for item in skeletons)
    assert any(item.section_path == "Book/Volume/Essays/Report/Notes"
               and item.start_page == 3 for item in skeletons)
    assert any(item.section_path == "Book/End" and item.start_page == 6 for item in skeletons)


def test_outline_does_not_reinstate_a_rejected_bookmark_from_the_next_page() -> None:
    skeletons: list[SectionSkeleton] = _resolve_occurrences(
        [(1, "Before", 1), (1, "Misplaced", 3), (2, "Notes", 4)],
        {1: "Before", 3: "Divider", 4: "Misplaced\nNotes"},
        numbered_toc_page=19,
    )
    assert all("Misplaced" not in item.section_path for item in skeletons)
    assert any(item.title == "Notes" and item.start_page == 4 for item in skeletons)


def test_outline_occurrences_round_trip_headings_containing_spaced_slashes() -> None:
    skeletons = _resolve_occurrences(
        [(1, "East / West", 3), (1, "East / West", 7)],
        {3: "East / West", 7: "East / West"},
    )
    assert [s.start_page for s in skeletons if s.title == "East / West"] == [3, 7]


def test_printed_occurrences_use_calibrated_pages_across_resume_and_refinement() -> None:
    from app.services.document_agent.structure.anchoring_primitives import (
        SkeletonAnchor,
        bulk_offset_matches,
        serialize_skeleton_anchor,
        serialize_title_node,
    )
    from app.services.document_agent.structure.hierarchy_locator import (
        extract_toc_nodes,
        iter_leaf_title_nodes,
    )
    from app.services.page_memory._utils import build_hierarchy_scopes
    from app.services.page_memory.node_assembler import identify_leaf_nodes
    from app.services.page_memory.phase_a import build_coarse_dataframe, skeletons_from_rows

    board = _ctx(toc_pages=[]).blackboard
    board.toc_hierarchies = [{
        "source": "vlm", "toc_range": [1, 2], "toc_range_unit": "page",
        "toc_with_level": [
            {"heading": "Notes", "level": 1, "page_number": page} for page in (1, 4)
        ],
    }]
    nodes = extract_toc_nodes(board.toc_hierarchies)
    matches = bulk_offset_matches(iter_leaf_title_nodes(nodes), offset=5)
    board.skeleton_nodes = [serialize_title_node(node) for node in nodes]
    board.skeleton_anchor = serialize_skeleton_anchor(SkeletonAnchor(
        offset=5, offset_status="ok", match_overrides=matches, null_page_report=[], bulk_count=2,
    ))
    items = extract_section_skeletons(anatomy=board, filename="Book", page_texts={})
    serialized = [item.to_dict() for item in items]
    resumed = skeletons_from_rows(serialized)
    assert [item.to_dict() for item in resumed] == serialized
    scopes = build_hierarchy_scopes(skeletons=resumed, filename="Book", page_count=20)
    coarse = build_coarse_dataframe(
        coarse_scopes=scopes, page_texts={6: "Early", 9: "Late"},
        body_text_by_page={}, toc_pages=[], page_count=20, filename="Book",
    )
    leaves = identify_leaf_nodes(resumed)
    for page in (6, 9):
        label = f"Notes（第{page}页）"
        path = f"Book/{label}"
        row = coarse[coarse["path"] == path].iloc[0]
        leaf = next(item for item in leaves if item.section_path == path)
        assert leaf.title == "Notes" and leaf.start_page == page
        assert row["extra_metadata"]["section_title_overrides"] == {label: "Notes"}
        assert leaf.section_metadata["section_title_overrides"] == {label: "Notes"}
    early, late = (coarse[coarse["path"] == f"Book/Notes（第{page}页）"].iloc[0] for page in (6, 9))
    assert early["content"] == "Early\n\nLate"
    assert late["content"] == "[SAME-AS Book/Notes（第6页） p9]"


def test_repeated_headings_keep_shared_pages_with_the_first_covering_section() -> None:
    from app.services.page_memory._utils import build_hierarchy_scopes
    from app.services.page_memory.phase_a import build_coarse_dataframe

    rows: list[tuple[int, str, int]] = [
        (1, "Preface", 1), (1, "Report", 2), (2, "Notes", 2), (2, "Content", 2),
        (1, "Report", 4), (2, "Notes", 4), (2, "Comment", 4), (1, "End", 6),
    ]
    texts: dict[int, str] = {
        1: "Preface", 2: "Report Notes Content First", 3: "First tail",
        4: "Report Notes Comment Second", 5: "Second tail", 6: "End",
    }
    items: list[SectionSkeleton] = _resolve_occurrences(rows, texts)
    scopes = build_hierarchy_scopes(skeletons=items, filename="Book", page_count=20)
    frame = build_coarse_dataframe(
        coarse_scopes=scopes, page_texts=texts, body_text_by_page=texts,
        toc_pages=[], page_count=20, filename="Book",
    )
    bodies: dict[str, str] = dict(zip(frame["path"], frame["content"], strict=True))
    first: str = "Book/Report（第2页）/Content"
    second: str = "Book/Report（第4页）/Comment"
    assert bodies["Book/Preface"] == f"Preface\n\n{texts[2]}"
    assert bodies["Book/Report（第2页）/Notes"] == "[SAME-AS Book/Preface p2]"
    assert bodies[first] == f"[SAME-AS Book/Preface p2]\n\nFirst tail\n\n{texts[4]}"
    assert bodies["Book/Report（第4页）/Notes"] == f"[SAME-AS {first} p4]"
    assert bodies[second] == f"[SAME-AS {first} p4]\n\nSecond tail\n\nEnd"
    assert bodies["Book/End"] == f"[SAME-AS {second} p6]"
    for page in (2, 4, 6):
        assert sum(texts[page] in body for body in bodies.values()) == 1
    assert frame[frame["path"] == first].iloc[0]["extra_metadata"]["body_text_preview"] == (
        "Report Notes Content First First tail Report Notes Comment Second"
    )


def test_repeated_headings_keep_the_shared_end_page_when_refinement_resumes() -> None:
    from app.services.page_memory._utils import build_hierarchy_scopes
    from app.services.page_memory.phase_a import build_phase_a_manifest, skeletons_from_rows

    items: list[SectionSkeleton] = _resolve_occurrences(
        [(1, "Report", 2), (1, "Report", 4)],
        {2: "Report", 3: "First tail", 4: "Report"},
    )
    scopes = build_hierarchy_scopes(skeletons=items, filename="Book", page_count=20)
    manifest = build_phase_a_manifest(
        filename="Book", page_count=20, skeletons=items, coarse_scopes=scopes,
        next_title_by_path={}, toc_pages=[],
    )
    scope = next(entry for entry in manifest["scopes"] if entry["scope_id"] == "p2-4")
    assert scope["processing_pages"] == [2, 3, 4]
    assert scope["page_count"] == 3
    restored: list[SectionSkeleton] = skeletons_from_rows(scope["skeletons"])
    assert [(item.section_path, item.end_page) for item in restored] == [("Book/Report（第2页）", 4)]
