"""The claim protocol Hipo's knowhere-tasks takes agent turns from, over real HTTP."""

from __future__ import annotations

import json
import os
import socket
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("TMP_PATH", "/tmp/knowhere-test")
os.environ.setdefault("S3_BUCKET_NAME", "test-uploads")
os.environ.setdefault("S3_ACCESS_KEY_ID", "test")
os.environ.setdefault("S3_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("S3_TEMP_PATH", "/tmp")

import pytest

from shared.services.ai.local_agent import task_server
from shared.services.ai.local_agent.host import (
    AgentCrashedError,
    AgentHostError,
    AgentQuotaExhaustedError,
    AgentReplyError,
    AgentSignInError,
    AgentTimeoutError,
    AgentTurn,
    AgentUnavailableError,
    Deadline,
)
from shared.services.ai.local_agent.task_server import AgentTaskServer
from shared.services.ai.model_call import ModelImage

_KEY = "service-key"


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@pytest.fixture
def server() -> Iterator[AgentTaskServer]:
    serving = AgentTaskServer(_free_port(), _KEY)
    try:
        yield serving
    finally:
        serving.close()


def _post(server: AgentTaskServer, action: str, body: dict[str, Any], *, key: str = _KEY) -> tuple[int, Any]:
    port = server._server.server_address[1]
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}/agent-tasks/v1/{action}",
        data=json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as error:
        return error.code, None


def _run_async(call: Callable[[], AgentTurn]) -> dict[str, Any]:
    outcome: dict[str, Any] = {}

    def run() -> None:
        try:
            outcome["turn"] = call()
        except BaseException as error:
            outcome["error"] = error

    thread = threading.Thread(target=run)
    thread.start()
    outcome["thread"] = thread
    return outcome


def _claim(server: AgentTaskServer) -> dict[str, Any]:
    status, claim = _post(server, "claim", {"hosts": ["codex"], "waitMs": 5000})
    assert status == 200 and claim["status"] == "ready"
    return claim


def test_a_claim_with_nothing_queued_answers_none(server: AgentTaskServer) -> None:
    started = time.monotonic()
    assert _post(server, "claim", {"hosts": ["codex"], "waitMs": 100}) == (200, {"status": "none"})
    assert time.monotonic() - started >= 0.1


