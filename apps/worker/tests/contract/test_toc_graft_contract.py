"""Contract tests for placing later TOCs in the title tree. Synthetic trees only; no PDF."""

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
from app.services.document_agent.structure.toc_anchoring import (
    run_toc_anchoring,
    section_start_pages,
)
from app.services.document_agent.structure.toc_pairing import (
    NestingAnswer,
)
from app.services.document_agent.structure.toc_graft import TocPlacement
from app.services.page_memory.skeleton_extractor import extract_section_skeletons


def _match(title: str, page: int) -> TitleMatch:
    return TitleMatch(
        page=page,
        source="anchored",
        matched_line=title,
        candidates=[page],
        evidence={},
    )


def _overrides(pages: dict[tuple[str, ...], int]) -> dict[tuple[str, ...], TitleMatch]:
    return {path: _match(path[-1], page) for path, page in pages.items()}


def _host_forest() -> list[TitleNode]:
    return [
        TitleNode(title="Part 1", level=1),
        TitleNode(title="Appendices", level=1, children=[TitleNode(title="C", level=2)]),
    ]


def test_mount_hangs_a_toc_under_the_named_entry_and_rebases_its_levels() -> None:
    placement = TocPlacement({"root": _host_forest()})

    placed = placement.mount(
        0,
        host="root",
        host_path=("Appendices", "C"),
        nodes=[
            TitleNode(title="C.1", level=1, children=[TitleNode(title="C.1.a", level=2)]),
            TitleNode(title="C.2", level=2),
        ],
    )

    assert placed == ("root", ("Appendices", "C"))
    host = placement.forests["root"][1].children[0]
    assert [(node.title, node.level) for node in host.children] == [("C.1", 3), ("C.2", 3)]
    assert host.children[0].children[0].level == 4


def test_mount_puts_a_sub_toc_inside_the_forest_that_holds_its_host() -> None:
    placement = TocPlacement({"root": _host_forest(), 0: [TitleNode(title="Annex", level=1)]})
    placement.mount(1, host="root", host_path=("Appendices", "C"), nodes=[TitleNode(title="C.1", level=1)])

    # TOC 2 names an entry of TOC 1's own tree; TOC 1 hangs in the primary forest.
    assert placement.mount(2, host=1, host_path=("C.1",), nodes=[TitleNode(title="C.1.a", level=1)]) == (
        "root",
        ("Appendices", "C", "C.1"),
    )
    # TOC 3 names an entry of the document-level TOC 0.
    assert placement.mount(3, host=0, host_path=("Annex",), nodes=[TitleNode(title="A.1", level=1)]) == (
        0,
        ("Annex",),
    )
    assert placement.forests[0][0].children[0].title == "A.1"


def test_mount_refuses_a_missing_or_taken_entry_or_a_host_in_no_forest() -> None:
    forest = _host_forest()
    placement = TocPlacement({"root": forest})
    nodes = [TitleNode(title="X", level=1)]

    assert placement.mount(0, host="root", host_path=("Appendices", "D"), nodes=nodes) is None
    assert placement.mount(0, host="root", host_path=("Appendices",), nodes=nodes) is None
    assert placement.mount(0, host=7, host_path=("Appendices", "C"), nodes=nodes) is None
    assert placement.mount(0, host=None, host_path=("Appendices", "C"), nodes=nodes) is None
    assert placement.forests == {"root": forest}
    assert placement.mounted_at == {}

    # The first TOC takes the entry; a second one naming it is refused.
    assert placement.mount(0, host="root", host_path=("Part 1",), nodes=nodes) is not None
    assert placement.mount(1, host="root", host_path=("Part 1",), nodes=nodes) is None


def _ctx(*, page_count: int) -> ToolContext:
    return ToolContext(
        pdf_path="/tmp/doc.pdf",
        job_id="job-graft",
        blackboard=ProfileBlackboard(page_count=page_count),
        trace=None,
        settings={},
    )


