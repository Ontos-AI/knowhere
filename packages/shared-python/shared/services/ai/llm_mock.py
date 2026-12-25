"""Helpers for deterministic mock responses from OpenAI-compatible LLM calls."""

import json
from typing import Any, Dict, List

from loguru import logger
from openai.types.chat import ChatCompletionMessageParam


def build_mock_chat_completion_response(
    messages: List[ChatCompletionMessageParam],
    model_name: str,
) -> str:
    """Return a canned response compatible with the inferred prompt contract."""
    prompt_text = _extract_prompt_text(messages)
    task_name = _detect_mock_task(prompt_text)
    logger.debug(
        "LLM mock enabled, returning canned response: model={}, task={}",
        model_name,
        task_name,
    )
    if task_name == "detect-spreadsheet-headers":
        return _mock_spreadsheet_headers()
    if task_name == "locate-spreadsheet-header-start":
        return _mock_spreadsheet_header_start()
    return _build_mock_response(task_name)


def _extract_message_text(content: Any) -> str:
    """Flatten chat message content into plain text for mock-task detection."""
    if isinstance(content, str):
        return content

    if not isinstance(content, list):
        return ""

    parts: List[str] = []
    for item in content:
        if isinstance(item, str):
            parts.append(item)
            continue

        if not isinstance(item, dict):
            continue

        item_type = item.get("type")
        if item_type == "text" and isinstance(item.get("text"), str):
            parts.append(item["text"])
            continue

        if isinstance(item.get("content"), str):
            parts.append(item["content"])

    return "\n".join(parts)


def _extract_prompt_text(messages: List[ChatCompletionMessageParam]) -> str:
    """Extract all text segments from a chat-completion message list."""
    parts: List[str] = []

    for message in messages:
        if not isinstance(message, dict):
            continue

        text_part = _extract_message_text(message.get("content"))
        if text_part:
            parts.append(text_part)

    return "\n".join(parts)


def _detect_mock_task(prompt_text: str) -> str:
    """Infer the prompt task so the mock can return a compatible response shape."""
    normalized_prompt = prompt_text.lower()
    if "document profile classifier" in normalized_prompt and "routing_category" in normalized_prompt:
        return "coarse-profile"

    # ── Document parsing / ingestion prompts ──
    if (
        "generate a concise title" in normalized_prompt
        and "return only the title" in normalized_prompt
    ):
        return "fragment-title"
    if (
        '"toc_start"' in normalized_prompt
        and '"toc_end"' in normalized_prompt
        and '"confidence"' in normalized_prompt
    ):
        return "detect-toc-range"
    if (
        '"header_row_count"' in normalized_prompt
        and '"row_header_col_count"' in normalized_prompt
    ):
        return "detect-spreadsheet-headers"
    if '"list_head_row"' in normalized_prompt:
        return "locate-spreadsheet-header-start"
    if '"answer"' in normalized_prompt and '"text" or "image"' in normalized_prompt:
        return "judge-image-type"
    if (
        "you will receive a single image extracted from a document" in normalized_prompt
        and '"chart"' in normalized_prompt
    ):
        return "summary-images"
    if (
        '"title"' in normalized_prompt
        and '"summary"' in normalized_prompt
        and '"entities"' in normalized_prompt
    ):
        return "summary-full"
    if (
        "json array only" in normalized_prompt
        and "toc, not body text" in normalized_prompt
    ):
        return "eval-toc-headings"
    if (
        "json array" in normalized_prompt
        and "only include rows that you judge to be headings" in normalized_prompt
    ):
        return "eval-headings"
    if "you are transcribing a document page or image" in normalized_prompt:
        return "transcribe"
    if "annotating a single rendered document page" in normalized_prompt:
        return "page-memory-vlm-tag"
    if "you are summarizing one section of a document" in normalized_prompt:
        return "page-memory-node-summary"

    if "summaries of sub-sections from a document section" in normalized_prompt:
        return "file-summary"

    return "default"


def _build_mock_response(task_name: str) -> str:
    """Return a canned response compatible with the inferred task contract."""
    response_by_task: Dict[str, str] = {
        # Document parsing / ingestion tasks
        "coarse-profile": (
            '{"domain_ids":[1],"category_label":"Replay document","routing_category":"generic",'
            '"is_scanned":false,"language":"en","header_y":null,"footer_y":null}'
        ),
        "fragment-title": "Mock Fragment Title",
        "detect-toc-range": '{"toc_start": null, "toc_end": null, "confidence": "low"}',
        "judge-image-type": '{"answer": "image"}',
        "summary-full": (
            '{"title": "Mock Title", "summary": "Mock summary", '
            '"entities": [], "chart": null}'
        ),
        "eval-headings": "[]",
        "eval-toc-headings": "[]",
        "transcribe": '{"text": "Mock transcribed text"}',
        "summary-images": (
            '{"title": "Mock Image Title", "summary": "Mock image summary", '
            '"entities": [], "chart": null}'
        ),
        "page-memory-vlm-tag": '{"has_asset": true, "summary": "Mock page summary", "entities": []}',
        "page-memory-node-summary": (
            '{"summary": "Mock section summary", "entities": []}'
        ),
        "file-summary": "Mock section summary",
        "default": "Mock LLM response",
    }
    return response_by_task.get(task_name, response_by_task["default"])


def _mock_spreadsheet_headers() -> str:
    return json.dumps({"header_row_count": 1, "row_header_col_count": 0})


def _mock_spreadsheet_header_start() -> str:
    return json.dumps({"list_head_row": 0})
