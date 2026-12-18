"""Contract tests for contained TOC graft. Synthetic trees only; no PDF."""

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
    _assign_toc_relationships,
    run_toc_anchoring,
    section_start_pages,
)
from app.services.document_agent.structure.toc_pairing import (
    PairedTocMatch,
    NestingAnswer,
    check_paired_toc,
    proximity_allows_pair_check,
    sample_head_tail_pages,
)
from app.services.document_agent.structure.toc_graft import graft_contained_toc
from app.services.document_agent.structure.toc_nesting import PendingTocNesting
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


def _graft(
    *,
    primary: list[TitleNode],
    primary_pages: dict[tuple[str, ...], int],
    contained: list[TitleNode],
    contained_pages: dict[tuple[str, ...], int],
    page_count: int = 50,
) -> object:
    return graft_contained_toc(
        primary_nodes=primary,
        primary_overrides=_overrides(primary_pages),
        contained_nodes=contained,
        contained_overrides=_overrides(contained_pages),
        page_count=page_count,
        section_start_pages=list(range(1, page_count + 1)),
    )


def _node_at(nodes: list[TitleNode], path: tuple[str, ...]) -> TitleNode | None:
    current = nodes
    found: TitleNode | None = None
    for title in path:
        found = next((node for node in current if node.title == title), None)
        if found is None:
            return None
        current = list(found.children)
    return found


def test_skip_outside_parent_coverage_records_event_without_orphan_override() -> None:
    result = _graft(
        primary=[
            TitleNode(
                title="第一章",
                level=1,
                printed_page=10,
                children=[TitleNode(title="1.1", level=2, printed_page=12)],
            ),
            TitleNode(title="第二章", level=1, printed_page=30),
        ],
        primary_pages={("第一章",): 10, ("第一章", "1.1"): 12, ("第二章",): 30},
        contained=[
            TitleNode(
                title="第一章",
                level=1,
                printed_page=10,
                children=[TitleNode(title="stray", level=2, printed_page=35)],
            )
        ],
        contained_pages={("第一章",): 10, ("第一章", "stray"): 35},
    )

    assert [child.title for child in result.nodes[0].children] == ["1.1"]
    assert ("第一章", "stray") not in result.match_overrides
    skip = next(event for event in result.events if event["action"] == "skip")
    assert skip["reason"] == "outside_parent_coverage"
    assert skip["contained_path"] == ("第一章", "stray")
    assert skip["parent_path"] == ("第一章",)


def test_contained_child_on_boundary_page_goes_to_section_opening_there() -> None:
    result = _graft(
        primary=[
            TitleNode(
                title="Appendices",
                level=1,
                printed_page=300,
                children=[
                    TitleNode(title="E", level=2, printed_page=300),
                    TitleNode(title="F", level=2, printed_page=361),
                ],
            )
        ],
        primary_pages={
            ("Appendices",): 300,
            ("Appendices", "E"): 300,
            ("Appendices", "F"): 361,
        },
        contained=[
            TitleNode(title="Part A", level=1, printed_page=361),
            TitleNode(title="Part B", level=1, printed_page=370),
        ],
        contained_pages={("Part A",): 361, ("Part B",): 370},
        page_count=450,
    )

    appendices = result.nodes[0]
    e_node, f_node = appendices.children
    assert e_node.children == []
    assert [child.title for child in f_node.children] == ["Part A", "Part B"]


def test_dedup_keeps_primary_title_and_hangs_child() -> None:
    result = _graft(
        primary=[TitleNode(title="第一章", level=1, printed_page=10)],
        primary_pages={("第一章",): 10},
        contained=[
            TitleNode(
                title="第一章",
                level=1,
                printed_page=10,
                children=[TitleNode(title="1.2", level=2, printed_page=12)],
            )
        ],
        contained_pages={("第一章",): 10, ("第一章", "1.2"): 12},
    )

    assert [node.title for node in result.nodes] == ["第一章"]
    child = _node_at(result.nodes, ("第一章", "1.2"))
    assert child is not None
    assert child.level == 2
    assert result.match_overrides[("第一章",)].page == 10
    assert result.match_overrides[("第一章", "1.2")].page == 12
    dedup = next(event for event in result.events if event["action"] == "dedup")
    assert dedup["title_equal"] is True