def _anchor(pages: dict[tuple[str, ...], int]) -> SkeletonAnchor:
    return SkeletonAnchor(
        offset=0,
        offset_status="ok",
        match_overrides=_overrides(pages),
        null_page_report=[],
        bulk_count=len(pages),
        pruned_count=0,
        locate_method="offset_guided_bulk",
    )


def test_parallel_pending_is_not_grafted() -> None:
    ctx = _ctx(page_count=30)
    ctx.blackboard.toc_hierarchies = [
        {
            "toc_range": [1, 1],
            "toc_range_unit": "page",
            "toc_with_level": [{"heading": "Ch1", "level": 1, "page_number": 2}],
        },
        {
            "toc_range": [20, 21],
            "toc_range_unit": "page",
            "toc_with_level": [{"heading": "App", "level": 1, "page_number": 22}],
        },
    ]
    ctx.blackboard.toc_result = TocResult(method="vlm_batch", toc_pages=[1, 20, 21])
    ctx.blackboard.page_full_text_cache = {page: "body" for page in range(1, 31)}
    primary = TitleNode(title="Ch1", level=1, printed_page=2)
    pending = TitleNode(title="App", level=1, printed_page=22)
    captured: dict[str, object] = {}

    def fake_anchor_hierarchy(**kwargs):
        captured["body_pages"] = kwargs["body_pages"]
        return [primary], _anchor({("Ch1",): 2})

    with (
        patch(
            "app.services.document_agent.calibration.orchestrator.anchor_hierarchy",
            side_effect=fake_anchor_hierarchy,
        ),
        patch(
            "app.services.document_agent.structure.toc_pairing.check_toc_nesting",
            return_value=NestingAnswer(inside=False),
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
            return_value=([pending], _anchor({("App",): 22}), True),
        ),
    ):
        run_toc_anchoring(ctx)

    assert 22 in captured["body_pages"]
    assert [node["title"] for node in ctx.blackboard.skeleton_nodes] == ["Ch1"]
    record = ctx.blackboard.pending_skeleton_anchors[0]
    assert record["relationship"] == "parallel"
    assert "grafted" not in record


def test_profile_hangs_contained_under_the_named_entry() -> None:
    ctx = _ctx(page_count=50)
    ctx.blackboard.toc_hierarchies = [
        {
            "toc_range": [1, 1],
            "toc_range_unit": "page",
            "toc_with_level": [
                {"heading": "第一章", "level": 1, "page_number": 10},
                {"heading": "第二章", "level": 1, "page_number": 30},
            ],
        },
        {
            "toc_range": [9, 9],
            "toc_range_unit": "page",
            "toc_with_level": [
                {"heading": "1.1", "level": 1, "page_number": 11},
                {"heading": "1.2", "level": 1, "page_number": 12},
            ],
        },
    ]
    ctx.blackboard.toc_result = TocResult(method="vlm_batch", toc_pages=[1, 9])
    ctx.blackboard.page_full_text_cache = {page: "body" for page in range(1, 51)}
    primary = [
        TitleNode(title="第一章", level=1, printed_page=10),
        TitleNode(title="第二章", level=1, printed_page=30),
    ]
    contained = [
        TitleNode(title="1.1", level=1, printed_page=11),
        TitleNode(title="1.2", level=1, printed_page=12),
    ]

    with (
        patch(
            "app.services.document_agent.calibration.orchestrator.anchor_hierarchy",
            return_value=(
                primary,
                _anchor({("第一章",): 10, ("第二章",): 30}),
            ),
        ),
        patch(
            "app.services.document_agent.structure.toc_pairing.check_toc_nesting",
            return_value=NestingAnswer(inside=True, host_path=("第一章",)),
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
            return_value=(
                contained,
                _anchor({("1.1",): 11, ("1.2",): 12}),
                True,
            ),
        ),
    ):
        run_toc_anchoring(ctx)

    host = ctx.blackboard.skeleton_nodes[0]
    assert host["title"] == "第一章"
    assert [(child["title"], child["level"]) for child in host["children"]] == [("1.1", 2), ("1.2", 2)]
    assert ctx.blackboard.skeleton_nodes[1]["children"] == []
    record = ctx.blackboard.pending_skeleton_anchors[0]
    assert record["relationship"] == "contained"
    assert record["host"] == "root"
    assert record["mount_path"] == ["第一章"]
    assert record["grafted"] is True
    assert "第一章 / 1.2" in ctx.blackboard.skeleton_anchor["match_overrides"]


