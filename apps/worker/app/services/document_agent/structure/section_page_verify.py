"""Section-start page verification via ``inspect.pages``.

Confirms whether a candidate physical page is the true START of a TOC title;
no heuristic fallback. ``verify_section_page_choice`` asks one question about
an expected page (bisect and tail verify). ``check_title_start_page`` judges
one candidate of the title search (null-page probe and calibration) with
yes/no signals that code combines.

``inspect_pages`` is imported lazily so ``anchoring_primitives`` → this module
does not race ``tools.__init__`` → anchoring.
"""

from __future__ import annotations

from typing import Any

from app.services.document_agent.calibration.prompts import (
    SECTION_START_ANSWER_KEYS,
    build_section_start_question,
    build_title_start_question,
    calibration_skill_rules,
    coerce_found,
    coerce_found_page,
    title_start_confirmed,
    title_start_signal_keys,
)
from app.services.document_agent.manifest import ToolContext
from app.services.document_agent.structure.hierarchy_locator import TitleMatch


def verify_section_page_choice(
    *,
    ctx: ToolContext | None,
    title: str,
    candidate_matches: list[TitleMatch],
    candidate_page_cap: int,
) -> dict[str, Any]:
    candidates = candidate_matches[: max(candidate_page_cap, 1)]
    pages = [match.page for match in candidates]
    if not candidates:
        return {
            "selected_page": None,
            "candidate_pages": [],
            "source": "inspect_vlm",
            "reason": "no candidates",
        }
    if ctx is None:
        return {
            "selected_page": None,
            "candidate_pages": pages,
            "source": "inspect_vlm",
            "reason": "ctx missing",
        }

    from app.services.document_agent.tools.inspect_pages import inspect_pages

    result = inspect_pages(
        ctx,
        {
            "pages": pages,
            "page_cap": len(pages),
            "question": build_section_start_question(
                title, calibration_skill_rules(ctx)
            ),
            "answer_keys": SECTION_START_ANSWER_KEYS,
            "folder_name": "calibration_verify",
            "prefix": "verify",
            "usage_task": "calibration.verify_section_page",
        },
    )
    if result.status != "ok":
        return {
            "selected_page": None,
            "candidate_pages": pages,
            "source": "inspect_vlm",
            "reason": result.error or "inspect.pages failed",
            "inspect_error": True,
            "latency_ms": result.latency_ms,
            "tokens_used": result.tokens_used,
        }

    fields = (result.payload or {}).get("fields") or {}
    found_page = coerce_found_page(fields.get("found_page"), pages=pages)
    found = coerce_found(fields.get("found")) and found_page is not None
    if not found:
        return {
            "selected_page": None,
            "candidate_pages": pages,
            "source": "inspect_vlm",
            "reason": str((result.payload or {}).get("answer") or "not found"),
            "latency_ms": result.latency_ms,
            "tokens_used": result.tokens_used,
        }
    return {
        "selected_page": found_page,
        "candidate_pages": pages,
        "source": "inspect_vlm",
        "reason": str((result.payload or {}).get("answer") or ""),
        "latency_ms": result.latency_ms,
        "tokens_used": result.tokens_used,
    }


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
            "folder_name": "calibration_verify",
            "prefix": "verify",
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