def test_dedup_ignores_title_and_keeps_primary_override() -> None:
    primary_match = _match("第一章", 10)
    result = graft_contained_toc(
        primary_nodes=[TitleNode(title="第一章", level=1, printed_page=10)],
        primary_overrides={("第一章",): primary_match},
        contained_nodes=[
            TitleNode(
                title="Chapter 1",
                level=1,
                printed_page=10,
                children=[TitleNode(title="1.2", level=2, printed_page=12)],
            )
        ],
        contained_overrides=_overrides({("Chapter 1",): 10, ("Chapter 1", "1.2"): 12}),
        page_count=50,
        section_start_pages=list(range(1, 51)),
    )

    assert [node.title for node in result.nodes] == ["第一章"]
    assert _node_at(result.nodes, ("第一章", "1.2")) is not None
    assert result.match_overrides[("第一章",)] is primary_match
    assert ("Chapter 1",) not in result.match_overrides
    dedup = next(event for event in result.events if event["action"] == "dedup")
    assert dedup["title_equal"] is False


def test_attach_new_child_rebases_level() -> None:
    result = _graft(
        primary=[TitleNode(title="第一章", level=1, printed_page=10)],
        primary_pages={("第一章",): 10},
        contained=[TitleNode(title="1.2", level=1, printed_page=12)],
        contained_pages={("1.2",): 12},
    )

    child = _node_at(result.nodes, ("第一章", "1.2"))
    assert child is not None
    assert child.level == 2
    assert result.match_overrides[("第一章", "1.2")].page == 12
    assert any(event["action"] == "attach" for event in result.events)


def test_same_page_distinct_siblings_keep_the_original_graft_order() -> None:
    result = _graft(
        primary=[TitleNode(title="First", level=1), TitleNode(title="Second", level=1)],
        primary_pages={("First",): 3, ("Second",): 3},
        contained=[TitleNode(title="Other", level=1)],
        contained_pages={("Other",): 3},
    )
    assert result.events[0]["action"] == "dedup"
    assert result.events[0]["primary_path"] == ("First",)


def test_same_start_parent_and_child_do_not_collapse() -> None:
    result = _graft(
        primary=[TitleNode(title="1.1", level=1, printed_page=10)],
        primary_pages={("1.1",): 10},
        contained=[
            TitleNode(
                title="1.1",
                level=1,
                printed_page=10,
                children=[TitleNode(title="1.1.1", level=2, printed_page=10)],
            )
        ],
        contained_pages={("1.1",): 10, ("1.1", "1.1.1"): 10},
    )

    parent = _node_at(result.nodes, ("1.1",))
    child = _node_at(result.nodes, ("1.1", "1.1.1"))
    assert parent is not None
    assert child is not None
    assert parent.title == "1.1"
    assert child.title == "1.1.1"
    assert [node.title for node in result.nodes] == ["1.1"]


def test_two_contained_tocs_graft_in_order() -> None:
    first = _graft(
        primary=[TitleNode(title="第一章", level=1, printed_page=10)],
        primary_pages={("第一章",): 10},
        contained=[
            TitleNode(
                title="第一章",
                level=1,
                printed_page=10,
                children=[TitleNode(title="1.2", level=2, printed_page=12)],
            )
        ],
        contained_pages={("第一章",): 10, ("第一章", "1.2"): 12},
    )
    second = graft_contained_toc(
        primary_nodes=first.nodes,
        primary_overrides=first.match_overrides,
        contained_nodes=[
            TitleNode(
                title="第一章",
                level=1,
                printed_page=10,
                children=[TitleNode(title="1.3", level=2, printed_page=20)],
            )
        ],
        contained_overrides=_overrides({("第一章",): 10, ("第一章", "1.3"): 20}),
        page_count=50,
        section_start_pages=list(range(1, 51)),
    )

    titles = [child.title for child in second.nodes[0].children]
    assert titles == ["1.2", "1.3"]


def test_sample_head_tail_pages_uses_first_and_last_two() -> None:
    assert sample_head_tail_pages([1, 2, 3, 4, 5, 6]) == [1, 2, 5, 6]
    assert sample_head_tail_pages([7, 8, 11, 12]) == [7, 8, 11, 12]
    assert sample_head_tail_pages([1, 2, 3]) == [1, 2, 3]


