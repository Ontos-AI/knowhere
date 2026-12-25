"""Unified summary engine (audit §4.1 / §4.2).

A single entrypoint both ingestion tracks call. It centralizes what used to be
duplicated across ``text/parser``, ``page_tagger``, ``node_assembler``, and
``image/parser``:

- prompt construction (via the shared ``build_prompt`` registry),
- the text-or-vision LLM call (with optional page/asset images),
- JSON parsing with one retry,
- deterministic language locking for text input.

Two public functions:

- ``summarize(...) -> BodySummary | AssetSummary`` — dispatches by ``mode``.
- ``transcribe(...) -> str`` — the single OCR primitive (§4.2) that replaces the
  former ``ocr-image`` and ``page-memory-vlm-ocr`` paths.

The engine returns the typed contracts in ``model.py``; callers map those onto
their rows. Entity enrichment (§4.4) plugs into the same parse step
without changing call sites.
"""

from __future__ import annotations

import os
from typing import Any, Literal, overload

from loguru import logger

from shared.core.exceptions.domain_exceptions import (
    InvalidByokConfigException,
    ImageParsingException,
    TimeoutException,
    UnavailableException,
)
from shared.services.jobs.parsing_error import ParsingOwnerError
from shared.services.ai.model_call import (
    ModelChannel,
    ModelImage,
    ModelReplyFormatError,
    ModelRequest,
    call_model,
    default_model,
    parse_json_reply,
    uses_request_credentials,
)
from shared.services.ai.prompt_service import (
    _detect_text_language,
    build_output_schema,
    build_prompt,
)
from shared.services.ai.summary.model import (
    AssetSummary,
    BodySummary,
    Entity,
)

SummaryMode = Literal["text", "page", "asset"]

_MAX_JSON_RETRIES = 1


def _read_image(image_path: str) -> ModelImage | None:
    try:
        if os.path.getsize(image_path) == 0:
            logger.warning("[summary] empty image file {}", image_path)
            return None
        return ModelImage.from_path(image_path)
    except Exception as exc:
        logger.warning("[summary] failed to read image {}: {}", image_path, exc)
        return None


def _parse_linesplit_asset(raw: str, title_hint: str) -> AssetSummary:
    """Parse a line-split asset response: title\\nsummary\\nentities."""
    lines = raw.strip().split("\n")
    title = lines[0].strip() if len(lines) > 0 else ""
    summary = lines[1].strip() if len(lines) > 1 else ""
    entities_str = lines[2].strip() if len(lines) > 2 else ""
    entities = _split_entities(entities_str)
    return AssetSummary(
        title=title or title_hint,
        summary=summary,
        entities=entities,
        kind="table",
    )


def _split_entities(value: Any) -> list[Entity]:
    """Parse an entities payload (§4.4) into typed ``Entity`` objects.

    Accepts the structured JSON form ``[{"text","type"}, ...]`` and the
    semicolon-separated string (``"a;b;c"``) the line-split asset prompt returns
    on its entities line.
    """
    if isinstance(value, list):
        out: list[Entity] = []
        for item in value:
            if isinstance(item, dict) and str(item.get("text", "")).strip():
                out.append(Entity.from_dict(item))
            elif isinstance(item, str) and item.strip():
                out.append(Entity(text=item.strip()))
        return out
    if isinstance(value, str):
        normalized = value.replace("；", ";")
        return [
            Entity(text=part.strip())
            for part in normalized.split(";")
            if part.strip() and part.strip().lower() not in ("none", "null", "无", "empty")
        ]
    return []


def _call_llm(
    *,
    prompt: str,
    model: str,
    temperature: float,
    top_p: float,
    max_tokens: int,
    image_paths: list[str],
    usage_task: str,
    expect_json: bool,
    output_schema: dict[str, Any] | None,
    channel: ModelChannel = "text",
) -> Any | None:
    """One text-or-vision call with a single JSON retry.

    Returns the parsed object (``expect_json``) or the raw string, or ``None`` on
    failure. Token usage is recorded by the shared client into the parse tracker.
    """
    images = [image for image in map(_read_image, image_paths) if image is not None]
    if image_paths and not images:
        # Every requested image failed to load; nothing to send.
        return None
    byok = uses_request_credentials(channel)
    if not model and not byok:
        # No configured model and no request override for this channel.
        return None

    request = ModelRequest(
        usage_task=usage_task,
        channel=channel,
        prompt=[prompt, *images],
        model=model,
        temperature=temperature,
        top_p=top_p,
        max_tokens=max_tokens,
        json_mode=expect_json,
        output_schema=output_schema,
    )
    for attempt in range(_MAX_JSON_RETRIES + 1):
        try:
            raw = call_model(request).content
            if not expect_json:
                if raw.strip().lower() in ("null", "none"):
                    return None
                return raw
            try:
                parsed = parse_json_reply(raw)
            except ModelReplyFormatError:
                parsed = None
            if isinstance(parsed, (dict, list)):
                return parsed
            if attempt < _MAX_JSON_RETRIES:
                logger.warning(
                    "[summary] JSON parse miss for {} (attempt {}), retrying",
                    usage_task,
                    attempt + 1,
                )
                continue
            return None
        except (InvalidByokConfigException, ImageParsingException, ParsingOwnerError):
            raise
        except TimeoutException:
            if byok:
                raise
            return None
        except UnavailableException:
            if byok or usage_task.startswith("page_memory."):
                raise
            return None
        except Exception as exc:
            logger.warning("[summary] LLM call failed for {}: {}", usage_task, exc)
            return None
    return None


