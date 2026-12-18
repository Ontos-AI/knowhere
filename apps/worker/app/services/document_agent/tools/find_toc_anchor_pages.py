"""Scan PDF text for TOC anchor pages and render their PNGs for VLM inspection."""

from __future__ import annotations

import math
import time
from collections import defaultdict
from typing import Any, Literal

from app.services.document_agent.manifest import (
    PAGE_VECTORS_ON_DEMAND_SETTING,
    VISUAL_PAGE_QUERY_SETTING,
    TocAnchorPage,
    ToolContext,
    ToolResult,
)
from app.services.document_agent.pdf_text import (
    PageTextBands,
    line_fingerprint,
    page_bands_map,
)
from app.services.document_agent.registry import has_page_full_text, has_page_labels, register_tool
from app.services.document_parser.profiling.domain_taxonomy import (
    ECONOMY_BUSINESS_FINANCE_CODE,
)
from app.services.document_parser.structure.body_boundary import normalize_match_text
from app.services.document_agent.visual import render_pages
from gevent import sleep
from loguru import logger
from shared.core.config import settings

# CJK and English TOC keywords used for first-pass anchor detection.
TOC_KEYWORDS = frozenset({"目录", "目次", "contents", "table of contents"})
# Strict extras for every domain: match line-start only.
# Exhibit lists appear in filings, contracts, and legal documents alike.
GLOBAL_PREFIX_TOC_KEYWORDS = frozenset({"exhibit index"})
# Domain extras: only when that IPTC category was picked; match line-start only.
DOMAIN_PREFIX_TOC_KEYWORDS: dict[str, frozenset[str]] = {
    # SEC filings: "index to/of …" covers financial statements and exhibits.
    ECONOMY_BUSINESS_FINANCE_CODE: frozenset({"index to", "index of"}),
}

MAX_ANCHOR_CANDIDATES = 20
# English keywords must sit at a line edge once candidates overflow; CJK 目录/目次 are exempt.
EDGE_ANCHORED_KEYWORDS = frozenset({"contents", "table of contents"})
MIN_CONSECUTIVE_DUPLICATE_RUN = 2
# On-demand page vectors search only the front of the document for a TOC:
# the first max(TOC_VISUAL_FRONT_MIN_PAGES, ceil(page_count * share)) pages.
TOC_VISUAL_FRONT_MIN_PAGES = 30
TOC_VISUAL_FRONT_PAGE_SHARE = 0.1


def toc_visual_end_page(page_count: int) -> int:
    """Last page of the front window searched by on-demand TOC page vectors."""
    return max(
        TOC_VISUAL_FRONT_MIN_PAGES,
        math.ceil(page_count * TOC_VISUAL_FRONT_PAGE_SHARE),
    )


def _prefix_toc_keywords_for_categories(categories: object) -> frozenset[str]:
    keywords: set[str] = set(GLOBAL_PREFIX_TOC_KEYWORDS)
    if not isinstance(categories, list):
        return frozenset(keywords)
    codes = {str(code) for code in categories}
    for code, extras in DOMAIN_PREFIX_TOC_KEYWORDS.items():
        if code in codes:
            keywords.update(extras)
    return frozenset(keywords)


def _all_scan_keywords(
    *,
    prefix_keywords: frozenset[str] = frozenset(),
) -> frozenset[str]:
    return TOC_KEYWORDS | prefix_keywords


def _max_keyword_split_lines(keywords: frozenset[str]) -> int:
    return max((len(keyword) for keyword in keywords), default=1)


def _match_toc_keyword_parts(
    parts: list[str],
    keywords: frozenset[str],
) -> str | None:
    candidates = {normalize_match_text(parts[0])} if parts else set()
    for part in parts[1:]:
        next_candidates: set[str] = set()
        for prefix in candidates:
            for separator in ("", " "):
                candidate = normalize_match_text(f"{prefix}{separator}{part}")
                if any(keyword.startswith(candidate) for keyword in keywords):
                    next_candidates.add(candidate)
        candidates = next_candidates
        if not candidates:
            return None
    return next((candidate for candidate in candidates if candidate in keywords), None)


