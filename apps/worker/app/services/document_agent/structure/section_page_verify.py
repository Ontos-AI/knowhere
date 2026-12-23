"""Section-start page verification via ``inspect.pages``.

Confirms whether a candidate physical page is the true START of a TOC title;
no heuristic fallback. ``check_title_start_page`` judges one page, shown with
its neighbours, from yes/no signals that code combines. Shared by the title
search (null-page probe and calibration), tail verify and bisect.

``inspect_pages`` is imported lazily so ``anchoring_primitives`` → this module
does not race ``tools.__init__`` → anchoring.
"""

from __future__ import annotations

from typing import Any

from app.services.document_agent.calibration.prompts import (
    build_title_start_question,
    calibration_skill_rules,
    coerce_found,
    title_start_confirmed,
    title_start_signal_keys,
)
from app.services.document_agent.manifest import ToolContext


# Pages after a candidate shown with it (and the page before it) for comparison.
TITLE_START_PAGES_AFTER = 3


def title_start_context_pages(*, page: int, right: int) -> list[int]:
    """The page before ``page`` and up to ``TITLE_START_PAGES_AFTER`` after it, within ``right``."""
    before = [page - 1] if page > 1 else []
    after = range(page + 1, min(page + TITLE_START_PAGES_AFTER, right) + 1)
    return [*before, *after]


def load_title_start_images(ctx: ToolContext, pages: list[int]) -> list[dict[str, Any]]:
    """Page images for the start checks; a document renders each page once."""
    from app.services.document_agent.visual import render_pages

    return ctx.title_search.load_page_images(
        pages,
        lambda missing: render_pages(
            ctx,
            missing,
            folder_name="calibration_verify",
            prefix="verify",
            timeout=120,
        ),
    )


def check_title_start_page(
    *,
    ctx: ToolContext,
    title: str,
    page: int,
    context_pages: list[int],
) -> dict[str, Any]:
    """Judge whether ``title`` starts on ``page``; ``context_pages`` are for comparison.

    The VLM answers each signal of ``title_start_signal_keys`` about ``page``
    and ``title_start_confirmed`` decides. Returns ``confirmed``, the
    ``signals``, the VLM ``reason`` and usage; ``inspect_error`` is set when
    the pages could not be inspected.
    """
    from app.services.document_agent.tools.inspect_pages import inspect_pages

    shown = sorted({page, *context_pages})
    answer_keys = title_start_signal_keys(title, page)
    result = inspect_pages(
        ctx,
        {
            "pages": shown,
            "page_cap": len(shown),
            "question": build_title_start_question(
                title,
                page,
                [item for item in shown if item != page],
                calibration_skill_rules(ctx),
            ),
            "answer_keys": answer_keys,
            "rendered_pages": load_title_start_images(ctx, shown),
            "usage_task": "calibration.verify_section_page",
        },
    )
    if result.status != "ok":
        return {
            "confirmed": False,
            "signals": {},
            "reason": result.error or "inspect.pages failed",
            "inspect_error": True,
            "tokens_used": result.tokens_used,
        }

    fields = (result.payload or {}).get("fields") or {}
    signals = {key: coerce_found(fields.get(key)) for key in answer_keys}
    return {
        "confirmed": title_start_confirmed(signals),
        "signals": signals,
        "reason": str((result.payload or {}).get("answer") or ""),
        "inspect_error": False,
        "tokens_used": result.tokens_used,
    }
