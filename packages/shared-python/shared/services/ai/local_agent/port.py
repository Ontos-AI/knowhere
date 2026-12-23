"""The local-agent implementation behind ``call_model``.

A ``ModelRequest`` becomes one agent request: the prompt parts in order,
the request's system text prepended (a pool agent's system prompt is fixed
at start), and, for a JSON call, its output schema appended. The pool
validates the reply against that schema; callers get a ``ModelReply`` as
from the cloud implementation.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from shared.core.exceptions.domain_exceptions import LLMServiceException
from shared.services.ai.local_agent.host import AgentPart, AgentUnavailableError
from shared.services.ai.local_agent.job_scope import LocalAgentJob
from shared.services.ai.local_agent.pool import AgentRequest, get_agent_pool
from shared.services.ai.model_call import ModelReply, ModelRequest
from shared.services.ai.token_tracking import record_provider_usage


def schema_instruction(schema: Mapping[str, Any]) -> str:
    """The text that asks the agent for a reply matching ``schema``."""
    return (
        "Reply with one JSON value that matches this JSON Schema, and nothing else:\n"
        f"{json.dumps(schema, ensure_ascii=False)}"
    )


def agent_parts(request: ModelRequest) -> list[AgentPart]:
    """The agent request's parts for ``request``, in order."""
    parts: list[AgentPart] = []
    if request.system is not None:
        parts.append(request.system)
    parts.extend(request.prompt)
    if request.output_schema is not None:
        parts.append(schema_instruction(request.output_schema))
    return parts


def call_local_agent(request: ModelRequest, job: LocalAgentJob) -> ModelReply:
    """Answer ``request`` on the agent pool and record its usage like a provider call."""
    if job.unavailable is not None:
        raise LLMServiceException(
            internal_message=f"No agent is available: {job.unavailable}",
            provider="local_agent",
            original_exception=job.unavailable,
        )
    try:
        reply = get_agent_pool().submit(
            AgentRequest(
                task_id=job.task_id,
                parts=agent_parts(request),
                output_schema=request.output_schema,
                timeout=float(request.timeout) if request.timeout is not None else None,
            )
        )
    except LLMServiceException as error:
        if isinstance(error.original_exception, AgentUnavailableError):
            job.unavailable = error.original_exception
        raise
    record_provider_usage(
        reply.usage,
        model=reply.model,
        task=request.usage_task,
        duration_ms=reply.duration_ms,
    )
    return ModelReply(content=reply.content, usage=reply.usage, model=reply.model)
