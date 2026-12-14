"""Probe text metrics must ignore PDF invisible ink (``3 Tr``)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import fitz
import pytest

from app.services.document_agent.manifest import ToolContext, ToolResult
from app.services.document_agent.state import ProfileBlackboard
from app.services.document_agent.tools import probe_page_features as page_feature_probe
from app.services.document_agent.tools.probe_page_features import (
    _probe_text_lengths,
    _probe_text_one,
)

_VISIBLE_SAMPLE = "VisibleBodyTextXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXXX"
_INVISIBLE_SAMPLE = "InvisibleOCRLayer"


@pytest.mark.parametrize("has_failed_batch", [False, True])
def test_probe_page_features_scans_batches_with_one_deadline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, has_failed_batch: bool
) -> None:
    blackboard: ProfileBlackboard = ProfileBlackboard()
    context: ToolContext = ToolContext(
        pdf_path=str(tmp_path / "long.pdf"),
        job_id="long-text-probe",
        blackboard=blackboard,
        trace=None,
    )

    calls: list[tuple[int, int, int, float]] = []

    def complete_text_probe(
        _worker: object,
        _pdf_path: str,
        first_page: int,
        last_page: int,
        *,
        timeout: int,
        deadline: float,
    ) -> dict[str, object]:
        calls.append((first_page, last_page, timeout, deadline))
        if has_failed_batch and first_page == 3:
            raise TimeoutError("Simulated batch timeout")
        return {
            "page_count": 5,
            "features": [{"page": page} for page in range(first_page, last_page + 1)],
        }

    monkeypatch.setattr(
        page_feature_probe, "run_in_child_process", complete_text_probe
    )
    monkeypatch.setattr(page_feature_probe, "_TEXT_PROBE_BATCH_PAGES", 2)
    monkeypatch.setattr(
        page_feature_probe, "time", SimpleNamespace(monotonic=lambda: 10.0)
    )

    result: ToolResult = page_feature_probe.probe_page_features(context, {})

    if has_failed_batch:
        assert result.status == "error"
        assert result.error == (
            "PDF text probe failed on pages 3-4: Simulated batch timeout"
        )
        assert calls == [(1, 2, 300, 1810.0), (3, 4, 300, 1810.0)]
        assert blackboard.page_features == []
        assert blackboard.page_count == 0
        return

    assert result.status == "ok", result.error
    assert calls == [(1, 2, 300, 1810.0), (3, 4, 300, 1810.0), (5, 5, 300, 1810.0)]
    assert [feature.page for feature in blackboard.page_features] == [1, 2, 3, 4, 5]
    assert blackboard.page_count == 5


def _write_mixed_visibility_pdf(path: Path) -> None:
    doc = fitz.open()
    page = doc.new_page(width=600, height=300)

    invisible = fitz.TextWriter(page.rect)
    invisible.append((40, 80), _INVISIBLE_SAMPLE)
    invisible.write_text(page, render_mode=3)

    visible = fitz.TextWriter(page.rect)
    visible.append((40, 160), _VISIBLE_SAMPLE)
    visible.write_text(page, render_mode=0)

    doc.save(path)
    doc.close()


def _write_invisible_only_pdf(path: Path) -> None:
    doc = fitz.open()
    page = doc.new_page(width=600, height=300)
    writer = fitz.TextWriter(page.rect)
    writer.append((40, 80), "OnlyInvisibleInk")
    writer.write_text(page, render_mode=3)
    doc.save(path)
    doc.close()


def test_probe_text_lengths_splits_visible_and_invisible(tmp_path: Path) -> None:
    pdf_path = tmp_path / "mixed_tr.pdf"
    _write_mixed_visibility_pdf(pdf_path)

    doc = fitz.open(pdf_path)
    try:
        page = doc[0]
        extracted = page.get_text() or ""
        assert _INVISIBLE_SAMPLE in extracted
        assert "VisibleBodyText" in extracted

        visible_len, invisible_len = _probe_text_lengths(page)
    finally:
        doc.close()

    assert visible_len == len(_VISIBLE_SAMPLE)
    assert invisible_len == len(_INVISIBLE_SAMPLE)
    assert len(_VISIBLE_SAMPLE) >= 50


def test_probe_text_one_uses_visible_length_only(tmp_path: Path) -> None:
    pdf_path = tmp_path / "mixed_tr.pdf"
    _write_mixed_visibility_pdf(pdf_path)

    doc = fitz.open(pdf_path)
    try:
        feature = _probe_text_one(doc[0], 1)
    finally:
        doc.close()

    assert len(_VISIBLE_SAMPLE) >= 50
    assert feature["raw_text_length"] == len(_VISIBLE_SAMPLE)
    assert feature["invisible_text_length"] == len(_INVISIBLE_SAMPLE)
    assert feature["is_blank_like"] is False


def test_invisible_only_page_counts_as_empty_for_probe(tmp_path: Path) -> None:
    pdf_path = tmp_path / "invisible_only.pdf"
    _write_invisible_only_pdf(pdf_path)

    doc = fitz.open(pdf_path)
    try:
        page = doc[0]
        assert len((page.get_text() or "").strip()) == len("OnlyInvisibleInk")
        feature = _probe_text_one(page, 1)
    finally:
        doc.close()

    assert feature["raw_text_length"] == 0
    assert feature["invisible_text_length"] == len("OnlyInvisibleInk")
    assert feature["text_density"] == 0.0
    assert feature["is_blank_like"] is True


def test_probe_text_one_reports_image_coverage_for_a_full_page_image(
    tmp_path: Path,
) -> None:
    pdf_path = tmp_path / "scan_like.pdf"
    doc = fitz.open()
    page = doc.new_page(width=600, height=800)
    pixmap = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 60, 80), False)
    pixmap.clear_with(255)
    page.insert_image(page.rect, pixmap=pixmap)
    doc.save(pdf_path)
    doc.close()

    doc = fitz.open(pdf_path)
    try:
        feature = _probe_text_one(doc[0], 1)
    finally:
        doc.close()

    assert feature["raw_text_length"] == 0
    assert feature["image_count"] == 1
    assert feature["image_coverage"] == 1.0
