"""Generic inspect.pages tool: render physical pages to PNG and VLM-answer a question."""

from __future__ import annotations

import time
from typing import Any

from loguru import logger

from app.services.document_agent.manifest import ToolContext, ToolResult
from shared.services.ai.model_call import (
    ModelImage,
    ModelRequest,
    call_model,
    default_model,
    object_schema,
)
from app.services.document_agent.registry import has_page_features, register_tool


_DEFAULT_PAGE_CAP = 5


@register_tool(
    name="inspect.pages",
    description=(
        "Render one or more physical PDF pages to PNG and answer a question via VLM. "
        "Optional answer_keys request extra JSON fields besides answer."
    ),
    parameters={
        "type": "object",
        "properties": {
            "pages": {
                "type": "array",
                "items": {"type": "integer"},
                "description": "1-based physical pages to inspect",
            },
            "question": {
                "type": "string",
                "description": "Question about the rendered page image(s)",
            },
            "answer_keys": {
                "type": "object",
                "additionalProperties": {"type": "object"},
                "description": (
                    "Optional extra JSON keys → JSON Schema of the value; its "
                    "description is the hint shown to the VLM"
                ),
            },
            "page_cap": {
                "type": "integer",
                "description": "Max pages per call (batch size cap)",
            },
        },
        "required": ["pages", "question"],
    },
    preconditions=(has_page_features,),
)
def inspect_pages(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    """Open one or more physical PDF pages, render them, and answer ``question``.

    ``inspect_page_cap`` only caps pages per call (batch size).
    """
    start = time.monotonic()
    raw_pages = args.get("pages") or []
    question = str(args.get("question") or "").strip()
    if not isinstance(raw_pages, list) or not raw_pages:
        return ToolResult(
            status="error",
            error="inspect.pages requires pages[]",
            latency_ms=int((time.monotonic() - start) * 1000),
        )
    if not question:
        return ToolResult(
            status="error",
            error="inspect.pages requires question",
            latency_ms=int((time.monotonic() - start) * 1000),
        )

    page_count = int(ctx.blackboard.page_count or 0)
    pages: list[int] = []
    for item in raw_pages:
        try:
            page = int(item)
        except (TypeError, ValueError):
            continue
        if 1 <= page <= page_count and page not in pages:
            pages.append(page)
    page_cap = int(
        args.get("page_cap") or ctx.settings.get("inspect_page_cap") or _DEFAULT_PAGE_CAP
    )
    pages = pages[: max(page_cap, 1)]
    if not pages:
        return ToolResult(
            status="error",
            error="no valid physical pages in range",
            latency_ms=int((time.monotonic() - start) * 1000),
        )

    folder_name = str(args.get("folder_name") or "inspect_pages")
    prefix = str(args.get("prefix") or "inspect")
    pre_rendered = args.get("rendered_pages")
    if isinstance(pre_rendered, list) and pre_rendered:
        rendered = [
            {"page": int(item["page"]), "png_path": str(item["png_path"])}
            for item in pre_rendered
            if isinstance(item, dict)
            and item.get("page") is not None
            and item.get("png_path")
            and int(item["page"]) in pages
        ]
        rendered = sorted(rendered, key=lambda item: int(item["page"]))
        if len(rendered) != len(pages):
            return ToolResult(
                status="error",
                error="rendered_pages missing coverage for requested pages",
                latency_ms=int((time.monotonic() - start) * 1000),
            )
    else:
        from app.services.document_agent.visual import render_pages

        rendered = render_pages(
            ctx,
            pages,
            folder_name=folder_name,
            prefix=prefix,
            timeout=120,
        )
        if not rendered:
            return ToolResult(
                status="error",
                error="render failed",
                latency_ms=int((time.monotonic() - start) * 1000),
            )

    model = ctx.settings.get("vlm_model") or default_model("vision")
    if not model:
        return ToolResult(
            status="error",
            error="vlm_model missing",
            latency_ms=int((time.monotonic() - start) * 1000),
        )

    raw_answer_keys = args.get("answer_keys")
    answer_keys: dict[str, dict[str, Any]] = (
        {str(key): dict(value_schema) for key, value_schema in raw_answer_keys.items()}
        if isinstance(raw_answer_keys, dict) and raw_answer_keys
        else {}
    )
    schema_fields = ", ".join(
        ['"answer": string']
        + [
            f'"{key}": {value_schema["description"]}'
            for key, value_schema in answer_keys.items()
        ]
    )
    output_schema = object_schema({"answer": {"type": "string"}, **answer_keys})
    prompt = (
        "Answer the question about the provided PDF page image(s). "
        f"Return strict JSON object with keys: {{{schema_fields}}}. "
        "Include the word json in your reasoning.\n\n"
        f"Pages: {pages}\nQuestion: {question}\n"
    )
    prompt_parts: list[str | ModelImage] = [prompt]
    for item in rendered:
        prompt_parts.extend(
            [f"\n--- Page {item['page']} ---", ModelImage.from_path(str(item["png_path"]))]
        )

    usage_task = str(args.get("usage_task") or "document_agent.inspect_pages")
    try:
        reply = call_model(
            ModelRequest(
                usage_task=usage_task,
                channel="vision",
                prompt=prompt_parts,
                model=str(model),
                temperature=0.0,
                max_tokens=800,
                json_mode=True,
                output_schema=output_schema,
            )
        )
        usage = reply.usage
        payload = reply.json_value() if reply.content else {}
        tokens_used = int((usage or {}).get("total_tokens") or 0)
    except Exception as exc:
        logger.warning("[inspect.pages] VLM failed: {}", exc)
        return ToolResult(
            status="error",
            error=f"vlm failed: {exc}",
            latency_ms=int((time.monotonic() - start) * 1000),
        )

    fields = {key: payload.get(key) for key in answer_keys}
    result_payload: dict[str, Any] = {
        "pages": pages,
        "question": question,
        "answer": payload.get("answer"),
    }
    if fields:
        result_payload["fields"] = fields
    return ToolResult(
        status="ok",
        payload=result_payload,
        latency_ms=int((time.monotonic() - start) * 1000),
        tokens_used=tokens_used,
        output_summary={"pages": pages, "answer": payload.get("answer")},
    )
