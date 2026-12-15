from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("TMP_PATH", "/tmp/knowhere-test")
os.environ.setdefault("S3_BUCKET_NAME", "test-uploads")
os.environ.setdefault("S3_ACCESS_KEY_ID", "test")
os.environ.setdefault("S3_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("S3_TEMP_PATH", "/tmp")

from app.services.document_agent import coordinator as coordinator_module
from app.services.document_agent import pdf_text, visual
from app.services.document_agent.coordinator import ProfileCoordinator
from app.services.document_agent.trace import ParseRunRecorder
from app.services.document_agent.manifest import (
    VISUAL_PAGE_QUERY_SETTING,
    DocumentProfile,
    PageAnatomyMap,
    PageFeature,
    PageLabel,
    TocEvidence as AgentTocEvidence,
    TocResult,
    ToolResult,
)
from app.services.document_agent.tools import find_toc_anchor_pages as toc_anchor_tool
from app.services.document_agent.tools import probe_page_features as page_probe
from app.services.document_parser.formats.pdf import pymupdf_subprocess
from app.services.document_parser.profiling import doc_profiler
from app.services.document_parser.profiling.doc_profiler import profile_document
from app.services.document_parser.profiling.profile_model import (
    ParserDocumentProfile,
)
from app.services.document_parser.profiling.taxonomy import PdfRoutingCategory


def _page_feature(page: int = 1) -> PageFeature:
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


def _seed_preprobed_pages(
    coordinator: ProfileCoordinator,
    *,
    page_count: int,
    pages: list[int] | None = None,
) -> None:
    """Seed text-bootstrap state for coordinator tests without a real PDF.

    Marks assets as already probed so `_ensure_asset_probe` does not spawn a
    PyMuPDF child against a missing fixture path.
    """
    probed_pages = pages or list(range(1, page_count + 1))
    coordinator.blackboard.page_count = page_count
    coordinator.blackboard.page_features = [_page_feature(page) for page in probed_pages]
    coordinator.blackboard.page_labels = [
        PageLabel(page=page, kind="portrait") for page in probed_pages
    ]
    coordinator.blackboard.doc_stats = {"page_count": page_count}
    coordinator.blackboard.global_signals["page_kind_counts"] = {
        "portrait": page_count
    }
    coordinator.blackboard.global_signals["assets_probed"] = True


@pytest.mark.parametrize("fail_second_batch", [False, True])
def test_asset_probe_applies_one_budget_and_publishes_complete_results(
    monkeypatch: pytest.MonkeyPatch, fail_second_batch: bool
) -> None:
    coordinator = ProfileCoordinator(pdf_path="large.pdf", job_id="job-assets")
    _seed_preprobed_pages(coordinator, page_count=201)
    board = coordinator.blackboard
    board.global_signals["assets_probed"] = False
    last_batch = [201]
    expected_pages = [list(range(1, 101)), list(range(101, 201)), last_batch]
    calls: list[tuple[list[int], int, float]] = []

    def run_batch(worker, pdf_path, pages, header_y, footer_y, *, timeout, deadline):
        assert worker is page_probe._probe_assets_worker
        assert pdf_path == "large.pdf"
        assert header_y is None and footer_y is None
        calls.append((pages, timeout, deadline))
        if fail_second_batch and pages[0] == 101:
            raise TimeoutError("PDF asset batch timed out")
        return {"assets": [{"page": page, "has_asset": True} for page in pages]}

    monkeypatch.setattr(pymupdf_subprocess, "run_in_child_process", run_batch)
    monkeypatch.setattr(page_probe, "time", SimpleNamespace(monotonic=lambda: 50.0))
    monkeypatch.setattr(pymupdf_subprocess, "time", SimpleNamespace(monotonic=lambda: 50.0))
    outcome = page_probe.probe_page_assets(coordinator.ctx, {})

    assert calls == [
        (pages, 300, 1850.0) for pages in expected_pages[:2 if fail_second_batch else 3]
    ]
    assert outcome.status == ("error" if fail_second_batch else "ok")
    assert board.global_signals["assets_probed"] is not fail_second_batch
    assert all(feature.has_asset is not fail_second_batch for feature in board.page_features)


def test_read_full_pdf_text_batches_after_discovering_page_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[list[int], int, float]] = []

    def run_batch(worker, pdf_path, pages, *, timeout, deadline):
        assert worker is pdf_text._read_page_texts_worker
        assert pdf_path == "source.pdf"
        calls.append((pages, timeout, deadline))
        return {"page_count": 201, "texts": {page: str(page) for page in pages}}

    monkeypatch.setattr(pymupdf_subprocess, "run_in_child_process", run_batch)
    monkeypatch.setattr(pymupdf_subprocess, "time", SimpleNamespace(monotonic=lambda: 50.0))

    assert pdf_text.read_page_texts("source.pdf") == {page: str(page) for page in range(1, 202)}
    assert calls == [
        (list(range(1, 101)), 180, 1850.0),
        (list(range(101, 201)), 180, 1850.0),
        ([201], 180, 1850.0),
    ]