@overload
def summarize(
    *,
    mode: Literal["asset"],
    text: str = ...,
    image_paths: list[str] | None = ...,
    summary_len: int = ...,
    model: str | None = ...,
    usage_task: str | None = ...,
    asset_title_hint: str = ...,
    prompt_task: str | None = ...,
    prompt_paras: dict[str, Any] | None = ...,
) -> AssetSummary:
    pass


@overload
def summarize(
    *,
    mode: Literal["text", "page"],
    text: str = ...,
    image_paths: list[str] | None = ...,
    summary_len: int = ...,
    model: str | None = ...,
    usage_task: str | None = ...,
    asset_title_hint: str = ...,
    prompt_task: str | None = ...,
    prompt_paras: dict[str, Any] | None = ...,
) -> BodySummary:
    pass


def summarize(
    *,
    mode: SummaryMode,
    text: str = "",
    image_paths: list[str] | None = None,
    summary_len: int = 200,
    model: str | None = None,
    usage_task: str | None = None,
    asset_title_hint: str = "",
    prompt_task: str | None = None,
    prompt_paras: dict[str, Any] | None = None,
) -> BodySummary | AssetSummary:
    """Produce a summary for body content (text/page) or an asset.

    Parameters
    ----------
    mode:
        ``text`` / ``page`` → :class:`BodySummary`; ``asset`` → :class:`AssetSummary`.
    text:
        Raw text input (text mode) or optional context (page/asset modes).
    image_paths:
        Page or asset image(s). Required for ``page``/``asset`` modes that render
        from an image; ignored for plain ``text``.
    prompt_task / prompt_paras:
        Override the prompt used for the image-based page path. Lets a bounded
        node summary (``page-memory-node-summary`` with ``node_title`` /
        ``next_title``) reuse the same call mechanics. ``prompt_paras`` is also
        forwarded on the asset image path. Ignored for text.

    Returns the typed contract; callers map it onto their row. On any failure the
    engine returns an empty contract of the right type (no raw-text fallbacks —
    callers decide what to do with an empty result).
    """
    image_paths = [p for p in (image_paths or []) if p and os.path.exists(p)]

    if mode == "asset":
        return _summarize_asset(
            text=text,
            image_paths=image_paths,
            summary_len=summary_len,
            model=model,
            usage_task=usage_task or "summary.asset",
            asset_title_hint=asset_title_hint,
            prompt_paras=prompt_paras,
        )
    return _summarize_body(
        mode=mode,
        text=text,
        image_paths=image_paths,
        summary_len=summary_len,
        model=model,
        usage_task=usage_task or f"summary.{mode}",
        prompt_task=prompt_task,
        prompt_paras=prompt_paras,
    )


def _summarize_body(
    *,
    mode: SummaryMode,
    text: str,
    image_paths: list[str],
    summary_len: int,
    model: str | None,
    usage_task: str,
    prompt_task: str | None = None,
    prompt_paras: dict[str, Any] | None = None,
) -> BodySummary:
    kind = "page" if mode == "page" else "text"

    if image_paths:
        # Vision page tag (or a bounded node-summary override): image → {summary, ...}.
        task = prompt_task or "page-memory-vlm-tag"
        paras = prompt_paras or {"max_tokens": 600}
        prompt, temperature, top_p, max_tokens = build_prompt(task, "", "", paras=paras)
        resolved_model = model or default_model("vision")
        if not resolved_model:
            return BodySummary(kind=kind)
        parsed = _call_llm(
            prompt=prompt,
            model=resolved_model,
            temperature=temperature,
            top_p=top_p,
            max_tokens=max_tokens,
            image_paths=image_paths,
            usage_task=usage_task,
            expect_json=True,
            output_schema=build_output_schema(task, paras=paras),
            channel="vision",
        )
    else:
        # Text summary: the shared summary-full prompt with deterministic lang lock.
        if not text.strip():
            return BodySummary(kind=kind)
        detected_lang = _detect_text_language(text)
        summary_paras = {
            "max_tokens": summary_len,
            "lang": detected_lang,
        }
        prompt, temperature, top_p, max_tokens = build_prompt(
            "summary-full",
            text,
            "",
            paras=summary_paras,
        )
        resolved_model = model or default_model("text")
        parsed = _call_llm(
            prompt=prompt,
            model=resolved_model,
            temperature=temperature,
            top_p=top_p,
            max_tokens=max_tokens,
            image_paths=[],
            usage_task=usage_task,
            expect_json=True,
            output_schema=build_output_schema("summary-full", paras=summary_paras),
            channel="text",
        )

    if not isinstance(parsed, dict):
        return BodySummary(kind=kind)
    entities = _split_entities(parsed.get("entities"))
    signal_fields = (prompt_paras or {}).get("skill_signal_fields") or {}
    skill_signals = {
        key: parsed[key] for key in signal_fields if key in parsed
    }
    has_asset = parsed.get("has_asset")
    return BodySummary(
        summary=str(parsed.get("summary", "")).strip(),
        entities=entities,
        kind=kind,
        has_asset=has_asset if isinstance(has_asset, bool) else None,
        skill_signals=skill_signals,
    )