def test_profile_leaves_out_a_toc_with_no_answer() -> None:
    ctx = _ctx(page_count=50)
    ctx.blackboard.toc_hierarchies = [
        {
            "toc_range": [1, 1],
            "toc_range_unit": "page",
            "toc_with_level": [{"heading": "第一章", "level": 1, "page_number": 10}],
        },
        {
            "toc_range": [9, 9],
            "toc_range_unit": "page",
            "toc_with_level": [{"heading": "1.1", "level": 1, "page_number": 11}],
        },
    ]
    ctx.blackboard.toc_result = TocResult(method="vlm_batch", toc_pages=[1, 9])
    ctx.blackboard.page_full_text_cache = {page: "body" for page in range(1, 51)}
    primary = [TitleNode(title="第一章", level=1, printed_page=10)]

    with (
        patch(
            "app.services.document_agent.calibration.orchestrator.anchor_hierarchy",
            return_value=(primary, _anchor({("第一章",): 10})),
        ),
        patch(
            "app.services.document_agent.structure.toc_pairing.check_toc_nesting",
            return_value=NestingAnswer(inside=None),
        ),
        patch(
            "app.services.document_agent.calibration.service.calibrate_offset",
            side_effect=AssertionError("a TOC that was left out is not calibrated"),
        ),
    ):
        run_toc_anchoring(ctx)

    assert [node["title"] for node in ctx.blackboard.skeleton_nodes] == ["第一章"]
    assert ctx.blackboard.skeleton_nodes[0]["children"] == []
    assert ctx.blackboard.pending_skeleton_anchors == []


def test_run_toc_anchoring_skips_calibration_for_paired_toc() -> None:
    ctx = _ctx(page_count=30)
    ctx.blackboard.toc_hierarchies = [
        {
            "toc_range": [1, 6],
            "toc_range_unit": "page",
            "toc_with_level": [{"heading": "总则", "level": 1, "page_number": 13}],
        },
        {
            "toc_range": [7, 12],
            "toc_range_unit": "page",
            "toc_with_level": [
                {"heading": "General provisions", "level": 1, "page_number": 13}
            ],
        },
    ]
    ctx.blackboard.toc_result = TocResult(
        method="vlm_batch",
        toc_pages=[1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12],
    )
    ctx.blackboard.page_full_text_cache = {page: "body" for page in range(1, 31)}
    primary = TitleNode(title="总则", level=1, printed_page=13)
    calibrate_calls: list[object] = []

    def _fake_calibrate_offset(**kwargs):
        calibrate_calls.append(kwargs)
        return object()

    with (
        patch(
            "app.services.document_agent.calibration.orchestrator.anchor_hierarchy",
            return_value=([primary], _anchor({("总则",): 13})),
        ),
        patch(
            "app.services.document_agent.structure.toc_pairing.check_toc_nesting",
            return_value=NestingAnswer(inside=False, is_copy=True, reason="same sections"),
        ),
        patch(
            "app.services.document_agent.calibration.service.calibrate_offset",
            side_effect=_fake_calibrate_offset,
        ),
    ):
        run_toc_anchoring(ctx)

    assert calibrate_calls == []
    record = ctx.blackboard.pending_skeleton_anchors[0]
    assert record["relationship"] == "paired"
    assert record["host"] == "root"
    assert record["paired_with_range"] == [1, 6]
    assert record["paired_reason"] == "same sections"
    assert "nodes" not in record
    assert ctx.blackboard.toc_hierarchies[1]["paired_with_range"] == [1, 6]