def test_toc_anchor_text_scan_line_contains_keyword_and_split_repair() -> None:
    late_lines = [f"body line {idx}" for idx in range(60)] + ["目录"]
    split_lines = ["Table of", "Con", "tents"]
    # Containment (not whole-line equality): prefixed titles and body mentions hit.
    contains_lines = [
        "General table of contents",
        "Commentary provides guidance on minimum cement contents in different situations.",
        "The basic contents of a typical contract document are shown below:",
    ]

    keywords = toc_anchor_tool.TOC_KEYWORDS
    late_matches = toc_anchor_tool._find_toc_text_matches(  # noqa: SLF001
        late_lines, keywords=keywords
    )
    split_matches = toc_anchor_tool._find_toc_text_matches(  # noqa: SLF001
        split_lines, keywords=keywords
    )
    contains_matches = toc_anchor_tool._find_toc_text_matches(  # noqa: SLF001
        contains_lines, keywords=keywords
    )

    assert late_matches[0]["line_index"] == 60
    assert late_matches[0]["match_kind"] == "keyword:目录"
    assert split_matches[0]["match_kind"] == "keyword:table of contents"
    assert split_matches[0]["line_index"] == 0
    assert split_matches[0]["line_end_index"] == 2
    assert [m["match_kind"] for m in contains_matches] == [
        "keyword:table of contents",
        "keyword:contents",
        "keyword:contents",
    ]


def test_toc_candidate_split_keyword_join_follows_switch(monkeypatch) -> None:
    split_lines = ["Table of", "Con", "tents"]
    keywords = toc_anchor_tool.TOC_KEYWORDS

    monkeypatch.setattr(toc_anchor_tool.settings, "TOC_CANDIDATE_JOIN_SPLIT_LINES", True)
    joined = toc_anchor_tool._find_toc_text_matches(  # noqa: SLF001
        split_lines, keywords=keywords
    )
    monkeypatch.setattr(toc_anchor_tool.settings, "TOC_CANDIDATE_JOIN_SPLIT_LINES", False)
    unjoined = toc_anchor_tool._find_toc_text_matches(  # noqa: SLF001
        split_lines, keywords=keywords
    )

    assert [m["match_kind"] for m in joined] == ["keyword:table of contents"]
    assert unjoined == []


def test_toc_candidate_repeated_line_drop_follows_switch(monkeypatch) -> None:
    matches = [
        {
            "page": page,
            "raw_line": "Contents",
            "line_index": 0,
            "line_end_index": 0,
            "match_kind": "keyword:contents",
            "region": "header",
            "fingerprint": "header|Contents",
        }
        for page in (10, 11)
    ]

    monkeypatch.setattr(toc_anchor_tool.settings, "TOC_CANDIDATE_DROP_REPEATED_LINES", True)
    dropped, dropped_narrowing = toc_anchor_tool._select_anchor_pages(  # noqa: SLF001
        matches
    )
    monkeypatch.setattr(toc_anchor_tool.settings, "TOC_CANDIDATE_DROP_REPEATED_LINES", False)
    kept, kept_narrowing = toc_anchor_tool._select_anchor_pages(  # noqa: SLF001
        matches
    )

    assert dropped == set()
    assert dropped_narrowing["after_dedup"] == 0
    assert kept == {10, 11}
    assert "after_dedup" not in kept_narrowing


def test_toc_extraction_raises_on_pipeline_failure(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        coordinator_module, "run_page_screen", lambda ctx: ToolResult(status="ok")
    )
    coordinator = ProfileCoordinator(
        pdf_path=str(tmp_path / "standard.pdf"),
        job_id="job-toc-fail-hard",
        output_dir=str(tmp_path / "profile"),
    )
    coordinator.blackboard.page_count = 1
    coordinator.blackboard.page_features = [_page_feature()]

    def _fail_toc_extraction() -> None:
        raise RuntimeError("VLM JSON parse failed")

    coordinator._run_toc_extraction_pipeline = _fail_toc_extraction  # type: ignore[method-assign]

    try:
        coordinator._ensure_toc_profile()
        raise AssertionError("expected TOC pipeline failure to raise")
    except RuntimeError as exc:
        assert "VLM JSON parse failed" in str(exc)

    assert coordinator.blackboard.toc_result is None
    assert coordinator.blackboard.toc_hierarchies is None


def test_run_anatomy_persists_map_without_coarse_vlm(
    tmp_path: Path,
) -> None:
    output_dir = tmp_path / "profile"
    coordinator = ProfileCoordinator(
        pdf_path=str(tmp_path / "standard.pdf"),
        job_id="job-anatomy",
        output_dir=str(output_dir),
    )
    _seed_preprobed_pages(coordinator, page_count=2)
    coordinator.blackboard.document_profile = DocumentProfile(
        is_scanned=False,
        category=["OTHER"], category_label="Research Report",
        routing_category=PdfRoutingCategory.GENERIC.value,
    )
    coordinator.blackboard.toc_result = TocResult(method="none")

    anatomy = coordinator.run_anatomy()

    assert anatomy.toc_result.method == "none"
    assert (output_dir / "anatomy_map.json").exists()
    anatomy_data = json.loads(
        (output_dir / "anatomy_map.json").read_text(encoding="utf-8")
    )
    assert list(anatomy_data)[:2] == ["version", "toc_hierarchies"]
    assert "page_full_text_cache" not in anatomy_data
    assert "shard_plan" not in anatomy_data
    assert "text_lines_preview" not in anatomy_data["page_features"][0]
    assert "asset_bboxes" not in anatomy_data["page_features"][0]
    trace_data = json.loads((output_dir / "trace.json").read_text(encoding="utf-8"))
    assert "budget" not in trace_data["summary"]


