"""PDF outline self-check and compact tree digest for VLM confirm."""

from __future__ import annotations

from typing import Any

from app.services.document_parser.structure.body_boundary import (
    clean_toc_title,
    normalize_heading_label,
    normalize_match_text,
)

_DEFAULT_DIGEST_TITLE_CHARS = 80


def flatten_outline_entries(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Flatten nested outline roots into ``heading`` / ``level`` / ``page`` rows."""
    entries: list[dict[str, Any]] = []

    def walk(items: list[dict[str, Any]]) -> None:
        for node in items:
            title = str(node.get("title") or "").strip()
            if not title:
                continue
            level = node.get("level")
            try:
                level_i = int(level) if level is not None else 1
            except (TypeError, ValueError):
                level_i = 1
            page = node.get("page")
            entry: dict[str, Any] = {
                "heading": title,
                "level": level_i,
                "page": page if page is None else int(page),
            }
            entries.append(entry)
            children = node.get("children") or []
            if isinstance(children, list) and children:
                walk([child for child in children if isinstance(child, dict)])

    walk([node for node in nodes if isinstance(node, dict)])
    return entries


def verify_entries(
    entries: list[dict[str, Any]],
    page_texts: dict[int, str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Keep entries whose title appears on the pointed physical page.

    Entries without a page (null-page parents) are kept without text checks.
    Failures drop only that entry; this is not a gate.
    """
    kept: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    for entry in entries:
        page = entry.get("page")
        if page is None:
            kept.append(entry)
            continue
        try:
            page_i = int(page)
        except (TypeError, ValueError):
            dropped.append(entry)
            continue
        if _title_on_page(str(entry.get("heading") or ""), page_i, page_texts):
            kept.append(entry)
        else:
            dropped.append(entry)
    return kept, dropped


def verified_outline_rows(
    entries: list[dict[str, Any]],
    kept: list[dict[str, Any]],
    page_texts: dict[int, str],
) -> list[dict[str, Any]]:
    """Preserve rejected ancestors as boundaries while walking the source order."""
    verified = {id(entry) for entry in kept if entry["page"] is not None}
    rows: list[dict[str, Any]] = []
    missing: dict[str, Any] | None = None
    fallback_pages: set[int] = set()
    for position, entry in enumerate(entries, 1):
        level = entry["level"]
        page = entry["page"]
        if missing and level <= missing["level"]:
            missing = None
            fallback_pages.clear()
        if id(entry) not in verified or len(normalize_heading_label(entry["heading"])) < 2:
            if missing is None:
                missing = {**entry, "source_position": position}
            continue
        if missing:
            # A bookmark can point to a divider immediately before its title.
            # Restore only with independent evidence on the child's page.
            if (
                not fallback_pages
                and missing["page"] == page - 1
                and level == missing["level"] + 1
                and _title_on_page(missing["heading"], page, page_texts)
                and len(normalize_heading_label(missing["heading"])) >= 2
            ):
                rows.append({
                    "heading": missing["heading"], "level": missing["level"],
                    "physical_page": page, "source_position": missing["source_position"],
                })
                missing = None
            else:
                if page not in fallback_pages:
                    rows.append({
                        "heading": f"Page {page}", "level": missing["level"],
                        "physical_page": page, "source_position": position,
                        "unresolved_parent": True,
                    })
                    fallback_pages.add(page)
                continue
        rows.append({
            "heading": entry["heading"], "level": level,
            "physical_page": page, "source_position": position,
        })
    return rows


def build_tree_digest_from_entries(
    entries: list[dict[str, Any]],
    *,
    max_title_chars: int = _DEFAULT_DIGEST_TITLE_CHARS,
) -> str:
    """Compact outline digest for a single true/false VLM confirm call."""
    lines: list[str] = []
    for entry in entries:
        heading = str(entry.get("heading") or "").strip()
        if not heading:
            continue
        try:
            level = int(entry.get("level") or 1)
        except (TypeError, ValueError):
            level = 1
        indent = "  " * max(level - 1, 0)
        clipped = (
            heading if len(heading) <= max_title_chars else heading[:max_title_chars]
        )
        lines.append(f"{indent}L{level} {clipped}")
    return "\n".join(lines)


def _title_on_page(title: str, page: int, page_texts: dict[int, str]) -> bool:
    needle = normalize_match_text(clean_toc_title(title) or title)
    if not needle:
        return False
    haystack = normalize_match_text(page_texts.get(page, ""))
    return bool(haystack) and needle in haystack
