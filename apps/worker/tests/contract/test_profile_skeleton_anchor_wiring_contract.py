"""PROFILE writes skeleton_anchor; C4 does not recalibrate."""

from __future__ import annotations

import os
from unittest.mock import patch

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("TMP_PATH", "/tmp/knowhere-test")
os.environ.setdefault("S3_BUCKET_NAME", "test-uploads")
os.environ.setdefault("S3_ACCESS_KEY_ID", "test")
os.environ.setdefault("S3_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("S3_TEMP_PATH", "/tmp")

from app.services.document_agent.manifest import (
    PageAnatomyMap,
    PageFeature,
    PageLabel,
    TocResult,
    ToolContext,
)
from app.services.document_agent.state import ProfileBlackboard
from app.services.document_agent.structure.anchoring_primitives import (
    SkeletonAnchor,
    serialize_skeleton_anchor,
    serialize_title_node,
)
from app.services.document_agent.structure.hierarchy_locator import (
    TitleMatch,
    TitleNode,
)
from app.services.document_agent.structure.toc_anchoring import run_toc_anchoring
from app.services.document_agent.structure.toc_pairing import NestingAnswer
from app.services.page_memory.skeleton_extractor import extract_section_skeletons


def _ctx(*, page_count: int = 10) -> ToolContext:
    return ToolContext(
        pdf_path="/tmp/doc.pdf",
        job_id="job-wire",
        blackboard=ProfileBlackboard(page_count=page_count),
        trace=None,
        settings={},
    )


def _toc() -> list[dict[str, object]]:
    return [
        {
            "toc_range": [1, 1],
            "toc_range_unit": "page",
            "toc_with_level": [
                {"heading": "Ch1", "level": 1, "page_number": 2},
            ],
        }
    ]


def _node() -> TitleNode:
    return TitleNode(title="Ch1", level=1, printed_page=2, children=[])


def _anchor(*, title: str = "Ch1", page: int = 2) -> SkeletonAnchor:
    return SkeletonAnchor(
        offset=0,
        offset_status="ok",
        match_overrides={
            (title,): TitleMatch(
                page=page,
                source="anchored",
                matched_line=title,
                candidates=[page],
                evidence={},
            )
        },
        null_page_report=[],
        bulk_count=1,
        pruned_count=0,
        locate_method="offset_guided_bulk",
    )


def _anatomy(*, with_anchor: bool) -> PageAnatomyMap:
    kwargs: dict[str, object] = {
        "job_id": "job-wire",
        "file_path": "/tmp/doc.pdf",
        "page_count": 10,
        "page_features": [
            PageFeature(
                page=page,
                raw_text_length=20,
                text_density=0.1,
                image_coverage=0.0,
                image_count=0,
                table_count=0,
                drawings_count=0,
                orientation="portrait",
                width=72.0,
                height=72.0,
                has_asset=False,
                is_blank_like=False,
            )
            for page in range(1, 11)
        ],
        "page_labels": [
            PageLabel(page=page, kind="portrait")
            for page in range(1, 11)
        ],
        "toc_result": TocResult(method="vlm_batch", toc_pages=[1]),
        "toc_hierarchies": _toc(),
    }
    if with_anchor:
        kwargs["skeleton_anchor"] = serialize_skeleton_anchor(_anchor())
        kwargs["skeleton_nodes"] = [serialize_title_node(_node())]
    return PageAnatomyMap(**kwargs)  # type: ignore[arg-type]


def test_profile_toc_anchoring_writes_skeleton_anchor() -> None:
    ctx = _ctx()
    ctx.blackboard.toc_hierarchies = _toc()
    ctx.blackboard.toc_result = TocResult(method="vlm_batch", toc_pages=[1])
    ctx.blackboard.page_full_text_cache = {page: "Ch1" for page in range(1, 11)}

    def fake_anchor_hierarchy(**_kwargs):
        return [_node()], _anchor()

    with patch(
        "app.services.document_agent.calibration.orchestrator.anchor_hierarchy",
        side_effect=fake_anchor_hierarchy,
    ):
        run_toc_anchoring(ctx)

    assert isinstance(ctx.blackboard.skeleton_anchor, dict)
    assert ctx.blackboard.skeleton_anchor["offset"] == 0
    assert ctx.blackboard.skeleton_nodes
    assert ctx.blackboard.skeleton_nodes[0]["title"] == "Ch1"


def test_c4_resolve_does_not_call_calibration() -> None:
    anatomy = _anatomy(with_anchor=True)
    page_texts = {page: "Ch1 body" for page in range(1, 11)}

    def _boom(*_args, **_kwargs):
        raise AssertionError("C4 must not recalibrate")

    with (
        patch(
            "app.services.document_agent.calibration.service.calibrate_offset",
            side_effect=_boom,
        ),
        patch(
            "app.services.document_agent.calibration.orchestrator.anchor_hierarchy",
            side_effect=_boom,
        ),
        patch(
            "app.services.document_agent.calibration.procedure.finalize_calibration_result",
            side_effect=_boom,
        ),
    ):
        skeletons = extract_section_skeletons(
            anatomy=anatomy,
            filename="doc.pdf",
            page_texts=page_texts,
        )

    assert skeletons
    by_title = {item.title: item for item in skeletons}
    assert by_title["TOC"].section_path == "doc.pdf/TOC"
    assert by_title["TOC"].start_page == by_title["TOC"].end_page == 1
    assert by_title["TOC"].evidence["source"] == "toc_node"
    assert by_title["Ch1"].section_path == "doc.pdf/Ch1"
    assert by_title["Ch1"].start_page == 2


def _pending_tocs() -> list[dict[str, object]]:
    return [
        {
            "toc_range": [1, 1],
            "toc_range_unit": "page",
            "toc_with_level": [
                {"heading": "Ch1", "level": 1, "page_number": 2},
            ],
        },
        {
            "toc_range": [20, 21],
            "toc_range_unit": "page",
            "toc_with_level": [
                {"heading": "App", "level": 1, "page_number": 22},
            ],
        },
    ]


def test_profile_classifies_pending_toc_after_finalize() -> None:
    ctx = _ctx(page_count=30)
    ctx.blackboard.toc_hierarchies = _pending_tocs()
    ctx.blackboard.toc_result = TocResult(method="vlm_batch", toc_pages=[1, 20, 21])
    ctx.blackboard.page_full_text_cache = {page: "body" for page in range(1, 31)}
    pending_node = TitleNode(title="App", level=1, printed_page=22, children=[])
    finalize_calls: list[object] = []

    def fake_finalize(**kwargs):
        finalize_calls.append(kwargs["nodes"])
        return [pending_node], _anchor(title="App", page=22), True

    with (
        patch(
            "app.services.document_agent.calibration.orchestrator.anchor_hierarchy",
            return_value=([_node()], _anchor()),
        ),
        patch(
            "app.services.document_agent.calibration.service.calibrate_offset",
            return_value=object(),
        ),
        patch(
            "app.services.document_agent.calibration.procedure.pick_primary_offset",
            return_value=0,
        ),
        patch(
            "app.services.document_agent.calibration.procedure.finalize_calibration_result",
            side_effect=fake_finalize,
        ),
        patch(
            "app.services.document_agent.structure.toc_pairing.check_toc_nesting",
            return_value=NestingAnswer(inside=False),
        ),
    ):
        run_toc_anchoring(ctx)

    records = ctx.blackboard.pending_skeleton_anchors
    assert len(records) == 1
    assert records[0]["relationship"] == "parallel"
    assert finalize_calls
    assert records[0]["nodes"][0]["title"] == "App"


def test_profile_pending_toc_without_printed_pages_still_finalizes() -> None:
    """H7a: all-null printed leaves still run finalize; unresolvable only if no span.

    The parent keeps its page number: a TOC with no numbered entry at all is
    unnumbered and never becomes pending (see the test below).
    """
    ctx = _ctx(page_count=30)
    hierarchies = _pending_tocs()
    hierarchies[1]["toc_with_level"] = [
        {"heading": "App", "level": 1, "page_number": 22},
        {"heading": "App 1", "level": 2},
    ]
    ctx.blackboard.toc_hierarchies = hierarchies
    ctx.blackboard.toc_result = TocResult(method="vlm_batch", toc_pages=[1, 20, 21])
    ctx.blackboard.page_full_text_cache = {page: "body" for page in range(1, 31)}
    finalize_calls: list[object] = []

    def fake_finalize(**kwargs):
        finalize_calls.append(kwargs)
        empty = SkeletonAnchor(
            offset=0,
            offset_status="ok",
            match_overrides={},
            null_page_report=[],
            bulk_count=0,
        )
        return [], empty, True

    with (
        patch(
            "app.services.document_agent.calibration.orchestrator.anchor_hierarchy",
            return_value=([_node()], _anchor()),
        ),
        patch(
            "app.services.document_agent.calibration.service.calibrate_offset",
            return_value=object(),
        ),
        patch(
            "app.services.document_agent.calibration.procedure.pick_primary_offset",
            return_value=0,
        ),
        patch(
            "app.services.document_agent.calibration.procedure.finalize_calibration_result",
            side_effect=fake_finalize,
        ),
        patch(
            "app.services.document_agent.structure.toc_pairing.check_toc_nesting",
            return_value=NestingAnswer(inside=False),
        ),
    ):
        run_toc_anchoring(ctx)

    assert finalize_calls, "H7a: finalize must run even when leaves lack printed pages"
    records = ctx.blackboard.pending_skeleton_anchors
    assert len(records) == 1
    assert records[0]["relationship"] == "unresolvable"
    assert "nodes" not in records[0]
    assert "skeleton_anchor" not in records[0]


def test_profile_unnumbered_toc_is_never_pending_or_calibrated() -> None:
    """An unnumbered TOC is kept for its pages only: no nesting, no calibration."""
    ctx = _ctx(page_count=30)
    hierarchies = _pending_tocs()
    hierarchies[1]["toc_with_level"] = [{"heading": "App", "level": 1}]
    ctx.blackboard.toc_hierarchies = hierarchies
    ctx.blackboard.toc_result = TocResult(method="vlm_batch", toc_pages=[1, 20, 21])
    ctx.blackboard.page_full_text_cache = {page: "body" for page in range(1, 31)}

    with (
        patch(
            "app.services.document_agent.calibration.orchestrator.anchor_hierarchy",
            return_value=([_node()], _anchor()),
        ),
        patch(
            "app.services.document_agent.structure.toc_anchoring.nest_pending_tocs",
        ) as nest,
        patch(
            "app.services.document_agent.calibration.service.calibrate_offset",
        ) as calibrate,
    ):
        run_toc_anchoring(ctx)

    nest.assert_not_called()
    calibrate.assert_not_called()
    assert ctx.blackboard.pending_skeleton_anchors == []
    assert ctx.blackboard.toc_hierarchies == hierarchies


def test_fork_tool_context_isolates_search_view() -> None:
    """H7b: each concurrent title-locate job gets its own page_text_search_view."""
    from app.services.document_agent.manifest import fork_tool_context

    ctx = _ctx(page_count=10)
    ctx.blackboard.page_full_text_cache = {1: "shared"}
    ctx.blackboard.page_text_search_view = {1: "parent-stale"}

    job_a = fork_tool_context(ctx)
    job_b = fork_tool_context(ctx)

    assert job_a.blackboard.page_text_search_view is None
    assert job_b.blackboard.page_text_search_view is None
    # Shared cache by reference; search views independent.
    assert job_a.blackboard.page_full_text_cache is ctx.blackboard.page_full_text_cache
    assert job_b.blackboard.page_full_text_cache is ctx.blackboard.page_full_text_cache

    job_a.blackboard.page_text_search_view = {1: "a-strip"}
    job_b.blackboard.page_text_search_view = {1: "b-strip"}
    assert job_a.blackboard.page_text_search_view == {1: "a-strip"}
    assert job_b.blackboard.page_text_search_view == {1: "b-strip"}
    assert ctx.blackboard.page_text_search_view == {1: "parent-stale"}


def test_c4_uses_persisted_pending_relationship_and_does_not_classify() -> None:
    pending_toc = _pending_tocs()[1]
    anatomy = _anatomy(with_anchor=True)
    anatomy.page_count = 30
    anatomy.page_features = [
        PageFeature(
            page=page,
            raw_text_length=20,
            text_density=0.1,
            image_coverage=0.0,
            image_count=0,
            table_count=0,
            drawings_count=0,
            orientation="portrait",
            width=72.0,
            height=72.0,
            has_asset=False,
            is_blank_like=False,
        )
        for page in range(1, 31)
    ]
    anatomy.page_labels = [
        PageLabel(page=page, kind="portrait")
        for page in range(1, 31)
    ]
    anatomy.toc_hierarchies = _pending_tocs()
    anatomy.pending_skeleton_anchors = [
        {
            "toc": pending_toc,
            "relationship": "parallel",
            "nodes": [
                serialize_title_node(
                    TitleNode(title="App", level=1, printed_page=22, children=[])
                )
            ],
            "skeleton_anchor": serialize_skeleton_anchor(_anchor(title="App", page=22)),
        }
    ]
    page_texts = {page: "Ch1 body" for page in range(1, 31)}
    page_texts[22] = "App"

    skeletons = extract_section_skeletons(
        anatomy=anatomy,
        filename="doc.pdf",
        page_texts=page_texts,
    )

    titles = [skeleton.title for skeleton in skeletons]
    assert "Ch1" in titles
    assert "App" in titles
    app = next(skeleton for skeleton in skeletons if skeleton.title == "App")
    assert app.evidence["page_locate_summary"]["toc_relationship"] == "parallel"


def test_toc_anchoring_requires_page_text_cache() -> None:
    ctx = _ctx()
    ctx.blackboard.toc_hierarchies = _toc()
    ctx.blackboard.toc_result = TocResult(method="vlm_batch", toc_pages=[1])

    try:
        run_toc_anchoring(ctx)
        raise AssertionError("expected missing cache to raise")
    except ValueError as exc:
        assert "page_full_text_cache" in str(exc)


def test_page_memory_and_toc_do_not_extract_page_texts() -> None:
    import inspect

    from app.services.document_agent.structure import toc_anchoring
    from app.services.document_agent.tools import find_toc_anchor_pages, grep_text
    from app.services.page_memory import memory_service, page_renderer, skeleton_extractor

    for module in (
        memory_service,
        page_renderer,
        skeleton_extractor,
        toc_anchoring,
        find_toc_anchor_pages,
        grep_text,
    ):
        assert "read_page_texts(" not in inspect.getsource(module)