def test_run_coarse_runs_asset_probe_after_coarse_profile(monkeypatch, tmp_path: Path) -> None:
    coordinator = ProfileCoordinator(
        pdf_path=str(tmp_path / "doc.pdf"),
        job_id="job-asset-probe-after-coarse",
        output_dir=str(tmp_path / "profile"),
    )
    (tmp_path / "profile").mkdir()
    coordinator.blackboard.page_count = 2
    coordinator.blackboard.page_features = [_page_feature(1), _page_feature(2)]
    coordinator.blackboard.page_labels = [
        PageLabel(page=1, kind="portrait"),
        PageLabel(page=2, kind="portrait"),
    ]
    coordinator.blackboard.doc_stats = {"page_count": 2}
    coordinator.blackboard.global_signals["page_kind_counts"] = {"portrait": 2}

    calls: list[str] = []

    def fake_classify(_self):
        calls.append("coarse_profile")
        return (
            DocumentProfile(
                is_scanned=False,
                category=["OTHER"], category_label="Research Report",
                routing_category=PdfRoutingCategory.GENERIC.value,
            ),
            ToolResult(status="ok", payload={}),
        )

    def fake_probe_page_assets(ctx, _args):
        calls.append("probe.page_assets")
        ctx.blackboard.global_signals["assets_probed"] = True
        return ToolResult(status="ok", payload={"page_count": 2})

    def fake_aggregate(ctx, _args):
        calls.append("aggregate.doc_stats")
        return ToolResult(status="ok", payload={})

    def fake_text_scan() -> None:
        calls.append("text_scan")
        coordinator.blackboard.page_full_text_cache = {1: "a", 2: "b"}

    def fake_toc() -> None:
        calls.append("toc")
        coordinator.blackboard.toc_result = TocResult(method="none")

    def fake_page_screen(_ctx) -> ToolResult:
        calls.append("page_screen")
        return ToolResult(status="ok")

    monkeypatch.setattr(coordinator_module.CoarseProfiler, "classify", fake_classify)
    monkeypatch.setattr(coordinator_module, "run_page_screen", fake_page_screen)
    monkeypatch.setattr(coordinator_module, "probe_page_assets", fake_probe_page_assets)
    monkeypatch.setattr(coordinator_module, "aggregate_doc_stats", fake_aggregate)
    monkeypatch.setattr(coordinator, "_run_text_scan", fake_text_scan)
    monkeypatch.setattr(coordinator, "_run_toc_extraction_pipeline", fake_toc)

    profile = coordinator.run_coarse()

    assert profile.category == ["OTHER"]
    assert profile.category_label == "Research Report"
    assert calls == [
        "coarse_profile",
        "text_scan",
        "probe.page_assets",
        "aggregate.doc_stats",
        "toc",
    ]
    assert coordinator.blackboard.global_signals["assets_probed"] is True


def test_parse_run_recorder_doc_profile_uses_final_anatomy_toc() -> None:
    recorder = ParseRunRecorder(job_id="job-doc-profile")
    recorder.set_doc_profile(
        ParserDocumentProfile(
            file_type="pdf",
            category=["04000000"],
            category_label="Financial Prospectus",
            routing_category=PdfRoutingCategory.GENERIC,
            page_count=0,
        )
    )
    recorder._anatomy = PageAnatomyMap(  # noqa: SLF001
        job_id="job-doc-profile",
        file_path="/tmp/doc.pdf",
        page_count=2,
        page_features=[_page_feature(1), _page_feature(2)],
        page_labels=[
            PageLabel(page=1, kind="portrait"),
            PageLabel(page=2, kind="portrait"),
        ],
        toc_result=TocResult(toc_pages=[2], method="vlm_batch", notes="ok"),
        toc_hierarchies=[{"toc_range": [2, 2], "toc_tree": {}}],
        global_signals={"assets_probed": True},
    )

    doc_profile = recorder._doc_profile_for_plan()  # noqa: SLF001

    assert doc_profile is not None
    assert doc_profile["category"] == ["04000000"]
    assert doc_profile["category_label"] == "Financial Prospectus"
    assert doc_profile["routing_category"] == PdfRoutingCategory.GENERIC.value
    assert doc_profile["page_count"] == 2
    assert doc_profile["toc"]["method"] == "vlm_batch"
    assert doc_profile["toc"]["toc_pages"] == [2]


def test_parse_run_recorder_profile_only_row_is_updated_by_anatomy_flush() -> None:
    class FakeDb:
        def __init__(self) -> None:
            self.rows = []
            self.flushes = 0

        def add(self, row) -> None:
            self.rows.append(row)

        def flush(self) -> None:
            self.flushes += 1

        def rollback(self) -> None:
            raise AssertionError("rollback should not be called")

    db = FakeDb()
    recorder = ParseRunRecorder(job_id="job-profile-only", db=db)
    recorder.persist_doc_profile(
        ParserDocumentProfile(
            file_type="pdf",
            category=["OTHER"],
            category_label="Atlas",
            routing_category=PdfRoutingCategory.ATLAS,
            page_count=12,
        )
    )

    assert len(db.rows) == 1
    assert db.rows[0].doc_profile["category"] == ["OTHER"]
    assert db.rows[0].doc_profile["category_label"] == "Atlas"
    assert db.rows[0].global_signals is None

    recorder._anatomy = PageAnatomyMap(  # noqa: SLF001
        job_id="job-profile-only",
        file_path="/tmp/doc.pdf",
        page_count=12,
        page_features=[_page_feature(1)],
        page_labels=[PageLabel(page=1, kind="portrait")],
        toc_result=TocResult(toc_pages=[2], method="vlm_batch", notes="ok"),
        toc_hierarchies=[{"toc_range": [2, 2], "toc_tree": {}}],
        global_signals={"assets_probed": True},
    )
    recorder.flush(final_status="ready")

    assert len(db.rows) == 2
    assert db.rows[0].global_signals == {"assets_probed": True}
    assert db.rows[0].doc_profile["toc"]["method"] == "vlm_batch"