def test_proximity_gate_requires_gap_smaller_than_first_toc() -> None:
    toc_a = {"toc_range": [1, 6], "toc_range_unit": "page"}
    toc_b = {"toc_range": [7, 12], "toc_range_unit": "page"}
    far = {"toc_range": [20, 21], "toc_range_unit": "page"}
    assert proximity_allows_pair_check(toc_a, toc_b) is True
    assert proximity_allows_pair_check(toc_a, far) is False


def test_check_paired_toc_skips_vlm_when_gate_fails(monkeypatch) -> None:
    called = {"vlm": False}

    def _fail_vlm(**kwargs):
        called["vlm"] = True
        raise AssertionError("VLM should not run when proximity gate fails")

    monkeypatch.setattr(
        "app.services.document_agent.structure.toc_pairing._vlm_pair_check",
        _fail_vlm,
    )
    match = check_paired_toc(
        {"toc_range": [1, 1], "toc_range_unit": "page"},
        {"toc_range": [20, 21], "toc_range_unit": "page"},
        ctx=_ctx(page_count=30),
        model="fake-vlm",
    )
    assert match.is_paired is False
    assert called["vlm"] is False


def test_check_paired_toc_vlm_marks_bilingual_pair(
    tmp_path,
    monkeypatch,
) -> None:
    toc_dir = tmp_path / "toc_pages"
    toc_dir.mkdir()
    for page in (1, 2, 5, 6, 7, 8, 11, 12):
        (toc_dir / f"toc_a1_p{page}.png").write_bytes(b"png")
    ctx = _ctx(page_count=20)
    ctx.output_dir = str(tmp_path)

    class _Client:
        def chat_completion_with_usage(self, **kwargs):
            assert kwargs["usage_task"] == "document_agent.toc_pair_check"
            assert kwargs["temperature"] == 0.0
            return (
                '{"is_paired": true, "pattern": "bilingual_mirror", '
                '"reason": "same sections"}',
                {},
            )

    monkeypatch.setattr(
        "shared.services.ai.llm_overrides.get_vision_client",
        lambda requested_model=None: (_Client(), "fake-vlm"),
    )
    match = check_paired_toc(
        {"toc_range": [1, 6], "toc_range_unit": "page"},
        {"toc_range": [7, 12], "toc_range_unit": "page"},
        ctx=ctx,
        model="fake-vlm",
    )
    assert match.is_paired is True
    assert match.pattern == "bilingual_mirror"


def test_find_tightest_host_prefers_smaller_span() -> None:
    from app.services.document_agent.structure.toc_anchoring import (
        find_tightest_containing_host,
    )

    assert (
        find_tightest_containing_host(
            (32, 40),
            [("wide", (10, 70)), ("tight", (30, 45))],
        )
        == "tight"
    )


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


def test_profile_grafts_contained_and_keeps_original_pending() -> None:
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
            "toc_range": [20, 21],
            "toc_range_unit": "page",
            "toc_with_level": [
                {"heading": "第一章", "level": 1, "page_number": 10},
                {"heading": "1.2", "level": 2, "page_number": 12},
            ],
        },
    ]
    ctx.blackboard.toc_result = TocResult(method="vlm_batch", toc_pages=[1, 20, 21])
    ctx.blackboard.page_full_text_cache = {page: "body" for page in range(1, 51)}
    primary = [
        TitleNode(title="第一章", level=1, printed_page=10),
        TitleNode(title="第二章", level=1, printed_page=30),
    ]
    contained = TitleNode(
        title="第一章",
        level=1,
        printed_page=10,
        children=[TitleNode(title="1.2", level=2, printed_page=12)],
    )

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
            return_value=NestingAnswer(inside=True),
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
                [contained],
                _anchor({("第一章",): 10, ("第一章", "1.2"): 12}),
                True,
            ),
        ),
    ):
        run_toc_anchoring(ctx)

    assert ctx.blackboard.skeleton_nodes[0]["title"] == "第一章"
    assert ctx.blackboard.skeleton_nodes[0]["children"][0]["title"] == "1.2"
    record = ctx.blackboard.pending_skeleton_anchors[0]
    assert record["relationship"] == "contained"
    assert record["host"] == "root"
    assert record["grafted"] is True
    assert record["nodes"][0]["title"] == "第一章"
    assert "第一章 / 1.2" in ctx.blackboard.skeleton_anchor["match_overrides"]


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
            "app.services.document_agent.structure.toc_pairing.check_paired_toc",
            return_value=PairedTocMatch(
                is_paired=True,
                pattern="bilingual_mirror",
                reason="same sections",
            ),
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
    assert record["paired_pattern"] == "bilingual_mirror"
    assert "nodes" not in record
    assert ctx.blackboard.toc_hierarchies[1]["paired_with_range"] == [1, 6]


