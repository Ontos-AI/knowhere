"""The turns Hipo's plugin claims and runs on the user's own agent.

This process serves ``/agent-tasks/v1`` on ``127.0.0.1``. Hipo's
``knowhere-tasks`` claims one turn at a time, renews its lease while the
agent runs, and hands back the outcome; the pool's worker that queued the
turn waits for it. Hipo writes the descriptor (``{port, serviceKey}``) and
keeps it; this side only reads it (K6), from ``AGENT_TASKS_DESCRIPTOR``.

A turn goes to one claimant. A claimed turn whose lease ends without a
renewal or an outcome fails as a crash, so the pool runs it once more, as it
does for an agent that crashed. A turn nobody claims within its time limit
means no agent is available. An outcome or renewal for a turn that is no
longer waiting gets 410: the first outcome stands.
"""

from __future__ import annotations

import json
import secrets
import threading
import time
import uuid
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from shared.services.ai.local_agent.host import (
    AgentCrashedError,
    AgentHostError,
    AgentPart,
    AgentQuotaExhaustedError,
    AgentReplyError,
    AgentSignInError,
    AgentTimeoutError,
    AgentTurn,
    AgentUnavailableError,
    Deadline,
)

LEASE_SECONDS = 30.0
"""How long a claim holds a turn without a renewal (decided 2026-12-15); Hipo renews at half of it."""

_HOST = "127.0.0.1"
_PREFIX = "/agent-tasks/v1/"
_FAILURES: dict[str, type[AgentHostError]] = {
    "sign_in": AgentSignInError,
    "timeout": AgentTimeoutError,
    "crashed": AgentCrashedError,
    "reply": AgentReplyError,
    "unavailable": AgentUnavailableError,
}


class _Gone(Exception):
    """The turn is no longer waiting for this claimant."""


@dataclass
class _Turn:
    task_id: str
    request: dict[str, Any]
    deadline: Deadline
    lease_until: float | None = None
    """Monotonic end of the claim's lease; None while the turn is unclaimed."""
    outcome: AgentTurn | BaseException | None = None


def _wire_part(part: AgentPart) -> dict[str, str]:
    if isinstance(part, str):
        return {"type": "text", "text": part}
    if part.path is not None:
        # The same computer reads the file: smaller than the image inline.
        return {"type": "image", "path": str(Path(part.path).resolve())}
    return {"type": "image", "url": part.url}


def _wire_request(
    parts: Sequence[AgentPart],
    output_schema: Mapping[str, Any] | None,
) -> dict[str, Any]:
    request: dict[str, Any] = {"parts": [_wire_part(part) for part in parts]}
    if output_schema is not None:
        request["outputSchema"] = dict(output_schema)
    return request


def _read_outcome(outcome: Any) -> AgentTurn | BaseException:
    """The turn's reply or failure; raises ``ValueError`` for an outcome that is neither."""
    if not isinstance(outcome, Mapping):
        raise ValueError("outcome must be an object")
    ok = outcome.get("ok")
    if isinstance(ok, Mapping):
        usage = ok.get("usage") or {}
        model = ok.get("model")
        return AgentTurn(
            text=str(ok["text"]),
            usage={
                "prompt_tokens": int(usage.get("input", 0)),
                "completion_tokens": int(usage.get("output", 0)),
                "total_tokens": int(usage.get("total", 0)),
            },
            model=str(model) if model else None,
        )
    failed = outcome.get("failed")
    if isinstance(failed, Mapping):
        kind = failed.get("kind")
        message = str(failed.get("message") or kind)
        if kind == "quota_exhausted":
            resets_at = failed.get("resetsAt")
            return AgentQuotaExhaustedError(float(resets_at) if resets_at else None)
        if kind in _FAILURES:
            return _FAILURES[kind](message)
        raise ValueError(f"unknown failure kind {kind!r}")
    raise ValueError("outcome needs ok or failed")