def test_classify_page_kinds_keeps_profile_json_serializable() -> None:
    from app.services.document_agent.manifest import ToolContext
    from app.services.document_agent.state import ProfileBlackboard
    from app.services.document_agent.tools.classify_page_kinds import (
        classify_page_kinds,
    )

    blackboard = ProfileBlackboard(
        page_count=2,
        page_features=[_page_feature(1), _page_feature(2)],
    )
    ctx = ToolContext(
        pdf_path="/tmp/doc.pdf",
        job_id="job-json-counts",
        blackboard=blackboard,
        trace=None,
    )
    classify_page_kinds(ctx, {})
    profile = ParserDocumentProfile(
        file_type="pdf",
        page_count=2,
        metrics={
            "page_kind_counts": blackboard.global_signals["page_kind_counts"],
        },
    )
    serialized = json.loads(json.dumps(profile.to_dict()))
    assert serialized["metrics"]["page_kind_counts"] == {"portrait": 2}


def test_run_anatomy_keeps_the_existing_toc_result(
    monkeypatch,
    tmp_path: Path,
) -> None:
    coordinator = ProfileCoordinator(
        pdf_path=str(tmp_path / "large.pdf"),
        job_id="job-anatomy-existing-toc",
        output_dir=str(tmp_path / "profile"),
    )
    (tmp_path / "profile").mkdir()
    _seed_preprobed_pages(coordinator, page_count=4)
    coordinator.blackboard.document_profile = DocumentProfile(
        is_scanned=False,
        category=["OTHER"], category_label="Prospectus",
        routing_category=PdfRoutingCategory.GENERIC.value,
    )
    coordinator.blackboard.toc_result = TocResult(
        toc_pages=[1],
        method="vlm_batch",
        notes="ok",
    )
    coordinator.blackboard.toc_hierarchies = [
        {"toc_range": [1, 1], "toc_range_unit": "page", "toc_tree": {}}
    ]

    monkeypatch.setattr(
        coordinator,
        "_run_toc_extraction_pipeline",
        lambda: (_ for _ in ()).throw(
            AssertionError("existing TOC should not be re-extracted")
        ),
    )
    monkeypatch.setattr(coordinator, "_persist_ready_anatomy", lambda: None)
    monkeypatch.setattr(
        coordinator_module.CoarseProfiler,
        "classify",
        lambda self: (_ for _ in ()).throw(
            AssertionError("anatomy must not re-run coarse classification")
        ),
    )

    anatomy = coordinator.run_anatomy()

    assert anatomy.page_count == 4
    assert anatomy.toc_result.toc_pages == [1]


def test_run_coarse_runs_coarse_profile_then_text_scan_then_toc(
    monkeypatch,
    tmp_path: Path,
) -> None:
    coordinator = ProfileCoordinator(
        pdf_path=str(tmp_path / "large.pdf"),
        job_id="job-coarse-then-toc",
        output_dir=str(tmp_path / "profile"),
    )
    (tmp_path / "profile").mkdir()
    _seed_preprobed_pages(coordinator, page_count=3, pages=[1, 2])

    calls: list[str] = []

    def fake_toc_extraction() -> None:
        calls.append("toc")
        coordinator.blackboard.toc_result = TocResult(toc_pages=[17], method="vlm_batch")
        coordinator.blackboard.toc_hierarchies = [
            {"toc_range": [17, 17], "toc_range_unit": "page", "toc_tree": {}}
        ]

    def fake_text_scan() -> None:
        calls.append("text_scan")
        coordinator.blackboard.page_full_text_cache = {1: "a", 2: "b", 3: "c"}

    def fake_persist():
        calls.append("persist")

    def fake_page_screen(_ctx) -> ToolResult:
        calls.append("page_screen")
        return ToolResult(status="ok")

    monkeypatch.setattr(coordinator_module, "run_page_screen", fake_page_screen)
    monkeypatch.setattr(coordinator, "_run_toc_extraction_pipeline", fake_toc_extraction)
    monkeypatch.setattr(coordinator, "_run_text_scan", fake_text_scan)
    monkeypatch.setattr(coordinator, "_persist_ready_anatomy", fake_persist)

    def fake_classify(_self):
        calls.append("coarse_profile")
        return (
            DocumentProfile(
                is_scanned=False,
                category=["OTHER"], category_label="Prospectus",
                routing_category=PdfRoutingCategory.GENERIC.value,
            ),
            ToolResult(status="ok", payload={}),
        )

    monkeypatch.setattr(coordinator_module.CoarseProfiler, "classify", fake_classify)

    coordinator.run_coarse()
    anatomy = coordinator.run_anatomy()

    assert calls == ["coarse_profile", "text_scan", "toc", "persist"]
    assert anatomy.toc_result.toc_pages == [17]