def _summarize_asset(
    *,
    text: str,
    image_paths: list[str],
    summary_len: int,
    model: str | None,
    usage_task: str,
    asset_title_hint: str,
    prompt_paras: dict[str, Any] | None = None,
) -> AssetSummary:
    if not image_paths and not text.strip():
        return AssetSummary(title=asset_title_hint)

    if not image_paths:
        # Text-based asset (e.g. an HTML table): use line-split format to avoid
        # JSON parse failures with flash-tier models.
        detected_lang = _detect_text_language(text)
        prompt, temperature, top_p, max_tokens = build_prompt(
            "summary-asset-linesplit",
            text,
            "",
            paras={"max_tokens": summary_len, "lang": detected_lang},
        )
        resolved_model = model or default_model("text")
        raw = _call_llm(
            prompt=prompt,
            model=resolved_model,
            temperature=temperature,
            top_p=top_p,
            max_tokens=max_tokens,
            image_paths=[],
            usage_task=usage_task,
            expect_json=False,
            output_schema=None,
            channel="text",
        )
        if isinstance(raw, str) and raw.strip():
            return _parse_linesplit_asset(raw, asset_title_hint)
        return AssetSummary(title=asset_title_hint, kind="table")

    # Image-based asset: the shared per-type image prompt returns one strict JSON
    # object (title + summary + entities).
    paras: dict[str, Any] = {"max_tokens": summary_len}
    if prompt_paras:
        paras.update(prompt_paras)
    prompt, temperature, top_p, max_tokens = build_prompt(
        "summary-images",
        text,
        "",
        paras=paras,
    )
    resolved_model = model or default_model("vision")
    if not resolved_model:
        return AssetSummary(title=asset_title_hint)
    parsed = _call_llm(
        prompt=prompt,
        model=resolved_model,
        temperature=temperature,
        top_p=top_p,
        max_tokens=max_tokens,
        image_paths=image_paths,
        usage_task=usage_task,
        expect_json=True,
        output_schema=build_output_schema("summary-images", paras=paras),
        channel="vision",
    )
    if isinstance(parsed, dict):
        return AssetSummary(
            title=str(parsed.get("title", "")).strip() or asset_title_hint,
            summary=str(parsed.get("summary", "")).strip(),
            entities=_split_entities(parsed.get("entities")),
            kind="figure",
        )
    return AssetSummary(title=asset_title_hint)


def transcribe(
    *,
    image_paths: list[str],
    model: str | None = None,
    max_tokens: int = 1500,
    usage_task: str = "summary.transcribe",
    prompt_paras: dict[str, Any] | None = None,
) -> str:
    """Single OCR primitive (§4.2): transcribe page/image text verbatim.

    Replaces the former ``ocr-image`` (image track) and ``page-memory-vlm-ocr``
    (page track) duplicates. Returns the transcribed text, or ``""`` when nothing
    is readable / the call fails.
    """
    image_paths = [p for p in image_paths if p and os.path.exists(p)]
    if not image_paths:
        return ""
    resolved_model = model or default_model("vision")
    if not resolved_model:
        return ""
    paras: dict[str, Any] = {"max_tokens": max_tokens}
    if prompt_paras:
        paras.update(prompt_paras)
    prompt, temperature, top_p, _max_tokens = build_prompt(
        "transcribe", "", "", paras=paras
    )
    parsed = _call_llm(
        prompt=prompt,
        model=resolved_model,
        temperature=temperature,
        top_p=top_p,
        max_tokens=max_tokens,
        image_paths=image_paths,
        usage_task=usage_task,
        expect_json=True,
        output_schema=build_output_schema("transcribe", paras=paras),
        channel="vision",
    )
    if isinstance(parsed, dict):
        return str(parsed.get("text", "")).strip()
    if isinstance(parsed, str):
        return parsed.strip()
    return ""
