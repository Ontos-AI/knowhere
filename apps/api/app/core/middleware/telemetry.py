"""Anonymous aggregate telemetry middleware."""

from __future__ import annotations

import time
from contextlib import nullcontext

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from shared.core.retrieval_timing import current_timing, observe_retrieval
from shared.services.telemetry.api_metrics import ApiRequestTelemetryMetrics


class ApiTelemetryMiddleware:
    """Record bounded API request metrics without request payloads or raw paths."""

    def __init__(self, app: ASGIApp, *, metrics: ApiRequestTelemetryMetrics) -> None:
        self.app = app
        self.metrics = metrics

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        status_code = 500
        started_at = time.perf_counter()

        async def send_wrapper(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message.get("status", 500))
                if (timing := current_timing()) is not None:
                    timing.totals["response_start_ms"] = (time.perf_counter() - timing.started) * 1000
            await send(message)

        is_query = scope.get("method") == "POST" and scope.get("path", "").rstrip("/") in {
            "/v1/retrieval/query", "/v2/retrieval/query",
            "/api/v1/retrieval/query", "/api/v2/retrieval/query",
            "/v2/retrieval/query-batch", "/api/v2/retrieval/query-batch",
        }
        try:
            with observe_retrieval(lambda: status_code) if is_query else nullcontext():
                await self.app(scope, receive, send_wrapper)
        finally:
            elapsed_ms = (time.perf_counter() - started_at) * 1000
            self.metrics.record(status_code=status_code, latency_ms=elapsed_ms)
