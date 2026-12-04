"""Exercise bounded Worker diagnostics and the production indexing limit."""

import os
import time
from pathlib import Path

import pytest
from app.services.document_parser.formats.pdf import pymupdf_subprocess
from loguru import logger
from pydantic import ValidationError

from shared.core.config.publication import PublicationConfig
from shared.services.worker_cpu import WorkerCpuSample


def test_production_indexing_limit_accepts_two_million_work_units() -> None:
    config = PublicationConfig(KNOWHERE_INDEXING_MAXIMUM_UNIT_CHARACTERS=2_097_152)
    assert config.KNOWHERE_INDEXING_MAXIMUM_UNIT_CHARACTERS == 2_097_152
    with pytest.raises(ValidationError):
        PublicationConfig(KNOWHERE_INDEXING_MAXIMUM_UNIT_CHARACTERS=2_097_153)


def test_cpu_pressure_uses_counter_deltas_and_task_capacity(tmp_path: Path) -> None:
    (tmp_path / "cpu.stat").write_text(
        "usage_usec 10900000\nnr_throttled 14\nthrottled_usec 450000\n"
    )
    (tmp_path / "cpu.max").write_text("max 100000\n")
    sample = WorkerCpuSample.read(tmp_path)
    assert sample is not None
    previous = WorkerCpuSample(sample.sampled_at - 5, 1, 10, 0.2, None)

    assert sample.since(previous, 2) == {
        "cpu_sample_seconds": 5,
        "cpu_cores_used": 1.98,
        "cpu_throttled_periods": 4,
        "cpu_throttled_ms": 250,
        "cpu_capacity_cores": 2,
        "cpu_utilization_percent": 99,
    }


@pymupdf_subprocess.worker
def _sleep_in_child(_queue: object) -> None:
    time.sleep(5)


def test_pymupdf_timeout_keeps_job_context_after_pool_handoff() -> None:
    captured: list[dict[str, object]] = []
    sink = logger.add(lambda message: captured.append(dict(message.record["extra"])))
    try:
        with logger.contextualize(job_id="job_observation_contract"):
            with pytest.raises(pymupdf_subprocess.TimeoutException):
                pymupdf_subprocess.run_in_child_process(_sleep_in_child, timeout=2)
    finally:
        logger.remove(sink)

    matching = [record for record in captured if record.get("event") == "worker.pymupdf_timeout"]
    assert len(matching) == 1
    assert matching[0]["job_id"] == "job_observation_contract"
    assert matching[0]["pymupdf_function"] == "_sleep_in_child"
    assert matching[0]["child_timeout_seconds"] == 2
    assert "pymupdf_queue_wait_ms" in matching[0]
    assert "child_cpu_ms" in matching[0]


@pymupdf_subprocess.worker
def _report_niceness_in_child(queue: object) -> None:
    deadline = time.process_time() + 0.2
    while time.process_time() < deadline:
        pass
    queue.put({"ok": True, "niceness": os.nice(0)})  # type: ignore[attr-defined]


def test_pymupdf_child_runs_below_worker_priority_and_reports_its_cpu() -> None:
    captured: list[dict[str, object]] = []
    sink = logger.add(lambda message: captured.append(dict(message.record["extra"])))
    try:
        result = pymupdf_subprocess.run_in_child_process(_report_niceness_in_child, timeout=30)
    finally:
        logger.remove(sink)

    assert result == {
        "ok": True,
        "niceness": os.nice(0) + pymupdf_subprocess.CHILD_NICE_INCREMENT,
    }
    done = [record for record in captured if "child_elapsed_ms" in record]
    assert len(done) == 1
    assert int(done[0]["child_cpu_ms"]) >= 200  # type: ignore[arg-type]
