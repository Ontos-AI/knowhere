"""The local agent behind ``call_model``: job scope, agent pool and port, with a fake runner."""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("TMP_PATH", "/tmp/knowhere-test")
os.environ.setdefault("S3_BUCKET_NAME", "test-uploads")
os.environ.setdefault("S3_ACCESS_KEY_ID", "test")
os.environ.setdefault("S3_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("S3_TEMP_PATH", "/tmp")

import pytest
from jsonschema import Draft7Validator

from shared.core.exceptions.domain_exceptions import LLMServiceException
from shared.services.ai import model_call
from shared.services.ai.local_agent import job_scope, pool as pool_module, port
from shared.services.ai.local_agent.host import (
    AgentCrashedError,
    AgentPart,
    AgentQuotaExhaustedError,
    AgentTimeoutError,
    AgentUnavailableError,
    AgentTurn,
    Deadline,
)
from shared.services.ai.local_agent.pool import (
    AgentPool,
    AgentPoolConfig,
    AgentReply,
    AgentRequest,
)
from shared.services.ai.model_call import ModelImage, ModelRequest, object_schema
from shared.services.ai.prompt_service import build_output_schema

_CONFIG = AgentPoolConfig(
    size=1,
    idle_shutdown=5.0,
    request_timeout=5.0,
    shutdown_grace=1.0,
    quota_probe_interval=0.05,
)
_USAGE = {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3}

Script = Callable[[list[AgentPart]], str]


class _FakeRunner:
    """Answers each turn with the next step of its script: text, a function of the parts, or an error."""

    def __init__(self, script: list[Any]) -> None:
        self.script = script
        self.sent: list[list[AgentPart]] = []
        self.schemas: list[Mapping[str, Any] | None] = []
        self.closed = False

    def run(
        self,
        parts: Sequence[AgentPart],
        output_schema: Mapping[str, Any] | None,
        deadline: Deadline,
    ) -> AgentTurn:
        self.sent.append(list(parts))
        self.schemas.append(output_schema)
        step = self.script.pop(0)
        if isinstance(step, BaseException):
            raise step
        text = step(list(parts)) if callable(step) else step
        return AgentTurn(text=text, usage=dict(_USAGE), model="fake-model")

    def close(self) -> None:
        self.closed = True


def _request(
    text: str,
    *,
    task_id: str = "task",
    schema: dict[str, Any] | None = None,
) -> AgentRequest:
    return AgentRequest(
        task_id=task_id,
        parts=[text],
        output_schema=schema,
        timeout=None,
    )


def _submit_async(pool: AgentPool, request: AgentRequest) -> dict[str, Any]:
    outcome: dict[str, Any] = {}

    def run() -> None:
        try:
            outcome["reply"] = pool.submit(request)
        except Exception as error:
            outcome["error"] = error

    thread = threading.Thread(target=run)
    thread.start()
    outcome["thread"] = thread
    return outcome


# ── job scope ────────────────────────────────────────────────────────────────


def test_only_a_local_agent_job_is_registered(monkeypatch: pytest.MonkeyPatch) -> None:
    cancelled: list[str] = []
    monkeypatch.setattr(pool_module, "cancel_pool_task", cancelled.append)

    assert job_scope.init_local_agent_job({}) is None
    assert job_scope.current_local_agent_job() is None

    job = job_scope.init_local_agent_job({"model_executor": "local_agent"})
    try:
        assert job_scope.current_local_agent_job() == job
        assert job_scope.runs_on_local_agent()
    finally:
        job_scope.cleanup_local_agent_job()
    assert job_scope.current_local_agent_job() is None
    assert job is not None and cancelled == [job.task_id]


def test_an_unknown_model_executor_is_rejected() -> None:
    with pytest.raises(ValueError):
        job_scope.init_local_agent_job({"model_executor": "elsewhere"})


# ── pool ─────────────────────────────────────────────────────────────────────


def test_a_reply_comes_back_and_shutdown_closes_the_runner() -> None:
    runner = _FakeRunner(["plain answer"])
    pool = AgentPool(runner, _CONFIG)
    try:
        reply = pool.submit(_request("question"))
    finally:
        pool.shutdown()
    assert reply.content == "plain answer"
    assert reply.usage == _USAGE
    assert reply.model == "fake-model"
    assert runner.sent == [["question"]]
    assert runner.closed


def test_a_schema_reply_is_validated_and_repaired_once() -> None:
    schema = object_schema({"answer": {"type": "string", "enum": ["text", "image"]}})
    runner = _FakeRunner(['{"answer": "photo"}', '```json\n{"answer": "image"}\n```'])
    pool = AgentPool(runner, _CONFIG)
    try:
        reply = pool.submit(_request("judge", schema=schema))
    finally:
        pool.shutdown()
    assert json.loads(reply.content) == {"answer": "image"}
    assert reply.usage["total_tokens"] == 2 * _USAGE["total_tokens"]
    # The repair is a new turn: its one prompt carries the reply to fix.
    [repair_prompt] = runner.sent[1]
    assert isinstance(repair_prompt, str) and "photo" in repair_prompt
    # The request turn and the repair turn both carry the request's schema.
    assert runner.schemas == [schema, schema]


def test_a_reply_still_wrong_after_the_repair_fails() -> None:
    schema = object_schema({"answer": {"type": "string"}})
    runner = _FakeRunner(["no json", "still no json"])
    pool = AgentPool(runner, _CONFIG)
    try:
        with pytest.raises(LLMServiceException):
            pool.submit(_request("judge", schema=schema))
    finally:
        pool.shutdown()
    assert len(runner.sent) == 2


def test_a_crash_is_run_once_more() -> None:
    runner = _FakeRunner([AgentCrashedError("gone"), "second try"])
    pool = AgentPool(runner, _CONFIG)
    try:
        reply = pool.submit(_request("question"))
    finally:
        pool.shutdown()
    assert reply.content == "second try"
    assert runner.sent == [["question"], ["question"]]


def test_a_second_crash_fails_the_request() -> None:
    runner = _FakeRunner([AgentCrashedError("gone"), AgentCrashedError("gone again")])
    pool = AgentPool(runner, _CONFIG)
    try:
        with pytest.raises(LLMServiceException):
            pool.submit(_request("question"))
    finally:
        pool.shutdown()


def test_a_timeout_fails_only_its_request() -> None:
    runner = _FakeRunner([AgentTimeoutError("slow"), "next"])
    pool = AgentPool(runner, _CONFIG)
    try:
        with pytest.raises(LLMServiceException):
            pool.submit(_request("slow question"))
        assert pool.submit(_request("next question")).content == "next"
    finally:
        pool.shutdown()


def test_used_up_quota_pauses_and_the_request_runs_after_the_probe_wait() -> None:
    runner = _FakeRunner([AgentQuotaExhaustedError(resets_at=None), "after the pause"])
    pool = AgentPool(runner, _CONFIG)
    started = time.monotonic()
    try:
        reply = pool.submit(_request("question"))
    finally:
        pool.shutdown()
    assert reply.content == "after the pause"
    assert time.monotonic() - started >= _CONFIG.quota_probe_interval


def test_requests_run_in_the_order_they_came() -> None:
    gate = threading.Event()
    order: list[str] = []

    def blocking(parts: list[AgentPart]) -> str:
        gate.wait()
        return "first"

    def recording(parts: list[AgentPart]) -> str:
        order.append(str(parts[0]))
        return "ok"

    runner = _FakeRunner([blocking, *([recording] * 5)])
    pool = AgentPool(runner, _CONFIG)
    try:
        first = _submit_async(pool, _request("hold"))
        while not runner.sent:
            time.sleep(0.01)
        waiting = []
        for name in ("r1", "r2", "r3", "r4", "r5"):
            waiting.append(_submit_async(pool, _request(name)))
            while len(pool._queue) < len(waiting):
                time.sleep(0.01)
        gate.set()
        for outcome in [first, *waiting]:
            outcome["thread"].join(timeout=5)
    finally:
        pool.shutdown()
    assert order == ["r1", "r2", "r3", "r4", "r5"]


def test_cancelling_a_task_drops_only_its_own_queued_requests() -> None:
    gate = threading.Event()

    def blocking(parts: list[AgentPart]) -> str:
        gate.wait()
        return "running"

    def echo(parts: list[AgentPart]) -> str:
        return f"{parts[0]} job"

    runner = _FakeRunner([blocking, echo, echo])
    pool = AgentPool(runner, _CONFIG)
    try:
        running = _submit_async(pool, _request("run", task_id="a1"))
        while not runner.sent:
            time.sleep(0.01)
        queued = _submit_async(pool, _request("queued", task_id="a1"))
        sibling = _submit_async(pool, _request("sibling", task_id="a2"))
        other = _submit_async(pool, _request("other", task_id="b1"))
        while len(pool._queue) < 3:
            time.sleep(0.01)
        pool.cancel_task("a1")
        queued["thread"].join(timeout=5)
        assert isinstance(queued.get("error"), LLMServiceException)
        gate.set()
        running["thread"].join(timeout=5)
        sibling["thread"].join(timeout=5)
        other["thread"].join(timeout=5)
    finally:
        pool.shutdown()
    # The running request finished, but its task was cancelled: its reply is discarded.
    assert isinstance(running.get("error"), LLMServiceException)
    # Another task of the same job is not cancelled with it.
    assert {sibling["reply"].content, other["reply"].content} == {"sibling job", "other job"}


def test_a_quota_hit_during_shutdown_fails_the_request() -> None:
    gate = threading.Event()

    def quota_after_gate(parts: list[AgentPart]) -> str:
        gate.wait()
        raise AgentQuotaExhaustedError(None)

    runner = _FakeRunner([quota_after_gate])
    pool = AgentPool(runner, _CONFIG)
    outcome = _submit_async(pool, _request("q"))
    while not runner.sent:
        time.sleep(0.01)
    closing = threading.Thread(target=pool.shutdown)
    closing.start()
    while not pool._closed:
        time.sleep(0.01)
    gate.set()
    outcome["thread"].join(timeout=5)
    closing.join(timeout=5)
    # Not requeued into a pool that runs nothing more: the caller gets an error.
    assert isinstance(outcome.get("error"), LLMServiceException)


def test_the_pool_needs_hipos_descriptor(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from shared.core.config import settings

    monkeypatch.setattr(settings, "AGENT_TASKS_DESCRIPTOR", None)
    with pytest.raises(LLMServiceException, match="AGENT_TASKS_DESCRIPTOR"):
        pool_module._task_server()
    monkeypatch.setattr(settings, "AGENT_TASKS_DESCRIPTOR", str(tmp_path / "tasks.json"))
    with pytest.raises(LLMServiceException, match="knowhere-tasks") as caught:
        pool_module._task_server()
    assert isinstance(caught.value.original_exception, AgentUnavailableError)
    (tmp_path / "tasks.json").write_text("{}")
    with pytest.raises(LLMServiceException, match="could not start"):
        pool_module._task_server()


def test_cancelling_without_a_pool_does_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pool_module, "_pool", None)
    pool_module.cancel_pool_task("task")
    assert pool_module._pool is None


# ── port and call_model ──────────────────────────────────────────────────────


def test_agent_parts_put_system_first_and_the_schema_last() -> None:
    image = ModelImage(url="data:image/png;base64,AAAA")
    schema = object_schema({"text": {"type": "string"}})
    parts = port.agent_parts(
        ModelRequest(
            usage_task="test.task",
            channel="vision",
            system="be brief",
            prompt=["look", image],
            output_schema=schema,
        )
    )
    assert parts[:3] == ["be brief", "look", image]
    assert parts[3] == port.schema_instruction(schema)


def test_call_model_goes_to_the_agent_in_a_local_job(monkeypatch: pytest.MonkeyPatch) -> None:
    submitted: list[AgentRequest] = []
    recorded: list[dict[str, Any]] = []

    class _Pool:
        def submit(self, request: AgentRequest) -> AgentReply:
            submitted.append(request)
            return AgentReply(content='{"a": 1}', usage=dict(_USAGE), model="m", duration_ms=7)

    monkeypatch.setattr(port, "get_agent_pool", lambda: _Pool())
    monkeypatch.setattr(
        port,
        "record_provider_usage",
        lambda usage, **kwargs: recorded.append({"usage": usage, **kwargs}),
    )
    monkeypatch.setattr(
        model_call,
        "_resolver",
        lambda channel: pytest.fail("a local job must not resolve a cloud model"),
    )
    monkeypatch.setattr(pool_module, "cancel_pool_task", lambda task_id: None)

    job = job_scope.init_local_agent_job({"model_executor": "local_agent"})
    try:
        reply = model_call.call_model(
            ModelRequest(
                usage_task="test.local",
                channel="text",
                prompt=["q"],
                timeout=9,
                json_mode=True,
                output_schema=object_schema({"a": {"type": "integer"}}),
            )
        )
    finally:
        job_scope.cleanup_local_agent_job()

    assert reply.json_value() == {"a": 1}
    assert job is not None and submitted[0].task_id == job.task_id
    assert submitted[0].timeout == 9.0
    assert recorded == [
        {"usage": _USAGE, "model": "m", "task": "test.local", "duration_ms": 7}
    ]


@pytest.mark.parametrize(
    ("failure", "unavailable"),
    [(AgentUnavailableError("no agent"), True), (AgentTimeoutError("slow"), False)],
)
def test_once_no_agent_is_available_a_jobs_calls_fail_at_once(
    monkeypatch: pytest.MonkeyPatch, failure: Exception, unavailable: bool
) -> None:
    runner = _FakeRunner([failure, "second answer"])
    pool = AgentPool(runner, _CONFIG)
    monkeypatch.setattr(port, "get_agent_pool", lambda: pool)
    monkeypatch.setattr(port, "record_provider_usage", lambda usage, **kwargs: None)
    job = job_scope.LocalAgentJob()
    request = ModelRequest(usage_task="test.local", channel="text", prompt=["q"])
    try:
        with pytest.raises(LLMServiceException):
            port.call_local_agent(request, job)
        assert (job.unavailable is failure) == unavailable
        if unavailable:
            with pytest.raises(LLMServiceException, match="no agent"):
                port.call_local_agent(request, job)
            assert len(runner.sent) == 1
        else:
            assert port.call_local_agent(request, job).content == "second answer"
    finally:
        pool.shutdown()


# ── output schemas ───────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("task", "paras"),
    [
        ("summary-full", {}),
        ("eval-headings", {}),
        ("eval-toc-headings", {}),
        ("page-memory-hierarchy", {}),
        ("page-memory-vlm-tag", {"skill_signal_fields": {"is_drawing_sheet": "boolean"}}),
        ("page-memory-vlm-title", {}),
        ("page-memory-node-summary", {}),
        ("transcribe", {}),
        ("page-memory-asset-detect", {}),
        ("page-memory-table-continuity", {}),
        ("summary-images", {}),
        ("judge-image-type", {}),
        ("detect-toc-range", {}),
    ],
)
def test_every_json_prompt_has_a_valid_output_schema(task: str, paras: dict[str, Any]) -> None:
    schema = build_output_schema(task, paras=paras)
    assert schema is not None
    Draft7Validator.check_schema(schema)


def test_skill_fields_join_the_page_tag_schema() -> None:
    schema = build_output_schema(
        "page-memory-vlm-tag",
        paras={"skill_signal_fields": {"is_drawing_sheet": "boolean", "drawing_title": "string"}},
    )
    assert schema["properties"]["is_drawing_sheet"] == {"type": "boolean"}
    assert schema["required"] == ["has_asset", "summary", "entities", "is_drawing_sheet", "drawing_title"]


def test_a_free_text_prompt_has_no_output_schema() -> None:
    assert build_output_schema("file-summary") is None