def test_assign_equal_span_is_paired_not_parallel() -> None:
    root = _anchor({("总则",): 13, ("附录",): 154})
    pending_toc = {
        "toc_range": [7, 12],
        "toc_range_unit": "page",
        "toc_with_level": [
            {"heading": "General provisions", "level": 1, "page_number": 13}
        ],
    }
    record = {
        "toc": pending_toc,
        "nodes": [serialize_title_node(TitleNode(title="General", level=1, printed_page=13))],
        "skeleton_anchor": serialize_skeleton_anchor(
            _anchor({("General provisions",): 13, ("Appendix",): 154})
        ),
    }
    _assign_toc_relationships(
        nesting=PendingTocNesting(parents={0: "root"}),
        pending=[pending_toc],
        root_anchor=root,
        pending_records=[record],
        root_toc={"toc_range": [1, 6], "toc_range_unit": "page"},
    )
    assert record["relationship"] == "paired"
    assert record["host"] == "root"
    assert record["paired_with_range"] == [1, 6]
    assert pending_toc["paired_with_range"] == [1, 6]


def test_assign_equal_span_between_two_pendings_keeps_earlier_parallel() -> None:
    root = _anchor({("Vol1",): 10, ("Vol1 End",): 40})
    toc_a = {"toc_range": [41, 42], "toc_range_unit": "page"}
    toc_b = {"toc_range": [43, 44], "toc_range_unit": "page"}
    rec_a = {
        "toc": toc_a,
        "nodes": [serialize_title_node(TitleNode(title="第二卷", level=1, printed_page=50))],
        "skeleton_anchor": serialize_skeleton_anchor(
            _anchor({("第二卷",): 50, ("终章",): 80})
        ),
    }
    rec_b = {
        "toc": toc_b,
        "nodes": [serialize_title_node(TitleNode(title="Volume 2", level=1, printed_page=50))],
        "skeleton_anchor": serialize_skeleton_anchor(
            _anchor({("Volume 2",): 50, ("Finale",): 80})
        ),
    }
    _assign_toc_relationships(
        nesting=PendingTocNesting(parents={0: None, 1: None}),
        pending=[toc_a, toc_b],
        root_anchor=root,
        pending_records=[rec_a, rec_b],
        root_toc={"toc_range": [1, 2], "toc_range_unit": "page"},
    )
    assert rec_a["relationship"] == "parallel"
    assert "host" not in rec_a
    assert rec_b["relationship"] == "paired"
    assert rec_b["host"] == 0
    assert rec_b["paired_with_range"] == [41, 42]
    assert toc_b["paired_with_range"] == [41, 42]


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
        record["graft"] = []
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


def test_graft_occurrences_keep_both_anchors_when_secondary_reuses_a_child_title() -> None:
    primary = TitleNode(
        title="Appendix", level=1, children=[TitleNode(title="Notes", level=2)]
    )
    contained = TitleNode(
        title="Appendix", level=1, children=[TitleNode(title="Notes", level=2)]
    )
    result = graft_contained_toc(
        primary_nodes=[primary],
        primary_overrides=_overrides({("Appendix",): 2, ("Appendix", "Notes"): 3}),
        contained_nodes=[contained],
        contained_overrides=_overrides({("Appendix",): 2, ("Appendix", "Notes"): 7}),
        page_count=10, section_start_pages=list(range(1, 11)),
    )
    assert [result.match_overrides[("Appendix", node.path_segment)].page
            for node in result.nodes[0].children] == [3, 7]
