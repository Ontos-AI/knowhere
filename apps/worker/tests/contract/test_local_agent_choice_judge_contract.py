"""In a local-agent job the choice judges ask the text model alone.

The Luna gateway is a cloud service; a local job has no access to it.
"""

from __future__ import annotations

import os

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("TMP_PATH", "/tmp/knowhere-test")
os.environ.setdefault("S3_BUCKET_NAME", "test-uploads")
os.environ.setdefault("S3_ACCESS_KEY_ID", "test")
os.environ.setdefault("S3_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("S3_TEMP_PATH", "/tmp")

from collections.abc import Iterator

import pytest

from app.services.document_parser.formats.excel import luna_decisions
from app.services.document_parser.formats.media import chapters
from app.services.document_parser.support.choice_judge import (
    FallbackChoiceJudge,
    GatewayLunaJudge,
    TextLlmChoiceJudge,
)
from shared.services.ai.local_agent import job_scope
from shared.services.ai.local_agent import pool as pool_module


@pytest.fixture
def local_job(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(pool_module, "cancel_pool_task", lambda task_id: None)
    job_scope.init_local_agent_job({"model_executor": "local_agent"})
    try:
        yield
    finally:
        job_scope.cleanup_local_agent_job()


def test_cloud_jobs_keep_luna() -> None:
    assert isinstance(luna_decisions._default_judge(), GatewayLunaJudge)
    assert isinstance(chapters._default_boundary_judge(), FallbackChoiceJudge)


@pytest.mark.usefixtures("local_job")
def test_local_jobs_ask_the_text_model() -> None:
    region_judge = luna_decisions._default_judge()
    assert isinstance(region_judge, TextLlmChoiceJudge)
    assert region_judge._usage_task == luna_decisions.REGION_CHOICE_USAGE_TASK

    boundary_judge = chapters._default_boundary_judge()
    assert isinstance(boundary_judge, TextLlmChoiceJudge)
    assert boundary_judge._usage_task == chapters.CHAPTER_BOUNDARY_USAGE_TASK