def _merge_keyword_split_lines(
    lines: list[str],
    keywords: frozenset[str],
) -> list[tuple[str, int, int]]:
    """Merge consecutive lines that together exactly equal one TOC keyword.

    Only repairs newlines inside known keywords (e.g. 目+录, Table of+Contents).
    Does not join arbitrary page text windows.
    """
    merged: list[tuple[str, int, int]] = []
    index = 0
    max_parts = _max_keyword_split_lines(keywords)
    while index < len(lines):
        joined: tuple[str, int, int] | None = None
        upper = min(max_parts, len(lines) - index)
        for part_count in range(upper, 1, -1):
            parts = [lines[index + offset].strip() for offset in range(part_count)]
            keyword = _match_toc_keyword_parts(parts, keywords)
            if keyword is None:
                continue
            joined = (keyword, index, index + part_count - 1)
            break
        if joined is not None:
            merged.append(joined)
            index = joined[2] + 1
            continue
        merged.append((lines[index], index, index))
        index += 1
    return merged


def _match_toc_keyword_in_line(
    normalized_line: str,
    *,
    keywords: frozenset[str],
    prefix_keywords: frozenset[str],
) -> str | None:
    """Return the longest matching TOC keyword for a normalized line.

    Base keywords use containment; domain extras require a line-start prefix.
    """
    if not normalized_line:
        return None
    contained = next(
        (
            keyword
            for keyword in sorted(keywords - prefix_keywords, key=len, reverse=True)
            if keyword in normalized_line
        ),
        None,
    )
    prefixed = next(
        (
            keyword
            for keyword in sorted(prefix_keywords, key=len, reverse=True)
            if normalized_line.startswith(keyword)
        ),
        None,
    )
    if contained is None:
        return prefixed
    if prefixed is None:
        return contained
    return contained if len(contained) >= len(prefixed) else prefixed