def _feature(page: int) -> PageFeature:
    return PageFeature(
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


def _anatomy(
    *,
    page_count: int,
    nodes: list[TitleNode],
    overrides: dict[tuple[str, ...], int],
    hierarchies: list[dict[str, object]],
    pending_records: list[dict[str, object]],
    toc_pages: list[int],
) -> PageAnatomyMap:
    return PageAnatomyMap(
        job_id="job-graft",
        file_path="/tmp/doc.pdf",
        page_count=page_count,
        page_features=[_feature(page) for page in range(1, page_count + 1)],
        page_labels=[
            PageLabel(page=page, kind="portrait")
            for page in range(1, page_count + 1)
        ],
        toc_result=TocResult(method="vlm_batch", toc_pages=toc_pages),
        toc_hierarchies=hierarchies,
        skeleton_anchor=serialize_skeleton_anchor(_anchor(overrides)),
        skeleton_nodes=[serialize_title_node(node) for node in nodes],
        pending_skeleton_anchors=pending_records,
    )


def _pending_record(
    *,
    toc: dict[str, object],
    relationship: str,
    nodes: list[TitleNode],
    overrides: dict[tuple[str, ...], int],
    grafted: bool = False,
) -> dict[str, object]:
    record: dict[str, object] = {
        "toc": toc,
        "relationship": relationship,
        "nodes": [serialize_title_node(node) for node in nodes],
        "skeleton_anchor": serialize_skeleton_anchor(_anchor(overrides)),
    }
    if grafted:
        record["grafted"] = True
    return record


def test_section_start_pages_keep_only_last_page_of_each_toc() -> None:
    pages = section_start_pages([1, 2, 200, 201, 230], 240)

    assert 1 not in pages
    assert 200 not in pages
    assert {2, 201, 230} <= set(pages)
    assert 3 in pages


def _skeletons_with_ch2_at(page: int) -> list[object]:
    anatomy = _anatomy(
        page_count=250,
        nodes=[
            TitleNode(title="Ch1", level=1, printed_page=3),
            TitleNode(title="Ch2", level=1, printed_page=page),
            TitleNode(title="Ch3", level=1, printed_page=230),
        ],
        overrides={("Ch1",): 3, ("Ch2",): page, ("Ch3",): 230},
        hierarchies=[
            {
                "toc_range": [1, 2],
                "toc_range_unit": "page",
                "toc_with_level": [
                    {"heading": "Ch1", "level": 1, "page_number": 3},
                    {"heading": "Ch2", "level": 1, "page_number": page},
                    {"heading": "Ch3", "level": 1, "page_number": 230},
                ],
            },
        ],
        pending_records=[],
        toc_pages=[1, 2, 200, 201],
    )
    return extract_section_skeletons(
        anatomy=anatomy,
        filename="doc.pdf",
        page_texts={page: "body" for page in range(1, 251)},
    )


def test_page_section_may_start_on_last_toc_page() -> None:
    ch2 = next(item for item in _skeletons_with_ch2_at(201) if item.title == "Ch2")

    assert ch2.start_page == 201


def test_page_section_never_starts_on_inner_toc_page() -> None:
    ch2 = next(item for item in _skeletons_with_ch2_at(200) if item.title == "Ch2")

    assert ch2.start_page != 200


def test_page_contained_does_not_cut_primary_window() -> None:
    pending_toc = {
        "toc_range": [200, 201],
        "toc_range_unit": "page",
        "toc_with_level": [{"heading": "Inner", "level": 1, "page_number": 210}],
    }
    anatomy = _anatomy(
        page_count=250,
        nodes=[
            TitleNode(title="Ch1", level=1, printed_page=3),
            TitleNode(title="Ch2", level=1, printed_page=120),
        ],
        overrides={("Ch1",): 3, ("Ch2",): 120},
        hierarchies=[
            {
                "toc_range": [1, 2],
                "toc_range_unit": "page",
                "toc_with_level": [
                    {"heading": "Ch1", "level": 1, "page_number": 3},
                    {"heading": "Ch2", "level": 1, "page_number": 120},
                ],
            },
            pending_toc,
        ],
        pending_records=[
            _pending_record(
                toc=pending_toc,
                relationship="contained",
                nodes=[TitleNode(title="Inner", level=1, printed_page=210)],
                overrides={("Inner",): 210},
                grafted=True,
            )
        ],
        toc_pages=[1, 2, 200, 201],
    )
    page_texts = {page: "body" for page in range(1, 251)}
    skeletons = extract_section_skeletons(
        anatomy=anatomy,
        filename="doc.pdf",
        page_texts=page_texts,
    )
    ch2 = next(item for item in skeletons if item.title == "Ch2")
    assert ch2.end_page > 201
    assert all(item.title != "Inner" for item in skeletons)


def test_page_parallel_still_cuts_primary_window() -> None:
    pending_toc = {
        "toc_range": [200, 201],
        "toc_range_unit": "page",
        "toc_with_level": [{"heading": "App", "level": 1, "page_number": 210}],
    }
    anatomy = _anatomy(
        page_count=250,
        nodes=[
            TitleNode(title="Ch1", level=1, printed_page=3),
            TitleNode(title="Ch2", level=1, printed_page=120),
        ],
        overrides={("Ch1",): 3, ("Ch2",): 120},
        hierarchies=[
            {
                "toc_range": [1, 2],
                "toc_range_unit": "page",
                "toc_with_level": [
                    {"heading": "Ch1", "level": 1, "page_number": 3},
                    {"heading": "Ch2", "level": 1, "page_number": 120},
                ],
            },
            pending_toc,
        ],
        pending_records=[
            _pending_record(
                toc=pending_toc,
                relationship="parallel",
                nodes=[TitleNode(title="App", level=1, printed_page=210)],
                overrides={("App",): 210},
            )
        ],
        toc_pages=[1, 2, 200, 201],
    )
    page_texts = {page: "body" for page in range(1, 251)}
    page_texts[210] = "App"
    skeletons = extract_section_skeletons(
        anatomy=anatomy,
        filename="doc.pdf",
        page_texts=page_texts,
    )
    ch2 = next(item for item in skeletons if item.title == "Ch2")
    assert ch2.end_page == 209
    assert any(item.title == "App" for item in skeletons)


def test_page_grafted_contained_is_not_flattened() -> None:
    pending_toc = {
        "toc_range": [20, 21],
        "toc_range_unit": "page",
        "toc_with_level": [
            {"heading": "第一章", "level": 1, "page_number": 10},
            {"heading": "1.2", "level": 2, "page_number": 12},
        ],
    }
    anatomy = _anatomy(
        page_count=50,
        nodes=[
            TitleNode(
                title="第一章",
                level=1,
                printed_page=10,
                children=[TitleNode(title="1.2", level=2, printed_page=12)],
            )
        ],
        overrides={("第一章",): 10, ("第一章", "1.2"): 12},
        hierarchies=[
            {
                "toc_range": [1, 1],
                "toc_range_unit": "page",
                "toc_with_level": [
                    {"heading": "第一章", "level": 1, "page_number": 10}
                ],
            },
            pending_toc,
        ],
        pending_records=[
            _pending_record(
                toc=pending_toc,
                relationship="contained",
                nodes=[
                    TitleNode(
                        title="第一章",
                        level=1,
                        printed_page=10,
                        children=[TitleNode(title="1.2", level=2, printed_page=12)],
                    )
                ],
                overrides={("第一章",): 10, ("第一章", "1.2"): 12},
                grafted=True,
            )
        ],
        toc_pages=[1, 20, 21],
    )
    page_texts = {page: "body" for page in range(1, 51)}
    skeletons = extract_section_skeletons(
        anatomy=anatomy,
        filename="doc.pdf",
        page_texts=page_texts,
    )
    titled = [item for item in skeletons if item.title == "1.2"]
    assert len(titled) == 1
    assert "第一章" in titled[0].section_path
