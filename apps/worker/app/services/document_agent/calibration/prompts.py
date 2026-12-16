"""Shared VLM prompts for printed→physical section-start verification."""

from __future__ import annotations

import json
from typing import Any

# Section-start verify for one expected page (bisect, tail verify).
SECTION_START_ANSWER_KEYS = {
    "found": (
        "boolean, true when that section starts on one of these pages "
        "(exact heading or accepted variant)"
    ),
    "found_page": "number|null, the physical page number where it starts",
}


def _variant_rules() -> str:
    return (
        "Count as a match when either:\n"
        "(1) Exact: the page's main heading matches the given title as written; or\n"
        "(2) Variant: the page's main heading is clearly the same section, "
        "even if a number/letter prefix differs or a document-id/code suffix "
        "appears on only one side "
        "(e.g. given title '3.2 Foo' ↔ page heading 'Foo'; "
        "given title 'Foo (DOC-12)' ↔ page heading 'Foo'; "
        "given title 'A.1 Foo Bar' ↔ page heading 'Foo Bar').\n"
        "Do NOT count: a contents-list line, a running header/footer, or "
        "a passing mention inside ordinary body paragraphs."
    )


def calibration_skill_rules(ctx: Any) -> str:
    """Skill addon for calibration, gated by the coarse ``routing_category``."""
    from app.services.page_memory.fine_skills import (
        joined_skill_addon,
        resolve_active_fine_skill_names,
        resolve_fine_skills,
    )

    profile = getattr(getattr(ctx, "blackboard", None), "document_profile", None)
    return joined_skill_addon(
        resolve_fine_skills(resolve_active_fine_skill_names(profile=profile)),
        "calibration_prompt_addon",
    )


def _rules_block(skill_rules: str) -> str:
    rules = _variant_rules()
    return f"{rules}\n{skill_rules}" if skill_rules else rules


def build_section_start_question(title: str, skill_rules: str = "") -> str:
    """Ask whether ``title`` starts as a body heading on the provided pages."""
    return (
        f"Does the section titled {title!r} START on one of these pages as a "
        "body heading (where that section begins)?\n"
        f"{_rules_block(skill_rules)}\n"
        "Report the physical page number from the page label above each image."
    )


def title_start_signal_keys(title: str, page: int) -> dict[str, str]:
    """Yes/no signals the VLM answers about one candidate page for ``title``.

    ``title_start_confirmed`` combines them; the contents-list and body-text
    signals are recorded only, to show why a page was rejected.
    """
    quoted = json.dumps(title, ensure_ascii=False)
    return {
        "title_as_heading": (
            f"boolean, true when the title {quoted} appears on page {page} as a "
            "visually prominent heading, anywhere on the page including mid-page"
        ),
        "title_in_header_footer": (
            f"boolean, true when the title {quoted} appears on page {page} in the "
            "running header or footer area"
        ),
        "title_in_contents_list": (
            f"boolean, true when the title {quoted} appears on page {page} as a "
            "line of a table of contents or an index"
        ),
        "title_in_body_text": (
            f"boolean, true when the title {quoted} is mentioned on page {page} "
            "inside ordinary sentences of body text"
        ),
        "section_starts_here": (
            f"boolean, true when the section {quoted} begins on page {page}: the "
            "material before it (the previous page, or the part of page "
            f"{page} above it) belongs to something else, and the material of "
            f"{quoted} starts on page {page}"
        ),
        "content_matches": (
            f"boolean, true when the content of page {page} and the pages after "
            f"it is about {quoted} or continues it"
        ),
    }


def build_title_start_question(
    title: str,
    page: int,
    context_pages: list[int],
    skill_rules: str = "",
) -> str:
    """Ask about one candidate page; ``context_pages`` are shown for comparison."""
    quoted = json.dumps(title, ensure_ascii=False)
    question = f"Judge only page {page}: does the section titled {quoted} start on it?"
    if context_pages:
        shown = ", ".join(str(item) for item in context_pages)
        question += f" Pages {shown} are shown only for comparison."
    question += (
        f"\nCount a heading as the title {quoted} also when it differs only by a "
        "numbering prefix, a document-code suffix, letter case or spacing.\n"
        f"Answer each field about page {page} independently with true or false."
    )
    return f"{question}\n{skill_rules}" if skill_rules else question


def title_start_confirmed(signals: dict[str, bool]) -> bool:
    """The page starts the section, and the title shows as a heading or in a margin."""
    return (
        signals["section_starts_here"]
        and signals["content_matches"]
        and (signals["title_as_heading"] or signals["title_in_header_footer"])
    )


def coerce_found(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes"}
    return False


def coerce_found_page(value: Any, *, pages: list[int]) -> int | None:
    try:
        page = int(value)
    except (TypeError, ValueError):
        return None
    return page if page in pages else None

