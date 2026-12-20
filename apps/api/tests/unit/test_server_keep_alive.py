import runpy
from pathlib import Path
from typing import Any

import pytest
import uvicorn

_API_ENTRYPOINT: Path = Path(__file__).resolve().parents[2] / "main.py"
_LOAD_BALANCER_IDLE_TIMEOUT_SECONDS: int = 120


def test_server_keeps_idle_connections_longer_than_the_load_balancer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server_options: dict[str, Any] = {}

    def capture_server_options(_app: object, **options: Any) -> None:
        server_options.update(options)

    monkeypatch.setattr(uvicorn, "run", capture_server_options)

    runpy.run_path(str(_API_ENTRYPOINT), run_name="__main__")

    # Uvicorn's own default is 5 seconds, so a missing option must fail here.
    assert (
        server_options.get("timeout_keep_alive", 5)
        > _LOAD_BALANCER_IDLE_TIMEOUT_SECONDS
    )
