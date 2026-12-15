"""Scanned Coarse TOC: PyMuPDF bands + a page-image vector search injected before find."""

from __future__ import annotations

import json
import os
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("TMP_PATH", "/tmp/knowhere-test")
os.environ.setdefault("S3_BUCKET_NAME", "test-uploads")
os.environ.setdefault("S3_ACCESS_KEY_ID", "test")
os.environ.setdefault("S3_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("S3_TEMP_PATH", "/tmp")

from app.services.document_agent.manifest import (  # noqa: E402
    VISUAL_PAGE_QUERY_SETTING,
)
from app.services.page_memory.phase_a import (  # noqa: E402
    PHASE_B_BLACKBOARD_REL,
    PHASE_B_SOURCE_PDF_REL,
)
from app.services.page_memory.scope_enrichment_service import (  # noqa: E402
    _ClaimedScopeTarget,
    _resume_profile_from_m0_workspace,
)
from shared.models.schemas.page_memory_config import PageMemoryConfig  # noqa: E402


def _live_page_embedding_index():
    import shared.services.retrieval.page_embedding_index as page_embedding_index_mod

    return page_embedding_index_mod


def _target(*, document_id: str = "doc_scan", namespace: str = "default") -> _ClaimedScopeTarget:
    return _ClaimedScopeTarget(
        document_id=document_id,
        job_id="job-scan",
        user_id="user-scan",
        namespace=namespace,
        source_file_name="scan.pdf",
        raw_prefix=None,
        job_metadata={},
        page_memory_config=PageMemoryConfig.default(),
    )


def _write_m0_workspace(
    tmp_path: Path,
    *,
    is_scanned: bool,
    routing_category: str | None = None,
) -> str:
    add_dir = tmp_path / "scan"
    add_dir.mkdir(exist_ok=True)
    (add_dir / PHASE_B_SOURCE_PDF_REL).write_bytes(b"%PDF-1.4")
    blackboard_path = add_dir / PHASE_B_BLACKBOARD_REL
    blackboard_path.parent.mkdir(parents=True, exist_ok=True)
    blackboard_path.write_text(
        json.dumps(
            {
                "page_count": 20,
                "document_profile": {
                    "is_scanned": is_scanned,
                    "category": ["OTHER"],
                    "category_label": "Scanned Book",
                    "routing_category": routing_category or "generic",
                    "language": "en",
                    "header_y": 0.06,
                    "footer_y": 0.95,
                },
                "page_features": [
                    {
                        "page": page,
                        "raw_text_length": 0 if is_scanned else 100,
                        "text_density": 0.0 if is_scanned else 0.1,
                        "image_coverage": 1.0 if is_scanned else 0.0,
                        "image_count": 1 if is_scanned else 0,
                        "table_count": 0,
                        "drawings_count": 0,
                        "orientation": "portrait",
                        "width": 600.0,
                        "height": 800.0,
                        "has_asset": is_scanned,
                        "is_blank_like": False,
                    }
                    for page in range(1, 21)
                ],
                "page_labels": [
                    {"page": page, "kind": "normal", "evidence": {}}
                    for page in range(1, 21)
                ],
                "doc_stats": {"page_count": 20},
                # These TOC contracts resume an M0 whose asset probe completed.
                "global_signals": {"assets_probed": True},
                "page_full_text_bands": {
                    "14": {
                        "lines": [
                            {
                                "text": "CONTENTS",
                                "region": "header",
                                "line_index": 0,
                            }
                        ]
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    return str(add_dir)


def test_resume_scanned_injects_visual_page_query(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_query(
        db,
        *,
        namespace,
        document_id,
        job_result_id,
        queries,
        per_keyword_top_k=3,
        start_page=None,
        end_page=None,
    ):
        captured["namespace"] = namespace
        captured["document_id"] = document_id
        captured["job_result_id"] = job_result_id
        captured["queries"] = list(queries)
        captured["per_keyword_top_k"] = per_keyword_top_k
        captured["range"] = (start_page, end_page)
        captured["db"] = db
        return {14, 15}

    def fake_toc(self) -> None:
        query = self.ctx.settings[VISUAL_PAGE_QUERY_SETTING]
        captured["injected"] = sorted(
            query(["chapter begin: Intro"], start_page=5, end_page=20)
        )

    @contextmanager
    def fake_db_context():
        yield SimpleNamespace()

    page_embedding_index_mod = _live_page_embedding_index()
    import app.services.page_memory.scope_enrichment_service as scope_enrichment
    import app.services.document_agent.coordinator as coordinator_mod
    import app.services.document_parser.profiling.doc_profiler as doc_profiler

    monkeypatch.setattr(
        page_embedding_index_mod, "query_visual_candidate_pages", fake_query
    )
    monkeypatch.setattr(scope_enrichment, "get_sync_db_context", fake_db_context)
    monkeypatch.setattr(
        coordinator_mod.ProfileCoordinator, "_ensure_toc_profile", fake_toc
    )
    monkeypatch.setattr(
        coordinator_mod.ProfileCoordinator,
        "run_anatomy",
        lambda self: SimpleNamespace(),
    )
    monkeypatch.setattr(
        doc_profiler, "_map_toc_profile", lambda _coordinator: SimpleNamespace()
    )

    add_dir = _write_m0_workspace(tmp_path, is_scanned=True)
    _resume_profile_from_m0_workspace(
        add_dir=add_dir,
        target=_target(),
        job_result_id="jr_scan",
    )
    assert captured["document_id"] == "doc_scan"
    assert captured["job_result_id"] == "jr_scan"
    assert captured["namespace"] == "default"
    assert captured["per_keyword_top_k"] == 3
    assert captured["queries"] == ["chapter begin: Intro"]
    assert captured["range"] == (5, 20)
    assert captured["injected"] == [14, 15]


def test_resume_born_digital_skips_visual_candidate_query_until_after_coarse(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called: list[str] = []
    injected: list[bool] = []

    def fail_if_queried(*_args: object, **_kwargs: object) -> set[int]:
        raise AssertionError(
            "Electronic PDF has no M0 page embeddings; must not query before coarse publish"
        )

    def fake_toc(self) -> None:
        called.append("toc")
        injected.append(VISUAL_PAGE_QUERY_SETTING in self.ctx.settings)

    page_embedding_index_mod = _live_page_embedding_index()
    import app.services.document_agent.coordinator as coordinator_mod
    import app.services.document_parser.profiling.doc_profiler as doc_profiler

    monkeypatch.setattr(
        page_embedding_index_mod, "query_visual_candidate_pages", fail_if_queried
    )
    monkeypatch.setattr(
        coordinator_mod.ProfileCoordinator, "_ensure_toc_profile", fake_toc
    )
    monkeypatch.setattr(
        coordinator_mod.ProfileCoordinator,
        "run_anatomy",
        lambda self: SimpleNamespace(),
    )
    monkeypatch.setattr(
        doc_profiler, "_map_toc_profile", lambda _coordinator: SimpleNamespace()
    )

    add_dir = _write_m0_workspace(tmp_path, is_scanned=False)
    _resume_profile_from_m0_workspace(
        add_dir=add_dir,
        target=_target(),
        job_result_id="jr_native",
    )
    assert called == ["toc"]
    assert injected == [False]


def test_resume_legacy_scanned_routing_injects_visual_page_query(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An M0 profile persisted with the old ``scanned`` routing still resumes as scanned."""
    called: list[str] = []
    injected: list[int] = []

    def fake_query(*_args: object, **_kwargs: object) -> set[int]:
        called.append("query")
        return {4, 5}

    def fake_toc(self) -> None:
        called.append("toc")
        injected.extend(sorted(self.ctx.settings[VISUAL_PAGE_QUERY_SETTING](["contents"])))

    @contextmanager
    def fake_db_context():
        yield SimpleNamespace()

    page_embedding_index_mod = _live_page_embedding_index()
    import app.services.page_memory.scope_enrichment_service as scope_enrichment
    import app.services.document_agent.coordinator as coordinator_mod
    import app.services.document_parser.profiling.doc_profiler as doc_profiler

    monkeypatch.setattr(
        page_embedding_index_mod, "query_visual_candidate_pages", fake_query
    )
    monkeypatch.setattr(scope_enrichment, "get_sync_db_context", fake_db_context)
    monkeypatch.setattr(
        coordinator_mod.ProfileCoordinator, "_ensure_toc_profile", fake_toc
    )
    monkeypatch.setattr(
        coordinator_mod.ProfileCoordinator,
        "run_anatomy",
        lambda self: SimpleNamespace(),
    )
    monkeypatch.setattr(
        doc_profiler, "_map_toc_profile", lambda _coordinator: SimpleNamespace()
    )

    add_dir = _write_m0_workspace(
        tmp_path,
        is_scanned=False,
        routing_category="scanned",
    )
    _resume_profile_from_m0_workspace(
        add_dir=add_dir,
        target=_target(),
        job_result_id="jr_routing_scan",
    )
    assert called == ["toc", "query"]
    assert injected == [4, 5]


def test_query_visual_candidate_pages_unions_per_keyword_top3(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shared.core.config import settings

    page_embedding_index_mod = _live_page_embedding_index()
    monkeypatch.setattr(settings, "VISUAL_RETRIEVAL_ENABLED", True)
    monkeypatch.setattr(
        page_embedding_index_mod,
        "embed_query",
        lambda text, **_kw: [float(len(text)), 0.0],
    )

    pages_by_call = [[14, 15, 16], [15, 17, 18]]

    class _Rows:
        def __init__(self, pages: list[int]) -> None:
            self._pages = pages

        def all(self) -> list[int]:
            return list(self._pages)

    class _Session:
        def __init__(self) -> None:
            self.statements: list[object] = []

        def scalars(self, statement: object) -> _Rows:
            self.statements.append(statement)
            return _Rows(pages_by_call[len(self.statements) - 1])

    db = _Session()
    pages = page_embedding_index_mod.query_visual_candidate_pages(
        db,  # type: ignore[arg-type]
        namespace="default",
        document_id="doc_scan",
        job_result_id="jr_scan",
        queries=["contents", "目录"],
    )
    compiled = str(db.statements[0])
    assert pages == {14, 15, 16, 17, 18}
    assert len(db.statements) == 2
    assert "cosine_distance" in compiled or "<=>" in compiled
    assert "document_page_embeddings" in compiled


def test_query_visual_candidate_pages_filters_by_page_range(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shared.core.config import settings

    page_embedding_index_mod = _live_page_embedding_index()
    monkeypatch.setattr(settings, "VISUAL_RETRIEVAL_ENABLED", True)
    monkeypatch.setattr(
        page_embedding_index_mod,
        "embed_query",
        lambda text, **_kw: [float(len(text)), 0.0],
    )

    class _Session:
        def __init__(self) -> None:
            self.statements: list[object] = []

        def scalars(self, statement: object) -> SimpleNamespace:
            self.statements.append(statement)
            return SimpleNamespace(all=lambda: [21])

    ranged = _Session()
    page_embedding_index_mod.query_visual_candidate_pages(
        ranged,  # type: ignore[arg-type]
        namespace="default",
        document_id="doc_scan",
        job_result_id="jr_scan",
        queries=["chapter begin: Intro"],
        start_page=20,
        end_page=40,
    )
    whole = _Session()
    page_embedding_index_mod.query_visual_candidate_pages(
        whole,  # type: ignore[arg-type]
        namespace="default",
        document_id="doc_scan",
        job_result_id="jr_scan",
        queries=["chapter begin: Intro"],
    )
    ranged_sql = str(ranged.statements[0])
    whole_sql = str(whole.statements[0])
    assert "page_num >=" in ranged_sql
    assert "page_num <=" in ranged_sql
    assert "page_num >=" not in whole_sql
    assert "page_num <=" not in whole_sql


def test_query_visual_candidate_pages_disabled_returns_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from shared.core.config import settings

    page_embedding_index_mod = _live_page_embedding_index()
    monkeypatch.setattr(settings, "VISUAL_RETRIEVAL_ENABLED", False)
    pages = page_embedding_index_mod.query_visual_candidate_pages(
        SimpleNamespace(),  # type: ignore[arg-type]
        namespace="default",
        document_id="doc_scan",
        job_result_id="jr_scan",
        queries=["contents"],
    )
    assert pages == set()
