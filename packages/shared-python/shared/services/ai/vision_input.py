"""Adapt inline image inputs without modifying source assets or caller messages."""

from __future__ import annotations

import base64
import io
import json
from collections.abc import Callable
from typing import Any, TypeVar

import openai
from gevent import get_hub
from gevent.lock import BoundedSemaphore
from loguru import logger
from PIL import Image, ImageOps

from shared.core.config import settings
from shared.core.exceptions.domain_exceptions import ImageParsingException
from shared.services.jobs.parse_checkpoint import check_parse_ownership

_Result = TypeVar("_Result")
_image_slots = BoundedSemaphore(1)


def _convert(url: str, reduce: bool) -> str:
    try:
        header, data = url.split(",", 1)
        raw = base64.b64decode(data, validate=True)
        with Image.open(io.BytesIO(raw)) as original:
            if not reduce and original.format in {"JPEG", "PNG"}:
                mime = "jpeg" if original.format == "JPEG" else "png"
                original.verify()
                expected = f"data:image/{mime};base64"
                return url if header == expected else expected + "," + data
            if reduce:
                original.thumbnail((max(1, original.width // 2), max(1, original.height // 2)))
            image = ImageOps.exif_transpose(original)
            if "A" in image.getbands() or "transparency" in image.info:
                rgba = image.convert("RGBA")
                image = Image.new("RGB", image.size, "white")
                image.paste(rgba, mask=rgba.getchannel("A"))
            output = io.BytesIO()
            image.convert("RGB").save(output, "JPEG", quality=80 if reduce else 90)
            return "data:image/jpeg;base64," + base64.b64encode(output.getvalue()).decode("ascii")
    except (ValueError, OSError, SyntaxError, Image.DecompressionBombError):
        raise ImageParsingException("The image could not be decoded. Use a valid PNG or JPEG.", reason="IMAGE_DECODE_FAILED") from None


def _adapt(messages: list[dict[str, Any]], *, reduce: bool) -> list[dict[str, Any]]:
    result = []
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            result.append(message)
            continue
        parts = []
        for part in content:
            image = part.get("image_url") if isinstance(part, dict) else None
            url = image.get("url") if isinstance(image, dict) else None
            if isinstance(part, dict) and isinstance(image, dict) and isinstance(url, str) and url.startswith("data:") and ";base64," in url:
                part = {**part, "image_url": {**image, "url": _convert(url, reduce)}}
            parts.append(part)
        result.append({**message, "content": parts})
    return result


def _prepare(messages: list[dict[str, Any]], reduce: bool) -> list[dict[str, Any]] | ImageParsingException:
    # Propagate expected input errors on the caller without native pool diagnostics
    # containing a data URL.
    try:
        return _adapt(messages, reduce=reduce)
    except ImageParsingException as error:
        return error


def _size(arguments: dict[str, Any]) -> int:
    body = {key: value for key, value in arguments.items() if key not in {"timeout", "extra_body"}}
    body.update(arguments.get("extra_body") or {})
    return sum(len(token.encode("utf-8")) for token in json.JSONEncoder(
        ensure_ascii=False, separators=(",", ":")
    ).iterencode(body))


def _image_rejection(error: openai.APIStatusError) -> bool:
    if error.status_code == 413:
        return True
    description = str(error.body).lower()
    return error.status_code == 400 and "image" in description and any(
        term in description for term in ("unsupported", "not supported", "invalid image format")
    )


def create_completion(create: Callable[..., _Result], *, byok: bool, **arguments: Any) -> _Result:
    messages = arguments["messages"]
    check_parse_ownership()
    if byok or not any(
        isinstance(part, dict) and part.get("type") == "image_url"
        for message in messages if isinstance(message.get("content"), list)
        for part in message["content"]
    ):
        return create(**arguments)

    limit = settings.MANAGED_VISION_MAX_REQUEST_BYTES
    previous = None
    for reduced in (False, True):
        check_parse_ownership()
        with _image_slots:
            prepared = get_hub().threadpool.apply(_prepare, (messages, reduced))
            if isinstance(prepared, ImageParsingException):
                raise prepared
            arguments["messages"] = prepared
            if previous is not None and arguments["messages"] == previous:
                break
            size = get_hub().threadpool.apply(_size, (arguments,)) if limit else 0
        check_parse_ownership()
        if not limit or size <= limit:
            try:
                return create(**arguments)
            except openai.APIStatusError as error:
                if not _image_rejection(error):
                    raise
                sent = len(error.response.request.content)
                logger.bind(status_code=error.status_code, request_bytes=sent, reduced=reduced).warning(
                    "Managed vision input rejected"
                )
                if error.status_code == 413:
                    limit = min(limit or sent, sent - 1)
        previous = arguments["messages"]
    raise ImageParsingException(
        "The vision provider could not process these images. Reduce their resolution and try again.",
        reason="VISION_INPUT_REJECTED",
    )