def test_a_turn_goes_out_as_the_protocol_says_and_its_first_outcome_stands(
    server: AgentTaskServer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    image_file = tmp_path / "page.png"
    image_file.write_bytes(b"\x89PNG\r\n\x1a\n")
    monkeypatch.chdir(tmp_path)
    schema = {"type": "array", "items": {"type": "string"}}
    running = _run_async(lambda: server.run(
        ["find it", ModelImage.from_path("page.png"), ModelImage(url="data:image/png;base64,AAAA")],
        schema,
        Deadline(30),
    ))
    claim = _claim(server)
    assert claim["leaseMs"] == 30_000
    request = claim["request"]
    assert request["parts"] == [
        {"type": "text", "text": "find it"},
        # A relative path goes out absolute: Hipo runs in another directory.
        {"type": "image", "path": str(image_file.resolve())},
        {"type": "image", "url": "data:image/png;base64,AAAA"},
    ]
    assert request["outputSchema"] == schema
    assert 0 < request["remainingMs"] <= 30_000

    assert _post(server, "renew", {"taskId": claim["taskId"]}) == (200, {"leaseMs": 30_000})
    ok = {"ok": {"text": '["a"]', "usage": {"input": 5, "output": 2, "total": 7}, "model": "gpt-x"}}
    assert _post(server, "result", {"taskId": claim["taskId"], "outcome": ok}) == (200, {})
    running["thread"].join(timeout=5)
    assert running["turn"] == AgentTurn(
        text='["a"]',
        usage={"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
        model="gpt-x",
    )
    # The first outcome stands; the turn is no longer anyone's.
    assert _post(server, "result", {"taskId": claim["taskId"], "outcome": ok})[0] == 410
    assert _post(server, "renew", {"taskId": claim["taskId"]})[0] == 410


def test_a_free_text_call_has_no_schema(server: AgentTaskServer) -> None:
    running = _run_async(lambda: server.run(["hello"], None, Deadline(30)))
    claim = _claim(server)
    assert "outputSchema" not in claim["request"]
    _post(server, "result", {"taskId": claim["taskId"], "outcome": {"ok": {"text": "hi", "usage": {}}}})
    running["thread"].join(timeout=5)
    assert running["turn"].text == "hi" and running["turn"].model is None


@pytest.mark.parametrize(
    ("kind", "raised"),
    [
        ("sign_in", AgentSignInError),
        ("timeout", AgentTimeoutError),
        ("crashed", AgentCrashedError),
        ("reply", AgentReplyError),
        ("unavailable", AgentUnavailableError),
    ],
)
def test_a_failure_kind_becomes_its_error(server: AgentTaskServer, kind: str, raised: type[Exception]) -> None:
    running = _run_async(lambda: server.run(["q"], None, Deadline(30)))
    claim = _claim(server)
    failed = {"failed": {"kind": kind, "message": "what happened"}}
    assert _post(server, "result", {"taskId": claim["taskId"], "outcome": failed})[0] == 200
    running["thread"].join(timeout=5)
    assert type(running["error"]) is raised
    assert "what happened" in str(running["error"])


def test_a_used_up_quota_carries_its_reset_time(server: AgentTaskServer) -> None:
    running = _run_async(lambda: server.run(["q"], None, Deadline(30)))
    claim = _claim(server)
    failed = {"failed": {"kind": "quota_exhausted", "message": "limit", "resetsAt": 1_900_000_000}}
    _post(server, "result", {"taskId": claim["taskId"], "outcome": failed})
    running["thread"].join(timeout=5)
    assert isinstance(running["error"], AgentQuotaExhaustedError)
    assert running["error"].resets_at == 1_900_000_000.0


def test_an_unknown_outcome_is_refused_and_the_turn_keeps_waiting(server: AgentTaskServer) -> None:
    running = _run_async(lambda: server.run(["q"], None, Deadline(30)))
    claim = _claim(server)
    bad = {"failed": {"kind": "made_up", "message": "?"}}
    assert _post(server, "result", {"taskId": claim["taskId"], "outcome": bad})[0] == 400
    assert _post(server, "result", {"taskId": claim["taskId"], "outcome": {}})[0] == 400
    ok = {"ok": {"text": "fine", "usage": {}}}
    assert _post(server, "result", {"taskId": claim["taskId"], "outcome": ok})[0] == 200
    running["thread"].join(timeout=5)
    assert running["turn"].text == "fine"


def test_an_unrenewed_lease_is_a_crash_and_a_late_outcome_is_gone(
    server: AgentTaskServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(task_server, "LEASE_SECONDS", 0.2)
    running = _run_async(lambda: server.run(["q"], None, Deadline(30)))
    claim = _claim(server)
    running["thread"].join(timeout=5)
    assert isinstance(running["error"], AgentCrashedError)
    late = {"ok": {"text": "late", "usage": {}}}
    assert _post(server, "result", {"taskId": claim["taskId"], "outcome": late})[0] == 410


def test_renewals_keep_a_lease(server: AgentTaskServer, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(task_server, "LEASE_SECONDS", 0.3)
    running = _run_async(lambda: server.run(["q"], None, Deadline(30)))
    claim = _claim(server)
    for _ in range(4):
        time.sleep(0.15)
        assert _post(server, "renew", {"taskId": claim["taskId"]})[0] == 200
    _post(server, "result", {"taskId": claim["taskId"], "outcome": {"ok": {"text": "kept", "usage": {}}}})
    running["thread"].join(timeout=5)
    assert running["turn"].text == "kept"


def test_a_turn_nobody_claims_means_no_agent_is_available(server: AgentTaskServer) -> None:
    with pytest.raises(AgentUnavailableError, match="knowhere-tasks"):
        server.run(["q"], None, Deadline(0.2))
    # It is no longer offered.
    assert _post(server, "claim", {"hosts": ["codex"], "waitMs": 50}) == (200, {"status": "none"})


def test_requests_need_the_service_key(server: AgentTaskServer) -> None:
    assert _post(server, "claim", {"hosts": ["codex"], "waitMs": 0}, key="wrong")[0] == 401
    assert _post(server, "unknown", {})[0] == 404


def test_closing_fails_a_waiting_turn(server: AgentTaskServer) -> None:
    running = _run_async(lambda: server.run(["q"], None, Deadline(30)))
    _claim(server)
    server.close()
    running["thread"].join(timeout=5)
    assert isinstance(running["error"], AgentHostError)
    with pytest.raises(AgentHostError):
        server.run(["q"], None, Deadline(30))


def test_the_descriptor_names_the_port_and_key(tmp_path: Path) -> None:
    port = _free_port()
    descriptor = tmp_path / "tasks.json"
    descriptor.write_text(json.dumps({"port": port, "serviceKey": _KEY}))
    serving = AgentTaskServer.from_descriptor(descriptor)
    try:
        assert serving._server.server_address == ("127.0.0.1", port)
        assert _post(serving, "claim", {"hosts": ["codex"], "waitMs": 0}) == (200, {"status": "none"})
    finally:
        serving.close()