def _find_toc_text_matches(
    lines: list[str],
    *,
    keywords: frozenset[str],
    prefix_keywords: frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    """Match TOC keywords after keyword-split repair.

    Cross-line handling stays keyword-internal only (e.g. 目+录). Base keywords
    use ``keyword in normalized_line``; domain extras require line-start only.
    """
    matches: list[dict[str, Any]] = []
    candidate_lines = (
        _merge_keyword_split_lines(lines, keywords)
        if settings.TOC_CANDIDATE_JOIN_SPLIT_LINES
        else [(line, index, index) for index, line in enumerate(lines)]
    )
    for raw_line, start_idx, end_idx in candidate_lines:
        keyword = _match_toc_keyword_in_line(
            normalize_match_text(raw_line),
            keywords=keywords,
            prefix_keywords=prefix_keywords,
        )
        if keyword is None:
            continue
        matches.append(
            {
                "raw_line": raw_line.strip(),
                "line_index": start_idx,
                "line_end_index": end_idx,
                "match_kind": f"keyword:{keyword}",
            }
        )
    return matches


def _scan_toc_matches(
    bands_by_page: dict[int, PageTextBands],
    *,
    page_count: int,
    prefix_keywords: frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    keywords = _all_scan_keywords(prefix_keywords=prefix_keywords)
    matches: list[dict[str, Any]] = []
    for page in range(1, page_count + 1):
        sleep(0)
        bands = bands_by_page.get(page)
        if bands is None:
            continue
        texts = [" ".join(line.text.split()) for line in bands.lines]
        for match in _find_toc_text_matches(
            texts,
            keywords=keywords,
            prefix_keywords=prefix_keywords,
        ):
            covered = bands.lines[match["line_index"] : match["line_end_index"] + 1]
            matches.append(
                {
                    "page": page,
                    **match,
                    "region": covered[0].region,
                    "fingerprint": "\n".join(
                        line_fingerprint(line) for line in covered
                    ),
                }
            )
    return matches


def _match_pages(matches: list[dict[str, Any]]) -> set[int]:
    return {int(match["page"]) for match in matches}


def _consecutive_runs(pages: list[int]) -> list[list[int]]:
    runs: list[list[int]] = []
    for page in pages:
        if runs and page == runs[-1][-1] + 1:
            runs[-1].append(page)
        else:
            runs.append([page])
    return runs


def _drop_consecutive_duplicate_pages(
    matches: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Drop pages whose hit signature repeats on consecutive page numbers.

    A TOC start page is followed by TOC continuation or body pages, neither of
    which repeats the same heading line with the same region, paragraph height
    and font. Identical signatures on adjacent pages are running headers or
    footers (e.g. a "Table of Contents" link printed on every page).
    """
    fingerprints_by_page: dict[int, list[str]] = defaultdict(list)
    for match in matches:
        fingerprints_by_page[int(match["page"])].append(str(match["fingerprint"]))

    pages_by_signature: dict[tuple[str, ...], list[int]] = defaultdict(list)
    for page, fingerprints in fingerprints_by_page.items():
        pages_by_signature[tuple(sorted(fingerprints))].append(page)

    dropped: set[int] = set()
    for signature, pages in pages_by_signature.items():
        for run in _consecutive_runs(sorted(pages)):
            if len(run) >= MIN_CONSECUTIVE_DUPLICATE_RUN:
                dropped.update(run)
                logger.info(
                    "[find.toc_anchor_pages] consecutive duplicate signature "
                    "{!r} on pages {}-{} dropped",
                    signature[0],
                    run[0],
                    run[-1],
                )
    return [match for match in matches if int(match["page"]) not in dropped]


def _keyword_at_line_edge(raw_line: str, keyword: str) -> bool:
    normalized = normalize_match_text(raw_line)
    return normalized.startswith(keyword) or normalized.endswith(keyword)


def _filter_edge_anchored(matches: list[dict[str, Any]]) -> list[dict[str, Any]]:
    kept: list[dict[str, Any]] = []
    for match in matches:
        keyword = str(match["match_kind"]).removeprefix("keyword:")
        if keyword not in EDGE_ANCHORED_KEYWORDS or _keyword_at_line_edge(
            str(match["raw_line"]), keyword
        ):
            kept.append(match)
    return kept


def _filter_body_region(matches: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [match for match in matches if match["region"] == "body"]


def _select_anchor_pages(
    matches: list[dict[str, Any]],
    *,
    visual_pages: set[int] | None = None,
    is_scanned: bool = False,
) -> tuple[set[int], dict[str, Any]]:
    """Select TOC candidate pages from text matches and visual candidates.

    ``MAX_ANCHOR_CANDIDATES`` caps text matches only: text still over it after
    narrowing is dropped. Visual candidates never count toward the cap and are
    always kept.
    """
    raw_text_pages = _match_pages(matches)
    visual = set(visual_pages or ())
    narrowing: dict[str, Any] = {"raw": len(raw_text_pages)}
    if visual:
        narrowing["visual"] = len(visual)

    filtered = matches
    if not is_scanned:
        if settings.TOC_CANDIDATE_DROP_REPEATED_LINES:
            filtered = _drop_consecutive_duplicate_pages(filtered)
            narrowing["after_dedup"] = len(_match_pages(filtered))
        if len(_match_pages(filtered)) > MAX_ANCHOR_CANDIDATES:
            filtered = _filter_edge_anchored(filtered)
            narrowing["after_edge"] = len(_match_pages(filtered))
        if len(_match_pages(filtered)) > MAX_ANCHOR_CANDIDATES:
            filtered = _filter_body_region(filtered)
            narrowing["after_body"] = len(_match_pages(filtered))

    selected_text_pages = _match_pages(filtered)
    if len(selected_text_pages) > MAX_ANCHOR_CANDIDATES:
        narrowing["gave_up"] = True
        selected_text_pages = set()

    candidate = selected_text_pages | visual
    if visual or is_scanned:
        narrowing["union"] = len(candidate)
    return candidate, narrowing


def _anchor_source(
    page: int,
    *,
    text_pages: set[int],
    visual_pages: set[int],
) -> Literal["text_scan", "visual", "hybrid"]:
    in_text = page in text_pages
    in_visual = page in visual_pages
    if in_text and in_visual:
        return "hybrid"
    if in_visual:
        return "visual"
    return "text_scan"


@register_tool(
    name="find.toc_anchor_pages",
    description=(
        "Scan Stage-0 line records for TOC keywords, narrow running headers on "
        "born-digital PDFs, union with visual TOC candidate pages, and render PNGs."
    ),
    preconditions=(has_page_labels, has_page_full_text),
)
def find_toc_anchor_pages(ctx: ToolContext, _args: dict[str, Any]) -> ToolResult:
    start = time.monotonic()
    total_pages = ctx.blackboard.page_count

    profile = ctx.blackboard.document_profile
    is_scanned = bool(getattr(profile, "is_scanned", False))
    prefix_keywords = _prefix_toc_keywords_for_categories(
        getattr(profile, "category", None)
    )
    logger.info(
        "[find.toc_anchor_pages] line-start TOC keywords enabled: {}",
        sorted(prefix_keywords),
    )
    keyword_matches = _scan_toc_matches(
        page_bands_map(ctx.blackboard.page_full_text_cache),
        page_count=total_pages,
        prefix_keywords=prefix_keywords,
    )
    text_pages = _match_pages(keyword_matches)
    visual_query = ctx.settings.get(VISUAL_PAGE_QUERY_SETTING)
    visual_end_page = (
        toc_visual_end_page(int(total_pages or 0))
        if ctx.settings.get(PAGE_VECTORS_ON_DEMAND_SETTING)
        else None
    )
    visual_pages = (
        {
            int(page)
            for page in visual_query(
                sorted(_all_scan_keywords(prefix_keywords=prefix_keywords)),
                end_page=visual_end_page,
            )
        }
        if visual_query is not None
        else set()
    )
    anchor_pages, narrowing = _select_anchor_pages(
        keyword_matches,
        visual_pages=visual_pages,
        is_scanned=is_scanned,
    )
    logger.info("[find.toc_anchor_pages] candidate narrowing: {}", narrowing)
    if narrowing.get("gave_up"):
        logger.warning(
            "[find.toc_anchor_pages] still > {} text candidates after all "
            "narrowing; dropping them and keeping {} visual candidates",
            MAX_ANCHOR_CANDIDATES,
            len(visual_pages),
        )

    if not anchor_pages:
        ctx.blackboard.toc_anchor_pages = []
        return ToolResult(
            status="ok",
            payload={"anchor_count": 0},
            latency_ms=int((time.monotonic() - start) * 1000),
            output_summary={"anchor_count": 0, "pages": [], "narrowing": narrowing},
        )

    rendered = render_pages(
        ctx,
        sorted(anchor_pages),
        folder_name="toc_pages",
        prefix="toc_anchor",
        dpi=int(ctx.settings.get("toc_png_dpi", "144")),
    )

    anchors: list[TocAnchorPage] = []
    for item in rendered:
        page = int(item["page"])
        source = _anchor_source(
            page,
            text_pages=text_pages,
            visual_pages=visual_pages,
        )
        anchors.append(
            TocAnchorPage(page=page, png_path=item["png_path"], source=source)
        )

    ctx.blackboard.toc_anchor_pages = anchors
    logger.info(
        "[find.toc_anchor_pages] found {} anchor pages: {}",
        len(anchors),
        [a.page for a in anchors],
    )

    return ToolResult(
        status="ok",
        payload={"anchor_count": len(anchors)},
        latency_ms=int((time.monotonic() - start) * 1000),
        output_summary={
            "anchor_count": len(anchors),
            "pages": [a.to_dict() for a in anchors],
            "narrowing": narrowing,
        },
    )