@pytest.mark.parametrize(
    ("is_scanned", "routing", "page_text", "screened"),
    [
        (False, PdfRoutingCategory.GENERIC, "Contents", False),
        (False, PdfRoutingCategory.GENERIC, "  ", True),
        (True, PdfRoutingCategory.GENERIC, "Contents", True),
        (False, PdfRoutingCategory.SLIDES, "Agenda", True),
    ],
)
def test_page_screen_runs_for_slides_and_pdfs_without_text(
    monkeypatch,
    tmp_path: Path,
    is_scanned: bool,
    routing: PdfRoutingCategory,
    page_text: str,
    screened: bool,
) -> None:
    coordinator = ProfileCoordinator(
        pdf_path=str(tmp_path / "doc.pdf"),
        job_id="job-page-screen-gate",
        output_dir=str(tmp_path / "profile"),
    )
    coordinator.blackboard.page_count = 1
    coordinator.blackboard.page_features = [_page_feature()]
    coordinator.blackboard.page_full_text_cache = {1: page_text}
    coordinator.blackboard.document_profile = DocumentProfile(
        is_scanned=is_scanned,
        category=["OTHER"],
        category_label="Report",
        routing_category=routing.value,
    )
    calls: list[str] = []

    def fake_page_screen(_ctx) -> ToolResult:
        calls.append("page_screen")
        return ToolResult(status="ok")

    def fake_route() -> None:
        calls.append("route")
        coordinator.blackboard.toc_result = TocResult(method="none")

    monkeypatch.setattr(coordinator_module, "run_page_screen", fake_page_screen)
    monkeypatch.setattr(coordinator, "_run_toc_extraction_pipeline", fake_route)
    monkeypatch.setattr(coordinator, "_run_slide_structure_route", fake_route)

    coordinator._ensure_toc_profile()

    assert calls == (["page_screen", "route"] if screened else ["route"])


@pytest.mark.parametrize("fails_on_second_batch", [False, True])
def test_read_page_text_bands_scans_sequential_batches_under_one_deadline(
    monkeypatch: pytest.MonkeyPatch, fails_on_second_batch: bool
) -> None:
    calls: list[tuple[list[int], float | None, float | None, int, float]] = []
    timeout_error = TimeoutError("text scan timed out")

    def read_batch(
        worker_fn: object,
        pdf_path: str,
        pages: list[int],
        header_y: float | None,
        footer_y: float | None,
        *,
        timeout: int,
        deadline: float,
    ) -> dict[str, object]:
        assert worker_fn is pdf_text._read_page_text_bands_worker
        assert pdf_path == "report.pdf"
        calls.append((pages, header_y, footer_y, timeout, deadline))
        if fails_on_second_batch and pages[0] == 3:
            raise timeout_error
        return {
            "bands": {
                page: pdf_text.PageTextBands.from_text(f"Body {page}").to_dict()
                for page in pages
            }
        }

    monkeypatch.setattr(pdf_text, "_TEXT_SCAN_BATCH_PAGES", 2)
    monkeypatch.setattr(pdf_text, "time", SimpleNamespace(monotonic=lambda: 10.0))
    monkeypatch.setattr(pdf_text, "run_in_child_process", read_batch)

    expected = [
        ([1, 2], 0.06, 0.95, 300, 1810.0),
        ([3, 4], 0.06, 0.95, 300, 1810.0),
        ([5], 0.06, 0.95, 300, 1810.0),
    ]
    if fails_on_second_batch:
        with pytest.raises(TimeoutError) as error:
            pdf_text.read_page_text_bands(
                "report.pdf", [1, 2, 3, 4, 5], header_y=0.06, footer_y=0.95, timeout=300
            )
        assert error.value is timeout_error
        assert calls == expected[:2]
        return

    bands = pdf_text.read_page_text_bands(
        "report.pdf", [1, 2, 3, 4, 5], header_y=0.06, footer_y=0.95, timeout=300
    )
    assert calls == expected
    assert {page: record.content for page, record in bands.items()} == {
        page: f"Body {page}" for page in range(1, 6)
    }


def test_run_text_scan_native_uses_read_page_text_bands(
    monkeypatch,
    tmp_path: Path,
) -> None:
    from app.services.document_agent.pdf_text import (
        LineDraft,
        PageTextBands,
        build_page_text_bands,
    )

    coordinator = ProfileCoordinator(
        pdf_path=str(tmp_path / "doc.pdf"),
        job_id="job-scan-native",
        output_dir=str(tmp_path / "profile"),
    )
    coordinator.blackboard.page_count = 2
    coordinator.blackboard.document_profile = DocumentProfile(
        is_scanned=False,
        category=["OTHER"], category_label="Report",
        routing_category=PdfRoutingCategory.GENERIC.value,
        header_y=0.06,
        footer_y=0.95,
    )
    page_one = build_page_text_bands(
        (
            LineDraft(text="h1", region="header"),
            LineDraft(text="a"),
            LineDraft(text="f1", region="footer"),
        )
    )
    page_two = build_page_text_bands(
        (
            LineDraft(text="b"),
            LineDraft(text="f2", region="footer"),
        )
    )

    def fake_read(
        _pdf_path: str,
        pages: list[int],
        *,
        header_y: float | None = None,
        footer_y: float | None = None,
        timeout: int = 300,
    ) -> dict[int, PageTextBands]:
        assert pages == [1, 2]
        assert header_y == 0.06
        assert footer_y == 0.95
        return {1: page_one, 2: page_two}

    monkeypatch.setattr(coordinator_module, "read_page_text_bands", fake_read)
    coordinator._run_text_scan()
    assert coordinator.blackboard.page_full_text_cache == {
        1: page_one,
        2: page_two,
    }
    assert coordinator.blackboard.page_text_search_view is None