class AgentTaskServer:
    """Queues turns for Hipo to claim and serves the claim protocol until closed."""

    def __init__(self, port: int, service_key: str) -> None:
        self._authorization = f"Bearer {service_key}"
        self._condition = threading.Condition()
        self._pending: deque[_Turn] = deque()
        self._claimed: dict[str, _Turn] = {}
        self._closed = False
        self._server = ThreadingHTTPServer((_HOST, port), self._handler())
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @classmethod
    def from_descriptor(cls, path: str | Path) -> AgentTaskServer:
        """Serve on the port Hipo's descriptor names, with its key."""
        descriptor = json.loads(Path(path).read_text())
        return cls(int(descriptor["port"]), str(descriptor["serviceKey"]))

    # ── pool side ────────────────────────────────────────────────────────

    def run(
        self,
        parts: Sequence[AgentPart],
        output_schema: Mapping[str, Any] | None,
        deadline: Deadline,
    ) -> AgentTurn:
        turn = _Turn(
            task_id=uuid.uuid4().hex,
            request=_wire_request(parts, output_schema),
            deadline=deadline,
        )
        with self._condition:
            if self._closed:
                raise AgentHostError("The agent task server is closed.")
            self._pending.append(turn)
            self._condition.notify_all()
            try:
                while turn.outcome is None:
                    if self._closed:
                        raise AgentHostError("The agent task server closed before the turn finished.")
                    now = time.monotonic()
                    if turn.lease_until is not None and now >= turn.lease_until:
                        raise AgentCrashedError(
                            f"The lease on agent turn {turn.task_id} ended without a renewal or an outcome."
                        )
                    left = deadline.remaining()
                    if left <= 0:
                        if turn.lease_until is None:
                            raise AgentUnavailableError(
                                "No agent claimed the turn within its time limit; "
                                "Hipo's knowhere-tasks may not be running."
                            )
                        raise AgentTimeoutError(f"Agent turn {turn.task_id} ran past its time limit.")
                    wait = left if turn.lease_until is None else min(left, turn.lease_until - now)
                    self._condition.wait(timeout=wait)
            finally:
                if turn in self._pending:
                    self._pending.remove(turn)
                self._claimed.pop(turn.task_id, None)
        if isinstance(turn.outcome, BaseException):
            raise turn.outcome
        return turn.outcome

    def close(self) -> None:
        with self._condition:
            if self._closed:
                return
            self._closed = True
            self._condition.notify_all()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()

    # ── Hipo side ────────────────────────────────────────────────────────

    def claim(self, wait_seconds: float) -> dict[str, Any]:
        """The next turn, waiting up to ``wait_seconds`` for one; every turn may go to any agent."""
        end = time.monotonic() + wait_seconds
        with self._condition:
            while not self._pending:
                left = end - time.monotonic()
                if self._closed or left <= 0:
                    return {"status": "none"}
                self._condition.wait(timeout=left)
            turn = self._pending.popleft()
            turn.lease_until = time.monotonic() + LEASE_SECONDS
            self._claimed[turn.task_id] = turn
            self._condition.notify_all()
        return {
            "status": "ready",
            "taskId": turn.task_id,
            "leaseMs": int(LEASE_SECONDS * 1000),
            "request": {**turn.request, "remainingMs": max(int(turn.deadline.remaining() * 1000), 0)},
        }

    def renew(self, task_id: str) -> dict[str, Any]:
        with self._condition:
            turn = self._claimed.get(task_id)
            if turn is None:
                raise _Gone
            turn.lease_until = time.monotonic() + LEASE_SECONDS
            self._condition.notify_all()
        return {"leaseMs": int(LEASE_SECONDS * 1000)}

    def submit(self, task_id: str, outcome: Any) -> dict[str, Any]:
        result = _read_outcome(outcome)
        with self._condition:
            turn = self._claimed.pop(task_id, None)
            if turn is None:
                raise _Gone
            turn.outcome = result
            self._condition.notify_all()
        return {}

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        server = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                if not secrets.compare_digest(
                    self.headers.get("Authorization", ""), server._authorization
                ):
                    self._reply(HTTPStatus.UNAUTHORIZED)
                    return
                length = int(self.headers.get("Content-Length") or 0)
                try:
                    body = json.loads(self.rfile.read(length))
                    if not isinstance(body, dict):
                        raise ValueError("body must be an object")
                    action = self.path.removeprefix(_PREFIX) if self.path.startswith(_PREFIX) else None
                    if action == "claim":
                        answer = server.claim(max(float(body.get("waitMs", 0)), 0.0) / 1000)
                    elif action == "renew":
                        answer = server.renew(str(body["taskId"]))
                    elif action == "result":
                        answer = server.submit(str(body["taskId"]), body.get("outcome"))
                    else:
                        self._reply(HTTPStatus.NOT_FOUND)
                        return
                except _Gone:
                    self._reply(HTTPStatus.GONE)
                    return
                except (ValueError, KeyError, TypeError):
                    self._reply(HTTPStatus.BAD_REQUEST)
                    return
                self._reply(HTTPStatus.OK, answer)

            def _reply(self, status: HTTPStatus, body: dict[str, Any] | None = None) -> None:
                payload = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else b""
                self.send_response(status)
                if body is not None:
                    self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: Any) -> None:
                return

        return _Handler
