from __future__ import annotations

from pathlib import Path

import pytest
from pytest import MonkeyPatch


def test_should_require_main_worker_and_visibility_recovery_heartbeats(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    from shared.services import worker_health

    worker_heartbeat_path = tmp_path / "worker.json"
    recovery_heartbeat_path = tmp_path / "visibility-recovery.json"
    monkeypatch.setattr(worker_health, "HEARTBEAT_PATH", worker_heartbeat_path)
    monkeypatch.setattr(
        worker_health,
        "VISIBILITY_RECOVERY_HEARTBEAT_PATH",
        recovery_heartbeat_path,
    )
    worker_health.write_worker_heartbeat()
    worker_health.write_visibility_recovery_heartbeat()
    worker_health.assert_worker_healthy()

    recovery_heartbeat_path.unlink()

    with pytest.raises(SystemExit, match="Visibility recovery heartbeat file not found"):
        worker_health.assert_worker_healthy()


def test_should_remove_visibility_recovery_heartbeat(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    from shared.services import worker_health

    recovery_heartbeat_path = tmp_path / "visibility-recovery.json"
    monkeypatch.setattr(
        worker_health,
        "VISIBILITY_RECOVERY_HEARTBEAT_PATH",
        recovery_heartbeat_path,
    )

    worker_health.write_visibility_recovery_heartbeat()
    worker_health.remove_visibility_recovery_heartbeat()

    assert not recovery_heartbeat_path.exists()


def test_should_reject_a_stale_visibility_recovery_heartbeat(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    from shared.services import worker_health

    worker_heartbeat_path: Path = tmp_path / "worker.json"
    recovery_heartbeat_path: Path = tmp_path / "visibility-recovery.json"
    monkeypatch.setattr(worker_health, "HEARTBEAT_PATH", worker_heartbeat_path)
    monkeypatch.setattr(
        worker_health,
        "VISIBILITY_RECOVERY_HEARTBEAT_PATH",
        recovery_heartbeat_path,
    )
    monkeypatch.setattr(
        worker_health,
        "HEARTBEAT_STALE_AFTER_SECONDS",
        worker_health.VISIBILITY_RECOVERY_HEARTBEAT_STALE_AFTER_SECONDS + 2,
    )

    worker_health.write_worker_heartbeat()
    worker_health.write_visibility_recovery_heartbeat()
    recovery_mtime: float = recovery_heartbeat_path.stat().st_mtime
    stale_time: float = (
        recovery_mtime
        + worker_health.VISIBILITY_RECOVERY_HEARTBEAT_STALE_AFTER_SECONDS
        + 1
    )
    monkeypatch.setattr(worker_health.time, "time", lambda: stale_time)

    with pytest.raises(SystemExit, match="Visibility recovery heartbeat stale"):
        worker_health.assert_worker_healthy()


def test_runtime_pressure_reports_the_worst_delay_since_the_last_warning(
    monkeypatch: MonkeyPatch,
) -> None:
    from loguru import logger

    from shared.services import worker_health

    # Seconds the loop wakes late on each heartbeat: one warning at once, then a
    # 20 s stall inside the rate-limit window that the next warning must carry.
    delays = [3.0, 20.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0]
    clock = {"now": 0.0, "beat": 0}

    def sleep(seconds: float) -> None:
        beat = clock["beat"]
        clock["now"] += seconds + delays[beat]
        clock["beat"] = beat + 1
        if clock["beat"] == len(delays):
            worker_health._heartbeat_stop_event.set()

    monkeypatch.setattr(worker_health, "write_worker_heartbeat", lambda: None)
    monkeypatch.setattr(worker_health.WorkerCpuSample, "read", classmethod(lambda cls: None))
    monkeypatch.setattr(worker_health.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(worker_health.gevent, "sleep", sleep)
    captured: list[dict[str, object]] = []
    sink = logger.add(lambda message: captured.append(dict(message.record["extra"])))
    worker_health._heartbeat_stop_event.clear()
    try:
        worker_health._heartbeat_loop()
    finally:
        logger.remove(sink)
        worker_health._heartbeat_stop_event.clear()

    warnings = [record for record in captured if record.get("event") == "worker.runtime_pressure"]
    assert [record["max_gevent_delay_ms"] for record in warnings] == [3000, 20000]
    assert warnings[1]["gevent_delay_ms"] == 0