def test_run_text_scan_scanned_uses_read_page_text_bands(
    monkeypatch,
    tmp_path: Path,
) -> None:
    from app.services.document_agent.pdf_text import (
        LineDraft,
        PageTextBands,
        build_page_text_bands,
    )

    coordinator = ProfileCoordinator(
        pdf_path=str(tmp_path / "doc.pdf"),
        job_id="job-scan-bands",
        output_dir=str(tmp_path / "profile"),
    )
    coordinator.blackboard.page_count = 2
    coordinator.blackboard.document_profile = DocumentProfile(
        is_scanned=True,
        category=["OTHER"], category_label="Report",
        routing_category=PdfRoutingCategory.GENERIC.value,
        header_y=0.06,
        footer_y=0.95,
    )
    page_one = build_page_text_bands(
        (
            LineDraft(text="CONTENTS", region="header"),
            LineDraft(text="body"),
        )
    )
    page_two = build_page_text_bands((LineDraft(text="f2", region="footer"),))
    dispatched: list[str] = []

    def fake_read(
        _pdf_path: str,
        pages: list[int],
        *,
        header_y: float | None = None,
        footer_y: float | None = None,
        timeout: int = 300,
    ) -> dict[int, PageTextBands]:
        assert pages == [1, 2]
        assert header_y == 0.06
        assert footer_y == 0.95
        return {1: page_one, 2: page_two}

    def fake_dispatch(name: str, _ctx, _args):
        dispatched.append(name)
        return ToolResult(status="ok", payload={})

    monkeypatch.setattr(coordinator_module, "read_page_text_bands", fake_read)
    monkeypatch.setattr(coordinator_module.REGISTRY, "dispatch", fake_dispatch)
    coordinator._run_text_scan()
    assert dispatched == []
    assert coordinator.blackboard.page_full_text_cache == {
        1: page_one,
        2: page_two,
    }
    assert coordinator.blackboard.page_text_search_view is None


def test_standard_pdf_profile_builds_page_toc_and_anatomy_by_default(
    monkeypatch,
    tmp_path: Path,
) -> None:
    fake_instances: list[object] = []
    fake_anatomy = object()
    init_settings: list[dict[str, object]] = []

    class FakeCoordinator:
        def __init__(self, **kwargs) -> None:
            self.calls: list[str] = []
            init_settings.append(kwargs["settings"])
            self.blackboard = SimpleNamespace(
                page_count=2,
                doc_stats={"page_count": 2},
                global_signals={},
                toc_result=None,
                toc_hierarchies=None,
                page_full_text_cache={},
            )
            fake_instances.append(self)

        def run_coarse(self) -> DocumentProfile:
            self.calls.append("run_coarse")
            self.blackboard.toc_result = TocResult(method="none")
            return DocumentProfile(
                is_scanned=False,
                category=["OTHER"], category_label="Research Report",
                routing_category=PdfRoutingCategory.GENERIC.value,
            )

        def run_anatomy(self):
            self.calls.append("run_anatomy")
            return fake_anatomy

    monkeypatch.setattr(doc_profiler, "ProfileCoordinator", FakeCoordinator)

    profile = profile_document(
        str(tmp_path / "standard.pdf"),
        "standard.pdf",
        job_id="job-page-toc",
        output_dir=str(tmp_path),
    )

    assert not (profile.toc.toc_pages or profile.toc.hierarchies)
    assert profile.anatomy is fake_anatomy
    assert fake_instances[0].calls == ["run_coarse", "run_anatomy"]
    assert "toc_before_coarse" not in init_settings[0]


def test_standard_pdf_profile_maps_page_toc_evidence(
    monkeypatch,
    tmp_path: Path,
) -> None:
    fake_anatomy = object()

    class FakeCoordinator:
        def __init__(self, **_kwargs) -> None:
            self.calls: list[str] = []
            self.blackboard = SimpleNamespace(
                page_count=2,
                doc_stats={"page_count": 2},
                global_signals={},
                toc_result=None,
                toc_hierarchies=None,
                page_full_text_cache={},
            )

        def run_coarse(self) -> DocumentProfile:
            self.calls.append("run_coarse")
            self.blackboard.toc_result = TocResult(
                toc_pages=[2],
                evidence=[
                    AgentTocEvidence(
                        page_index=2,
                        source="vlm",
                        reason="table of contents",
                    )
                ],
                method="vlm_batch",
            )
            self.blackboard.toc_hierarchies = [
                {"toc_range": [2, 2], "toc_range_unit": "page", "toc_tree": {}}
            ]
            return DocumentProfile(
                is_scanned=False,
                category=["OTHER"], category_label="Research Report",
                routing_category=PdfRoutingCategory.GENERIC.value,
            )

        def run_anatomy(self):
            self.calls.append("run_anatomy")
            return fake_anatomy

    fake_instances: list[FakeCoordinator] = []

    class CapturingCoordinator(FakeCoordinator):
        def __init__(self, **kwargs) -> None:
            super().__init__(**kwargs)
            fake_instances.append(self)

    monkeypatch.setattr(doc_profiler, "ProfileCoordinator", CapturingCoordinator)

    profile = profile_document(
        str(tmp_path / "standard.pdf"),
        "standard.pdf",
        job_id="job-page-toc-evidence",
        output_dir=str(tmp_path),
    )

    assert fake_instances[0].calls == ["run_coarse", "run_anatomy"]
    assert profile.toc.method == "vlm_batch"
    assert profile.toc.evidence[0].source == "vlm"
    assert profile.anatomy is fake_anatomy


