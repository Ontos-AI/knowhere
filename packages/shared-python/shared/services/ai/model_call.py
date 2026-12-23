"""One call API for the model judgments the parser makes.

Every parser model call describes itself as a ``ModelRequest`` and goes
through ``call_model``: which task it is, text or vision, the prompt with its
images in order, whether a JSON object is expected, and the JSON Schema of a
JSON reply. ``call_model`` chooses the model, applies the request's BYOK
override, builds the chat messages and calls the provider; in a local-agent
job it hands the request to the user's agent instead. Callers keep their own
failure handling.

The module also owns the parser's model-name settings and the one parser for
JSON replies.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from openai.types.chat import ChatCompletionContentPartParam, ChatCompletionMessageParam

from shared.services.ai.local_agent.job_scope import current_local_agent_job
from shared.services.ai.llm_overrides import (
    ResolvedCredentials,
    resolve_text,
    resolve_vision,
)
from shared.services.ai import openai_compatible_client_sync as client_module
from shared.services.ai.openai_compatible_client_sync import LLMUsage

if TYPE_CHECKING:
    from shared.core.config.ai import AIConfig

ModelChannel = Literal["text", "vision"]

_IMAGE_MIME_BY_SUFFIX: dict[str, str] = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
}
_DEFAULT_IMAGE_MIME = "image/png"
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
_FENCED_BLOCK = re.compile(r"```(?:json)?\s*([\s\S]*?)\s*```")
_OPENING_FENCE = re.compile(r"^```(?:json)?")
_CLOSING_FENCE = re.compile(r"```$")


@dataclass(frozen=True)
class ModelImage:
    """One image in a prompt: the URL sent to the provider, and its file if any."""

    url: str
    path: str | None = None

    @classmethod
    def from_path(cls, path: str | Path) -> ModelImage:
        """Read a local image; its MIME type follows the file suffix."""
        image_path = Path(path)
        mime = _IMAGE_MIME_BY_SUFFIX.get(image_path.suffix.lower(), _DEFAULT_IMAGE_MIME)
        encoded = base64.b64encode(image_path.read_bytes()).decode()
        return cls(url=f"data:{mime};base64,{encoded}", path=str(image_path))

    @classmethod
    def from_base64(cls, data: str, mime: str = _DEFAULT_IMAGE_MIME) -> ModelImage:
        """Wrap image bytes that are already base64-encoded."""
        return cls(url=f"data:{mime};base64,{data}")

    @classmethod
    def from_url(cls, url: str) -> ModelImage:
        """Use a data URI or remote URL as it is."""
        return cls(url=url)


@dataclass(frozen=True)
class ModelRequest:
    """One model call, described by what the caller needs."""

    usage_task: str
    channel: ModelChannel
    prompt: Sequence[str | ModelImage]
    system: str | None = None
    model: str | None = None
    temperature: float = 0.1
    max_tokens: int = 4096
    top_p: float | None = None
    timeout: int | None = None
    json_mode: bool = False
    output_schema: Mapping[str, Any] | None = None


class ModelReplyFormatError(ValueError):
    """A reply that was expected to be JSON could not be parsed."""


@dataclass(frozen=True)
class ModelReply:
    """The model's answer text, token usage, and the model that answered."""

    content: str
    usage: LLMUsage
    model: str | None

    def json_value(self) -> Any:
        return parse_json_reply(self.content)


def object_schema(properties: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """A JSON Schema object whose keys are all required and that allows no others.

    This is the shape Codex strict mode accepts; every output schema of a
    JSON call builds its objects with it.
    """
    return {
        "type": "object",
        "properties": dict(properties),
        "required": list(properties),
        "additionalProperties": False,
    }


def default_model(channel: ModelChannel) -> str:
    """The configured model for a channel when the caller names none."""
    settings = _settings()
    if channel == "vision":
        return settings.IMAGE_MODEL
    return settings.NORMOL_MODEL


def hierarchy_model() -> str:
    """The heading and outline model: ``HIERARCHY_LLM_MODEL``, else the text default."""
    settings = _settings()
    return settings.HIERARCHY_LLM_MODEL or settings.NORMOL_MODEL


def asset_model() -> str:
    """The asset-detect model: ``ASSET_MODEL``, else the vision default."""
    settings = _settings()
    override = settings.ASSET_MODEL.strip()
    if override:
        return override
    return settings.IMAGE_MODEL.strip()


def _settings() -> AIConfig:
    # Read the live settings object at call time, not one bound at import.
    from shared.core.config import settings

    return settings


def uses_request_credentials(channel: ModelChannel) -> bool:
    """Whether the current request's ``llm_config`` supplies this channel's provider."""
    _model, _api_key, api_url = _resolver(channel)(None)
    return api_url is not None


def call_model(request: ModelRequest) -> ModelReply:
    """Send one request to the model the request resolves to.

    A task registered for the local agent (``local_agent.job_scope``) sends
    it to the user's agent instead of the cloud models.
    """
    job = current_local_agent_job()
    if job is not None:
        from shared.services.ai.local_agent.port import call_local_agent

        return call_local_agent(request, job)
    model, api_key, api_url = _resolver(request.channel)(
        request.model or default_model(request.channel)
    )
    client = client_module.get_openai_client(model=model, api_key=api_key, api_url=api_url)
    options: dict[str, Any] = {}
    if request.top_p is not None:
        options["top_p"] = request.top_p
    if request.timeout is not None:
        options["timeout"] = request.timeout
    if request.json_mode:
        options["response_format"] = {"type": "json_object"}
    content, usage = client.chat_completion_with_usage(
        messages=build_messages(request),
        model=model,
        temperature=request.temperature,
        max_tokens=request.max_tokens,
        usage_task=request.usage_task,
        **options,
    )
    return ModelReply(content=content, usage=usage, model=model)


def _resolver(channel: ModelChannel) -> Callable[[str | None], ResolvedCredentials]:
    return resolve_vision if channel == "vision" else resolve_text


def build_messages(request: ModelRequest) -> list[ChatCompletionMessageParam]:
    """The chat messages ``call_model`` sends for a request."""
    messages: list[ChatCompletionMessageParam] = []
    if request.system is not None:
        messages.append({"role": "system", "content": request.system})
    prompt = list(request.prompt)
    if len(prompt) == 1 and isinstance(prompt[0], str):
        messages.append({"role": "user", "content": prompt[0]})
        return messages
    parts: list[ChatCompletionContentPartParam] = []
    for part in prompt:
        if isinstance(part, str):
            parts.append({"type": "text", "text": part})
        else:
            parts.append({"type": "image_url", "image_url": {"url": part.url}})
    messages.append({"role": "user", "content": parts})
    return messages


def parse_json_reply(content: str) -> Any:
    """Parse a JSON reply, also when the model wrapped it in a code fence."""
    cleaned = _CONTROL_CHARS.sub("", content)
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass
    match = _FENCED_BLOCK.search(cleaned)
    if match is not None:
        block = match.group(1)
    else:
        block = _CLOSING_FENCE.sub("", _OPENING_FENCE.sub("", cleaned)).strip()
    try:
        return json.loads(block)
    except json.JSONDecodeError as error:
        raise ModelReplyFormatError("Model reply is not valid JSON.") from error
