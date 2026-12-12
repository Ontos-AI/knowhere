import json
from pathlib import Path

import gevent
import pytest
from gevent.event import Event
from PIL import Image

from app.services.document_agent.coarse_profile.prompts import COARSE_PROFILE_INSTRUCTIONS
from app.services.page_memory.page_assets import extract_page_assets_from_renders
from app.services.page_memory.page_renderer import PageRenderResult
from app.services.page_memory.phase_a import build_coarse_text_dataframe
from shared.services.ai.llm_mock import build_mock_chat_completion_response
from shared.services.jobs.parse_checkpoint import lost_parse_ownership
from shared.services.jobs.parsing_error import ParsingOwnerError


def test_offline_pdf_profile_has_a_valid_route() -> None:
    response = build_mock_chat_completion_response(
        [{"role": "user", "content": COARSE_PROFILE_INSTRUCTIONS}], "offline"
    )
    assert json.loads(response)["routing_category"] == "generic"


def test_asset_scan_stops_on_lease_loss_without_network_io(tmp_path: Path) -> None:
    pages = [
        PageRenderResult(i, str(tmp_path / f"{i}.png"), "", 800, 1200, False)
        for i in range(1, 142)
    ]
    lost = Event()
    token = lost_parse_ownership.set(lost)
    renewal = gevent.spawn(lost.set)
    try:
        with pytest.raises(ParsingOwnerError):
            extract_page_assets_from_renders(
                pdf_path="scan.pdf",
                rendered_pages=pages,
                output_dir=str(tmp_path),
                model_name=None,
                confidence_threshold=0.5,
            )
    finally:
        renewal.kill()
        lost_parse_ownership.reset(token)


def test_lease_loss_during_page_copy_stops_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.services.page_memory import asset_copy
    from shared.services.jobs.parse_checkpoint import check_parse_ownership

    source = tmp_path / "render.png"
    Image.new("RGB", (1200, 800)).save(source, compress_level=0)
    lost = Event()
    token = lost_parse_ownership.set(lost)
    target = tmp_path / "page_citation_assets"

    def expire_after_first_block() -> None:
        # Inject on the owning greenlet, once a partial file exists on disk.
        for partial in target.glob("*.part"):
            if partial.stat().st_size:
                assert partial.stat().st_size < source.stat().st_size
                lost.set()
        check_parse_ownership()

    monkeypatch.setattr(asset_copy, "check_parse_ownership", expire_after_first_block)
    try:
        with pytest.raises(ParsingOwnerError):
            build_coarse_text_dataframe(
                page_texts={}, body_text_by_page={}, page_count=1, filename="scan.pdf",
                image_path_by_page={1: str(source)}, output_dir=str(tmp_path),
            )
        assert lost.is_set()
        assert not list(target.iterdir())
    finally:
        lost_parse_ownership.reset(token)


def test_page_copy_yields_and_keeps_the_original_bytes(tmp_path: Path) -> None:
    source = tmp_path / "render.png"
    Image.new("RGB", (1200, 800)).save(source, compress_level=0)
    heartbeat = gevent.spawn(lambda: True)
    try:
        rows = build_coarse_text_dataframe(
            page_texts={}, body_text_by_page={}, page_count=1, filename="scan.pdf",
            image_path_by_page={1: str(source)}, output_dir=str(tmp_path),
        )
        assert heartbeat.ready()
        asset = rows.iloc[0]["extra_metadata"]["page_assets"][0]
        assert (tmp_path / asset["artifact_ref"]).read_bytes() == source.read_bytes()
    finally:
        heartbeat.kill()