def test_large_atlas_runs_the_single_anatomy_path(
    monkeypatch,
    tmp_path: Path,
) -> None:
    calls: list[str] = []
    fake_anatomy = PageAnatomyMap(
        job_id="job-large-atlas",
        file_path=str(tmp_path / "large-atlas.pdf"),
        page_count=250,
        page_features=[_page_feature(1)],
        page_labels=[PageLabel(page=1, kind="portrait")],
        toc_result=TocResult(
            toc_pages=[4],
            evidence=[
                AgentTocEvidence(
                    page_index=4,
                    source="vlm",
                    reason="table of contents",
                )
            ],
            method="vlm_batch",
        ),
        skeleton_anchor={"source": "toc"},
    )

    class FakeCoordinator:
        def __init__(self, **_kwargs) -> None:
            self.blackboard = SimpleNamespace(
                page_count=250,
                doc_stats={"page_count": 250},
                global_signals={},
                toc_result=None,
                toc_hierarchies=None,
                page_full_text_cache={},
            )

        def run_coarse(self) -> DocumentProfile:
            calls.append("run_coarse")
            self.blackboard.toc_result = TocResult(
                toc_pages=[4],
                evidence=[
                    AgentTocEvidence(
                        page_index=4,
                        source="vlm",
                        reason="table of contents",
                    )
                ],
                method="vlm_batch",
            )
            self.blackboard.toc_hierarchies = [
                {"toc_range": [4, 4], "toc_range_unit": "page", "toc_tree": {}}
            ]
            return DocumentProfile(
                is_scanned=False,
                category=["OTHER"], category_label="Engineering Atlas",
                routing_category=PdfRoutingCategory.ATLAS.value,
            )

        def run_anatomy(self):
            calls.append("run_anatomy")
            return fake_anatomy

    monkeypatch.setattr(doc_profiler, "ProfileCoordinator", FakeCoordinator)

    profile = profile_document(
        str(tmp_path / "large-atlas.pdf"),
        "large-atlas.pdf",
        job_id="job-large-atlas",
        output_dir=str(tmp_path),
    )

    assert calls == ["run_coarse", "run_anatomy"]
    assert profile.routing_category is PdfRoutingCategory.ATLAS
    assert profile.anatomy is fake_anatomy
    assert profile.anatomy.skeleton_anchor == {"source": "toc"}
    assert [feature.page for feature in profile.anatomy.page_features] == [1]
    assert profile.toc.toc_pages == [4]


def test_find_toc_anchor_pages_scanned_unions_text_and_visual(
    monkeypatch,
    tmp_path: Path,
) -> None:
    from app.services.document_agent.manifest import ToolContext
    from app.services.document_agent.pdf_text import LineDraft, build_page_text_bands
    from app.services.document_agent.state import ProfileBlackboard

    blackboard = ProfileBlackboard(page_count=20)
    blackboard.document_profile = DocumentProfile(
        is_scanned=True,
        category=["OTHER"],
        category_label="Scanned Book",
        routing_category="generic",
    )
    blackboard.page_labels = [PageLabel(page=page, kind="portrait") for page in range(1, 21)]
    blackboard.page_full_text_cache = {
        14: build_page_text_bands((LineDraft(text="CONTENTS"),)),
        15: build_page_text_bands((LineDraft(text="CONTENTS"),)),
    }
    visual_calls: list[tuple[list[str], int | None, int | None]] = []

    def visual_query(
        queries: list[str],
        *,
        start_page: int | None = None,
        end_page: int | None = None,
    ) -> set[int]:
        visual_calls.append((list(queries), start_page, end_page))
        return {14, 15, 16}

    ctx = ToolContext(
        pdf_path=str(tmp_path / "scan.pdf"),
        job_id="job-scan-toc",
        blackboard=blackboard,
        trace=None,
        output_dir=str(tmp_path / "out"),
        settings={VISUAL_PAGE_QUERY_SETTING: visual_query},
    )

    def fake_render(_worker, _pdf_path, pages, output_dir, _dpi, _prefix, **_kwargs):
        results = []
        for page in pages:
            png = Path(output_dir) / f"toc_anchor_page_{page}.png"
            png.write_bytes(b"png")
            results.append({"page": page, "png_path": str(png)})
        return {"ok": True, "results": results}

    monkeypatch.setattr(visual, "run_in_child_process", fake_render)
    result = toc_anchor_tool.find_toc_anchor_pages(ctx, {})
    pages = [item.page for item in blackboard.toc_anchor_pages]
    sources = {item.page: item.source for item in blackboard.toc_anchor_pages}
    assert result.status == "ok"
    assert pages == [14, 15, 16]
    assert sources == {14: "hybrid", 15: "hybrid", 16: "visual"}
    # One whole-document query per TOC keyword, no range, no prefix.
    assert visual_calls == [
        (
            sorted(
                toc_anchor_tool._all_scan_keywords(
                    prefix_keywords=toc_anchor_tool._prefix_toc_keywords_for_categories(
                        ["OTHER"]
                    )
                )
            ),
            None,
            None,
        )
    ]
    assert result.output_summary is not None
    assert result.output_summary["narrowing"]["union"] == 3


def test_find_toc_anchor_pages_empty_text_and_visual_returns_no_anchors(
    monkeypatch,
    tmp_path: Path,
) -> None:
    from app.services.document_agent.manifest import ToolContext
    from app.services.document_agent.state import ProfileBlackboard

    blackboard = ProfileBlackboard(page_count=20)
    blackboard.document_profile = DocumentProfile(
        is_scanned=False,
        category=["OTHER"],
        category_label="Report",
        routing_category=PdfRoutingCategory.GENERIC.value,
    )
    blackboard.page_labels = [PageLabel(page=page, kind="portrait") for page in range(1, 21)]
    blackboard.page_full_text_cache = {}
    ctx = ToolContext(
        pdf_path=str(tmp_path / "empty.pdf"),
        job_id="job-empty-toc",
        blackboard=blackboard,
        trace=None,
        output_dir=str(tmp_path / "out"),
        settings={},
    )

    def fail_if_rendered(*_args: object, **_kwargs: object) -> dict[str, object]:
        raise AssertionError("empty text and visual candidates must not render pages")

    monkeypatch.setattr(visual, "run_in_child_process", fail_if_rendered)
    result = toc_anchor_tool.find_toc_anchor_pages(ctx, {})
    assert result.status == "ok"
    assert blackboard.toc_anchor_pages == []
    assert result.payload == {"anchor_count": 0}
    assert result.output_summary is not None
    assert result.output_summary["narrowing"]["raw"] == 0
    assert "head_window" not in result.output_summary["narrowing"]


def test_find_toc_anchor_pages_born_digital_drops_consecutive_duplicates_and_keeps_visual(
    monkeypatch,
    tmp_path: Path,
) -> None:
    from app.services.document_agent.manifest import ToolContext
    from app.services.document_agent.pdf_text import LineDraft, build_page_text_bands
    from app.services.document_agent.state import ProfileBlackboard

    blackboard = ProfileBlackboard(page_count=20)
    blackboard.document_profile = DocumentProfile(
        is_scanned=False,
        category=["OTHER"],
        category_label="Report",
        routing_category=PdfRoutingCategory.GENERIC.value,
    )
    blackboard.page_labels = [PageLabel(page=page, kind="portrait") for page in range(1, 21)]
    blackboard.page_full_text_cache = {
        10: build_page_text_bands((LineDraft(text="Contents"),)),
        11: build_page_text_bands((LineDraft(text="Contents"),)),
    }
    ctx = ToolContext(
        pdf_path=str(tmp_path / "native.pdf"),
        job_id="job-native-toc",
        blackboard=blackboard,
        trace=None,
        output_dir=str(tmp_path / "out"),
        settings={VISUAL_PAGE_QUERY_SETTING: lambda queries, **_kw: {4}},
    )

    def fake_render(_worker, _pdf_path, pages, output_dir, _dpi, _prefix, **_kwargs):
        results = []
        for page in pages:
            png = Path(output_dir) / f"toc_anchor_page_{page}.png"
            png.write_bytes(b"png")
            results.append({"page": page, "png_path": str(png)})
        return {"ok": True, "results": results}

    monkeypatch.setattr(visual, "run_in_child_process", fake_render)
    result = toc_anchor_tool.find_toc_anchor_pages(ctx, {})
    assert result.status == "ok"
    assert [item.page for item in blackboard.toc_anchor_pages] == [4]
    assert [item.source for item in blackboard.toc_anchor_pages] == ["visual"]
    assert result.output_summary is not None
    assert result.output_summary["narrowing"]["after_dedup"] == 0
    assert result.output_summary["narrowing"]["union"] == 1


def test_find_toc_anchor_pages_adds_page_screen_toc_pages(
    monkeypatch,
    tmp_path: Path,
) -> None:
    from app.services.document_agent.manifest import PageScreen, ToolContext
    from app.services.document_agent.pdf_text import LineDraft, build_page_text_bands
    from app.services.document_agent.state import ProfileBlackboard

    blackboard = ProfileBlackboard(page_count=20)
    blackboard.document_profile = DocumentProfile(
        is_scanned=False,
        category=["OTHER"],
        category_label="Report",
        routing_category=PdfRoutingCategory.GENERIC.value,
    )
    blackboard.page_labels = [PageLabel(page=page, kind="portrait") for page in range(1, 21)]
    blackboard.page_full_text_cache = {
        2: build_page_text_bands((LineDraft(text="Contents"),)),
    }
    # Divider pages are not TOC candidates.
    blackboard.page_screen = PageScreen(toc_pages=[2, 9], divider_pages=[12])
    ctx = ToolContext(
        pdf_path=str(tmp_path / "native.pdf"),
        job_id="job-screen-toc",
        blackboard=blackboard,
        trace=None,
        output_dir=str(tmp_path / "out"),
        settings={},
    )

    def fake_render(_worker, _pdf_path, pages, output_dir, _dpi, _prefix, **_kwargs):
        results = []
        for page in pages:
            png = Path(output_dir) / f"toc_anchor_page_{page}.png"
            png.write_bytes(b"png")
            results.append({"page": page, "png_path": str(png)})
        return {"ok": True, "results": results}

    monkeypatch.setattr(visual, "run_in_child_process", fake_render)
    result = toc_anchor_tool.find_toc_anchor_pages(ctx, {})
    sources = {item.page: item.source for item in blackboard.toc_anchor_pages}
    assert result.status == "ok"
    assert sources == {2: "hybrid", 9: "visual"}
    assert result.output_summary is not None
    assert result.output_summary["narrowing"]["screen"] == 2
