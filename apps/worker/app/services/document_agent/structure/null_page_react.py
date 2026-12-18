"""Find the physical page where a TOC title starts.

``locate_title_start`` is shared by the null-page probe (TOC nodes with
``printed_page=None``, parents before children; a parent whose start is
forced by its first child is inferred instead) and calibration. Each search round
collects candidate pages in ``[left, right]``: text hits on body pages and
page-image vector neighbours. The VLM then checks one page per round, the
lowest candidate not yet rejected (or the nearest to a given reference page),
beside its neighbouring pages; code decides
from its yes/no answers. A candidate page, including a single unique text hit,
never becomes the start without that visual confirmation. When the page is
rejected the planner may rewrite the query or strip running margins and search
again.
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Any, cast

from loguru import logger

from app.services.document_agent.manifest import (
    PAGE_VECTORS_ON_DEMAND_SETTING,
    TITLE_LOCATE_CONCURRENCY,
    VISUAL_PAGE_QUERY_SETTING,
    ToolContext,
    fork_tool_context,
)
from app.services.document_agent.structure.hierarchy_locator import (
    TitleMatch,
    TitleNode,
    _is_rehome_match,
    first_leaf_start_under,
)
from app.services.document_agent.structure.section_page_verify import (
    check_title_start_page,
    title_start_context_pages,
)
from app.services.document_parser.structure.body_boundary import (
    normalize_match_text,
)
from shared.core.config import settings
from shared.services.retrieval.page_embedding_index import VISUAL_CANDIDATES_PER_KEYWORD
from shared.services.retrieval.word_tokens import CJK_IDEOGRAPHS, WORD_SYMBOLS

# Planner turns (a rewritten query or a margin strip) after the free seed
# full-title probe. Not a page count.
REACT_PLANNER_TURN_BUDGET = 3


def react_budget() -> int:
    """Return the planner turn budget."""
    return int(REACT_PLANNER_TURN_BUDGET)


# The shared word rule (``shared.services.retrieval.word_tokens``) on text
# normalized like every title match: each Chinese ideograph is a token, and a
# run of letters, digits and word symbols is one token. Letters and digits of
# every script join words, so titles outside English and Chinese keep theirs.
_TITLE_WORD_TOKEN = re.compile(
    rf"[{CJK_IDEOGRAPHS}]|(?:(?![{CJK_IDEOGRAPHS}])[^\W_]|[{WORD_SYMBOLS}])+"
)


_REACT_INSTRUCTIONS = """\
Return exactly one strict json object and no other text.
Fields: action is one of grep, strip_header, strip_footer, give_up; query is a string.

Ordered query strategy (follow this order; skip a step only if already tried
or not applicable to the given title / parent path). Pattern-level only —
do not invent document-specific titles:
1. Derive the semantic title body from the given title: strip leading
   number / letter / punctuation prefixes and trailing metadata qualifiers
   (document identifiers/codes, revision labels, and similar). The given title
   may be a merged heading (semantic body plus a code); still reduce it to the
   semantic body first. Grep that body before any metadata-only query.
2. When the parent path indicates appendices/annexes (or the title is a
   lettered appendix-style entry): grep the structural form
   "Appendix <letter>" using the letter taken from the title. Prefer this
   before inventing other phrases.
3. Only after the above: try other variants such as "Appendix <letter>" plus
   the title body, a shorter distinctive complete-line title variant, or
   another structural prefix (chapter / part / section / annex) when supported
   by the title or parent path.

Rules:
- Prefer queries specific enough to avoid running headers and passing mentions.
  Do not guess page numbers.
- If the last observation is no_line_hits, visual_rejected,
  empty_normalized_query, grep_tool_error, or duplicate_normalized_query, you
  must choose a different normalized query when using grep.
- Use strip_header or strip_footer at most once each when margin text causes
  false hits; either action re-runs the last query.
- Use give_up only when no useful untried query or strip action remains.
"""


def _react_history_item(item: dict[str, Any]) -> dict[str, Any]:
    """Planner-facing history only. Runtime audit fields stay on the attempt."""
    out: dict[str, Any] = {
        "action": item.get("action"),
        "query": item.get("query"),
        "normalized_query": item.get("normalized_query"),
        "hit_page_count": int(item.get("hit_page_count") or 0),
        "observation": item.get("observation"),
    }
    return out


def _next_located_bound(
    *,
    sibling_nodes: list[TitleNode],
    index: int,
    parent_titles: tuple[str, ...],
    overrides: dict[tuple[str, ...], TitleMatch],
) -> int | None:
    """Return the next sibling's own or earliest descendant start."""
    for later in sibling_nodes[index + 1 :]:
        path = (*parent_titles, later.path_segment)
        own = overrides.get(path)
        if own is not None:
            return int(own.page)
        descendant = first_leaf_start_under(later, parent_titles, overrides)
        if descendant is not None:
            return int(descendant)
    return None


def _title_word_tokens(text: str) -> list[str]:
    return _TITLE_WORD_TOKEN.findall(normalize_match_text(text))


def _separator_free_matches(tokens: list[str], wanted: str) -> int:
    """Runs of whole ``tokens`` that spell ``wanted`` once separators are dropped."""
    starts: set[int] = set()
    ends: set[int] = set()
    offset = 0
    for token in tokens:
        starts.add(offset)
        offset += len(token)
        ends.add(offset)
    joined = "".join(tokens)
    count = 0
    position = joined.find(wanted)
    while position >= 0:
        if position in starts and position + len(wanted) in ends:
            count += 1
        position = joined.find(wanted, position + 1)
    return count


def _separator_free_title_hits(
    *,
    texts: dict[int, str],
    query: str,
    whole_line: bool,
) -> dict[int, int]:
    """Match count per page of ``query`` with the separators between words ignored.

    "A1 Purpose" then matches "A.1 Purpose" and "Bench/Seat" matches
    "Bench∕Seat". A match starts and ends on word boundaries; with
    ``whole_line`` a line matches only as a whole.
    """
    wanted = "".join(_title_word_tokens(query))
    if not wanted:
        return {}
    hits: dict[int, int] = {}
    for page, text in texts.items():
        if whole_line:
            count = sum(
                1
                for line in text.splitlines()
                if "".join(_title_word_tokens(line)) == wanted
            )
        else:
            count = _separator_free_matches(_title_word_tokens(text), wanted)
        if count:
            hits[page] = count
    return hits


def _grep_title_text(
    *,
    ctx: ToolContext,
    query: str,
    left: int,
    right: int,
    body_pages: list[int],
) -> tuple[str, str, list[int], int]:
    """Search only ``body_pages ∩ [left, right]`` for ``query``.

    With ``TITLE_LOCATE_JOIN_SPLIT_LINES`` the whole page text is matched with
    line breaks collapsed, so a title split over several lines still hits;
    without it only a complete line equal to the query counts. Pages where
    the title matches only with the separators between its words ignored
    (``_separator_free_title_hits``) are added to the text search's hits.

    Returns ``(status, normalized_query_or_error, hit_pages, line_match_count)``.
    """
    from app.services.document_agent.pdf_text import page_content_map
    from app.services.document_agent.tools.grep_text import grep_text

    scope_pages = [page for page in body_pages if left <= page <= right]
    if not scope_pages:
        return "ok", normalize_match_text(query), [], 0

    body_set = set(scope_pages)
    view = ctx.blackboard.page_text_search_view
    if view is not None:
        texts = {
            int(page): str(view[page])
            for page in scope_pages
            if page in view
        }
    else:
        full = page_content_map(ctx.blackboard.page_full_text_cache)
        texts = {
            int(page): str(full[page])
            for page in scope_pages
            if page in full
        }
    if not texts:
        return "ok", normalize_match_text(query), [], 0

    whole_line = not settings.TITLE_LOCATE_JOIN_SPLIT_LINES
    previous_view = ctx.blackboard.page_text_search_view
    ctx.blackboard.page_text_search_view = texts
    try:
        result = grep_text(
            ctx,
            {
                "query": query,
                "whole_line": whole_line,
                "start_page": min(texts),
                "end_page": max(texts),
            },
        )
    finally:
        ctx.blackboard.page_text_search_view = previous_view

    if result.status != "ok":
        return "error", str(result.error or "grep.text failed"), [], 0
    payload = result.payload or {}
    grep_pages = {
        int(page)
        for page in (payload.get("hit_pages") or [])
        if int(page) in body_set
    }
    added = {
        page: count
        for page, count in _separator_free_title_hits(
            texts=texts, query=query, whole_line=whole_line
        ).items()
        if page not in grep_pages
    }
    return (
        "ok",
        str(payload.get("normalized_query") or ""),
        sorted(grep_pages | set(added)),
        int(payload.get("hit_count") or 0) + sum(added.values()),
    )


def _propose_react_query(
    *,
    title: str,
    parent_titles: tuple[str, ...],
    left: int,
    right: int,
    attempts: list[dict[str, Any]],
    turns_remaining: int,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    state = {
        "title": title,
        "parent_path": list(parent_titles),
        "physical_search_scope": [left, right],
        "turns_remaining": turns_remaining,
        # Scope-front checks are not a planner action.
        "previous_attempts": [
            _react_history_item(item)
            for item in attempts
            if item.get("action") != "scope_front"
        ],
    }
    prompt = (
        f"{_REACT_INSTRUCTIONS}\n\nCurrent state:\n"
        f"{json.dumps(state, ensure_ascii=False)}"
    )

    try:
        from shared.services.ai.llm_overrides import get_text_client

        client, model = get_text_client()
        raw, usage = client.chat_completion_with_usage(
            messages=cast(Any, [{"role": "user", "content": prompt}]),
            model=model,
            temperature=0.0,
            max_tokens=120,
            response_format={"type": "json_object"},
            usage_task="document_agent.null_page_title_react",
        )
        payload = json.loads(raw) if raw else {}
    except Exception as exc:
        logger.warning("[null_page_react] planner failed for {!r}: {}", title, exc)
        return None, {"error": f"planner failed: {exc}"}

    action = str(payload.get("action") or "").strip().lower()
    query = str(payload.get("query") or "").strip()
    if action not in {"grep", "give_up", "strip_header", "strip_footer"}:
        return None, {
            "error": f"unknown planner action: {action!r}",
            "usage": usage,
        }
    if action == "grep" and not query:
        return None, {"error": "planner returned empty grep query", "usage": usage}
    return {"action": action, "query": query}, {"usage": usage}


@dataclass(frozen=True)
class TitleCandidates:
    """Candidate start pages for one query in ``[left, right]``.

    ``pages`` is the sorted, de-duplicated union of the two channels. The
    channels are merged without scores: the page-image vectors only add pages
    the text search missed.
    """

    status: str
    normalized_query: str
    text_pages: list[int]
    line_match_count: int
    visual_pages: list[int]
    pages: list[int]
    error: str = ""


def _visual_candidate_pages(
    *,
    ctx: ToolContext,
    query: str,
    left: int,
    right: int,
) -> list[int]:
    """Nearest page-image vectors in ``[left, right]``; empty without vectors."""
    visual_query = ctx.settings.get(VISUAL_PAGE_QUERY_SETTING)
    if visual_query is None:
        return []
    return sorted(
        int(page)
        for page in visual_query([query], start_page=left, end_page=right)
    )


def collect_title_candidate_pages(
    *,
    ctx: ToolContext,
    query: str,
    left: int,
    right: int,
    body_pages: list[int],
    visual_query_prefix: str,
    rejected_pages: Collection[int],
) -> TitleCandidates:
    """Gather candidate start pages for ``query`` in ``[left, right]``.

    Text hits come from ``body_pages`` only; page-image neighbours are queried
    with ``visual_query_prefix + query``. When page vectors are embedded on
    demand, the neighbours are queried only once no text hit is left outside
    ``rejected_pages``. A text search error returns no pages.
    """
    status, needle_or_error, text_pages, line_match_count = _grep_title_text(
        ctx=ctx,
        query=query,
        left=left,
        right=right,
        body_pages=body_pages,
    )
    if status != "ok":
        return TitleCandidates(
            status=status,
            normalized_query="",
            text_pages=[],
            line_match_count=0,
            visual_pages=[],
            pages=[],
            error=needle_or_error,
        )
    text_first: bool = bool(ctx.settings.get(PAGE_VECTORS_ON_DEMAND_SETTING))
    visual_pages = (
        []
        if text_first and any(page not in rejected_pages for page in text_pages)
        else _visual_candidate_pages(
            ctx=ctx,
            query=f"{visual_query_prefix}{query}",
            left=left,
            right=right,
        )
    )
    return TitleCandidates(
        status=status,
        normalized_query=needle_or_error,
        text_pages=list(text_pages),
        line_match_count=line_match_count,
        visual_pages=visual_pages,
        pages=sorted({*text_pages, *visual_pages}),
    )


@dataclass(frozen=True)
class TitleStartPageCheck:
    page: int
    confirmed: bool
    reason: str
    tokens_used: int
    # The page could not be inspected; it is neither confirmed nor rejected.
    inspect_error: bool = False
    # The VLM's yes/no answers that ``confirmed`` was computed from.
    signals: dict[str, bool] = field(default_factory=dict)
    context_pages: tuple[int, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "page": self.page,
            "confirmed": self.confirmed,
            "reason": self.reason,
            "tokens_used": self.tokens_used,
            "inspect_error": self.inspect_error,
            "signals": dict(self.signals),
            "context_pages": list(self.context_pages),
        }


def confirm_title_start_page(
    *,
    ctx: ToolContext,
    title: str,
    page: int,
    context_pages: list[int],
) -> TitleStartPageCheck:
    """Ask the VLM whether the section ``title`` starts on ``page``.

    ``context_pages`` are shown beside ``page`` for comparison only.
    """
    result = check_title_start_page(
        ctx=ctx,
        title=title,
        page=page,
        context_pages=context_pages,
    )
    return TitleStartPageCheck(
        page=page,
        confirmed=bool(result["confirmed"]),
        reason=str(result.get("reason") or ""),
        tokens_used=int(result.get("tokens_used") or 0),
        inspect_error=bool(result.get("inspect_error")),
        signals=dict(result.get("signals") or {}),
        context_pages=tuple(context_pages),
    )


def locate_title_start(
    *,
    ctx: ToolContext,
    title: str,
    parent_titles: tuple[str, ...],
    left: int,
    right: int,
    body_pages: list[int],
    visual_query_prefix: str,
    reference_page: int | None = None,
) -> tuple[TitleMatch | None, list[dict[str, Any]], int, str]:
    """Find the page in ``[left, right]`` where the section ``title`` starts.

    Each round collects candidate pages and checks one of them: the page not
    yet rejected for this title that is nearest ``reference_page`` (the lower
    one on a tie), or the lowest such page without a reference, shown with
    the page before it and the pages after it
    (``title_start_context_pages``). A confirmed page is
    the start. When the full title misses, the planner may rewrite the query
    (``TITLE_LOCATE_QUERY_REWRITE``) or strip running margins, within the
    planner turn budget; each such turn checks one page again. Before each
    turn the next ``VISUAL_CANDIDATES_PER_KEYWORD`` body pages from the front
    of ``[left, right]`` are checked one by one, so a start whose page neither
    the text nor the page vectors find (a cover page without the TOC label)
    is still reached.

    Returns ``(match, attempts, visual_calls, result)``.
    """
    budget = react_budget()
    attempts: list[dict[str, Any]] = []
    attempted_needles: set[str] = set()
    stripped: set[str] = set()
    rejected_pages: set[int] = set()
    last_grep_query: str | None = None
    visual_calls = 0
    grep_loops_used = 0
    planner_turn = 0

    scope_front = [page for page in body_pages if left <= page <= right]
    scope_front_checked = 0

    # Each title starts from stored page text; strip views never cross titles.
    ctx.blackboard.page_text_search_view = None

    def _check_scope_front(planner_turn_index: int) -> TitleMatch | None:
        """Check the next front pages of the scope, one page per call."""
        nonlocal visual_calls, scope_front_checked

        batch = scope_front[
            scope_front_checked : scope_front_checked + VISUAL_CANDIDATES_PER_KEYWORD
        ]
        scope_front_checked += len(batch)
        pages = [page for page in batch if page not in rejected_pages]
        if not pages:
            return None
        checks: list[dict[str, Any]] = []
        attempt: dict[str, Any] = {
            "loop": planner_turn_index,
            "grep_loop": grep_loops_used,
            "action": "scope_front",
            "scope_front_pages": pages,
            "page_checks": checks,
            "hit_page_count": 0,
            "line_match_count": 0,
        }
        attempts.append(attempt)
        for page in pages:
            visual_calls += 1
            check = confirm_title_start_page(
                ctx=ctx,
                title=title,
                page=page,
                context_pages=title_start_context_pages(page=page, right=right),
            )
            checks.append(check.to_dict())
            if check.inspect_error:
                continue
            if not check.confirmed:
                rejected_pages.add(page)
                continue
            attempt["observation"] = "section_start_confirmed"
            attempt["visual_selected_page"] = page
            return TitleMatch(
                page=page,
                source="react_line_grep_vlm",
                matched_line=title,
                candidates=list(pages),
                evidence={
                    "accept": "react_line_grep_vlm",
                    "null_page_react": True,
                    "scope_front": True,
                    "candidate_pages": list(pages),
                    "page_checks": checks,
                },
            )
        attempt["observation"] = "visual_rejected"
        return None

    def _confirm_candidates(
        *,
        query: str,
        candidates: TitleCandidates,
        attempt: dict[str, Any],
    ) -> TitleMatch | None:
        nonlocal visual_calls

        checks: list[dict[str, Any]] = []
        selected_page: int | None = None
        inspect_failed = False
        open_pages = [item for item in candidates.pages if item not in rejected_pages]
        if open_pages and reference_page is not None:
            reference = reference_page
            page = min(open_pages, key=lambda item: (abs(item - reference), item))
        else:
            page = next(iter(open_pages), None)
        if page is not None:
            visual_calls += 1
            check = confirm_title_start_page(
                ctx=ctx,
                title=title,
                page=page,
                context_pages=title_start_context_pages(page=page, right=right),
            )
            checks.append(check.to_dict())
            if check.inspect_error:
                inspect_failed = True
            elif check.confirmed:
                selected_page = page
            else:
                rejected_pages.add(page)

        attempt["page_checks"] = checks
        attempt["visual_selected_page"] = selected_page
        if selected_page is None:
            attempt["observation"] = (
                "visual_tool_error" if inspect_failed else "visual_rejected"
            )
            attempts.append(attempt)
            return None

        attempt["observation"] = "section_start_confirmed"
        attempts.append(attempt)
        return TitleMatch(
            page=selected_page,
            source="react_line_grep_vlm",
            matched_line=query,
            candidates=list(candidates.pages),
            evidence={
                "accept": "react_line_grep_vlm",
                "null_page_react": True,
                "grep_loop": grep_loops_used,
                "normalized_query": attempt.get("normalized_query"),
                "candidate_pages": list(candidates.pages),
                "text_hit_pages": list(candidates.text_pages),
                "visual_pages": list(candidates.visual_pages),
                "page_checks": checks,
                "post_strip": attempt.get("post_strip"),
                "seed_full_title": attempt.get("seed_full_title"),
            },
        )

    def _apply_grep_result(
        *,
        query: str,
        planner_turn_index: int,
        count_grep_loop: bool,
        allow_duplicate: bool,
        post_strip: str | None,
        planner_meta: dict[str, Any],
        seed_full_title: bool = False,
    ) -> TitleMatch | None:
        nonlocal grep_loops_used, last_grep_query

        candidates = collect_title_candidate_pages(
            ctx=ctx,
            query=query,
            left=left,
            right=right,
            body_pages=body_pages,
            visual_query_prefix=visual_query_prefix,
            rejected_pages=rejected_pages,
        )
        needle = candidates.normalized_query
        if count_grep_loop and candidates.status == "ok" and needle and needle not in attempted_needles:
            grep_loops_used += 1
        attempt: dict[str, Any] = {
            "loop": planner_turn_index,
            "grep_loop": grep_loops_used,
            "action": "grep",
            "query": query,
            "normalized_query": needle,
            "hit_page_count": len(candidates.pages),
            "candidate_pages": list(candidates.pages),
            "text_hit_pages": list(candidates.text_pages),
            "visual_pages": list(candidates.visual_pages),
            "line_match_count": candidates.line_match_count,
            **planner_meta,
        }
        if post_strip is not None:
            attempt["post_strip"] = post_strip
        if seed_full_title:
            attempt["seed_full_title"] = True

        if candidates.status != "ok":
            attempt["observation"] = "grep_tool_error"
            attempt["error"] = candidates.error
            attempts.append(attempt)
            return None
        if not needle:
            attempt["observation"] = "empty_normalized_query"
            attempts.append(attempt)
            return None
        if needle in attempted_needles and not allow_duplicate:
            attempt["observation"] = "duplicate_normalized_query"
            attempts.append(attempt)
            return None

        last_grep_query = query
        attempted_needles.add(needle)
        if not candidates.pages:
            attempt["observation"] = (
                "post_strip_no_line_hits" if post_strip else "no_line_hits"
            )
            attempts.append(attempt)
            return None
        return _confirm_candidates(query=query, candidates=candidates, attempt=attempt)

    try:
        seed_match = _apply_grep_result(
            query=title,
            planner_turn_index=0,
            count_grep_loop=False,
            allow_duplicate=False,
            post_strip=None,
            planner_meta={},
            seed_full_title=True,
        )
        if seed_match is not None:
            return seed_match, attempts, visual_calls, "react_line_grep_vlm"
        if not settings.TITLE_LOCATE_QUERY_REWRITE:
            return None, attempts, visual_calls, "query_rewrite_off"

        while planner_turn < budget:
            planner_turn += 1
            front_match = _check_scope_front(planner_turn)
            if front_match is not None:
                return front_match, attempts, visual_calls, "react_line_grep_vlm"
            proposal, planner_meta = _propose_react_query(
                title=title,
                parent_titles=parent_titles,
                left=left,
                right=right,
                attempts=attempts,
                turns_remaining=budget - planner_turn + 1,
            )
            if proposal is None:
                attempts.append(
                    {
                        "loop": planner_turn,
                        "grep_loop": grep_loops_used,
                        "action": "planner_error",
                        "hit_page_count": 0,
                        "line_match_count": 0,
                        **planner_meta,
                    }
                )
                continue

            action = proposal["action"]
            if action == "give_up":
                attempts.append(
                    {
                        "loop": planner_turn,
                        "grep_loop": grep_loops_used,
                        **proposal,
                        "hit_page_count": 0,
                        "line_match_count": 0,
                        **planner_meta,
                    }
                )
                return None, attempts, visual_calls, "react_give_up"

            if action in {"strip_header", "strip_footer"}:
                from app.services.document_agent.tools.text_strip_margins import (
                    strip_footer,
                    strip_header,
                )

                which = "header" if action == "strip_header" else "footer"
                if which in stripped:
                    attempts.append(
                        {
                            "loop": planner_turn,
                            "grep_loop": grep_loops_used,
                            **proposal,
                            "hit_page_count": 0,
                            "line_match_count": 0,
                            "observation": f"duplicate_strip_{which}",
                            **planner_meta,
                        }
                    )
                    continue
                strip_fn = strip_header if which == "header" else strip_footer
                strip_result = strip_fn(
                    ctx,
                    {"start_page": left, "end_page": right},
                )
                stripped.add(which)
                payload = strip_result.payload or {}
                strip_ok = strip_result.status == "ok"
                attempts.append(
                    {
                        "loop": planner_turn,
                        "grep_loop": grep_loops_used,
                        **proposal,
                        "hit_page_count": 0,
                        "line_match_count": 0,
                        "observation": (
                            f"stripped_{which}"
                            if strip_ok
                            else f"strip_{which}_failed"
                        ),
                        "pages_updated": int(payload.get("pages_updated") or 0),
                        "strip_error": strip_result.error,
                        **planner_meta,
                    }
                )
                if not strip_ok or not last_grep_query:
                    continue

                prior_needle = normalize_match_text(last_grep_query)
                if prior_needle:
                    attempted_needles.discard(prior_needle)
                match = _apply_grep_result(
                    query=last_grep_query,
                    planner_turn_index=planner_turn,
                    count_grep_loop=False,
                    allow_duplicate=True,
                    post_strip=which,
                    planner_meta={},
                )
                if match is not None:
                    return match, attempts, visual_calls, "react_line_grep_vlm"
                continue

            match = _apply_grep_result(
                query=proposal["query"],
                planner_turn_index=planner_turn,
                count_grep_loop=True,
                allow_duplicate=False,
                post_strip=None,
                planner_meta=planner_meta,
            )
            if match is not None:
                return match, attempts, visual_calls, "react_line_grep_vlm"

        return None, attempts, visual_calls, "react_loop_limit"
    finally:
        ctx.blackboard.page_text_search_view = None


def _toc_first_child_titles(
    toc_nodes: list[TitleNode],
    parent_titles: tuple[str, ...] = (),
) -> dict[tuple[str, ...], str]:
    """Map each TOC parent path to the path segment of its first child."""
    out: dict[tuple[str, ...], str] = {}
    for node in toc_nodes:
        path_titles = (*parent_titles, node.path_segment)
        if node.children:
            out[path_titles] = node.children[0].path_segment
            out.update(_toc_first_child_titles(node.children, path_titles))
    return out


def _first_child_start(
    node: TitleNode,
    path_titles: tuple[str, ...],
    overrides: dict[tuple[str, ...], TitleMatch],
    toc_first_children: dict[tuple[str, ...], str],
) -> int | None:
    """Page of ``node``'s first TOC child, when that child has one.

    The child must still be the first child the TOC gives (a pruned first
    child leaves the real start unknown). A null-page parent child gets the
    page this same rule gives it; rehome matches do not count.
    """
    if not node.children:
        return None
    child = node.children[0]
    if toc_first_children.get(path_titles) != child.path_segment:
        return None
    child_path = (*path_titles, child.path_segment)
    match = overrides.get(child_path)
    if match is not None:
        return None if _is_rehome_match(match) else int(match.page)
    if child.printed_page is None:
        return _first_child_start(child, child_path, overrides, toc_first_children)
    return None


def _parent_start_is_forced(
    *,
    left: int,
    left_is_located: bool,
    first_child_page: int,
    body_pages: list[int],
) -> bool:
    """True when no body page before the first child can hold the parent start.

    A located ``left`` is the previous node's start; a parent sharing that page
    is accepted noise, so it is not a candidate.
    """
    if left > first_child_page:
        return False
    return not any(
        left <= page < first_child_page and not (left_is_located and page == left)
        for page in body_pages
    )


@dataclass
class _RunningProbe:
    entry: dict[str, Any]
    path_titles: tuple[str, ...]
    right: int
    greenlet: Any


def locate_null_page_overrides(
    *,
    nodes: list[TitleNode],
    toc_nodes: list[TitleNode],
    match_overrides: dict[tuple[str, ...], TitleMatch],
    body_pages: list[int],
    ctx: ToolContext | None,
    structural_parent_paths: set[tuple[str, ...]] | None = None,
) -> tuple[dict[tuple[str, ...], TitleMatch], list[dict[str, Any]]]:
    """Locate all null-page nodes, walking parents before children.

    Left bound is the max confirmed page among all preorder predecessors
    (fallback: body start). Right bound is the earliest of the node's first
    located descendant, the next located sibling/subtree start, and the
    inherited scope right. No fixed page-window cap on either side.

    A null-page parent takes its first TOC child's page without a probe when
    no body page before that child can hold its own start
    (``_parent_start_is_forced``).

    Probes run concurrently in a pool of ``TITLE_LOCATE_CONCURRENCY``. A
    running probe can only raise the cursor up to its own right bound, so a
    node is decided only after every running probe whose right bound reaches
    the cursor has finished; results equal the sequential walk.
    """
    if not nodes or not body_pages:
        return dict(match_overrides), []

    from gevent.pool import Pool as GeventPool

    out = dict(match_overrides)
    parent_paths = structural_parent_paths or set()
    toc_first_children = _toc_first_child_titles(toc_nodes)
    report: list[dict[str, Any]] = []
    cursor = int(body_pages[0])
    cursor_is_located = False
    running: list[_RunningProbe] = []
    pool = GeventPool(size=TITLE_LOCATE_CONCURRENCY) if ctx is not None else None

    def advance_cursor(page: int) -> None:
        nonlocal cursor, cursor_is_located
        if page >= cursor:
            cursor = page
            cursor_is_located = True

    def settle_running() -> None:
        for probe in running:
            match, attempts, visual_calls, result = probe.greenlet.get()
            probe.entry["react_attempts"] = attempts
            probe.entry["visual_verify_calls"] = visual_calls
            probe.entry["result"] = result
            if match is not None:
                out[probe.path_titles] = match
                probe.entry["page"] = int(match.page)
                probe.entry["accept"] = match.evidence.get("accept")
                advance_cursor(int(match.page))
        running.clear()

    def walk(
        sibling_nodes: list[TitleNode],
        parent_titles: tuple[str, ...],
        scope_right: int,
    ) -> None:
        for index, node in enumerate(sibling_nodes):
            path_titles = (*parent_titles, node.path_segment)
            needs_probe = (
                node.printed_page is None
                and path_titles not in out
            )
            if needs_probe and any(probe.right >= cursor for probe in running):
                settle_running()
            next_bound = _next_located_bound(
                sibling_nodes=sibling_nodes,
                index=index,
                parent_titles=parent_titles,
                overrides=out,
            )
            subtree_right = (
                min(int(next_bound), int(scope_right))
                if next_bound is not None
                else int(scope_right)
            )
            first_descendant = (
                first_leaf_start_under(node, parent_titles, out)
                if node.children
                else None
            )
            probe_right = (
                min(int(first_descendant), subtree_right)
                if first_descendant is not None
                else subtree_right
            )
            probe_left = cursor

            is_parent = bool(node.children) or path_titles in parent_paths
            if needs_probe:
                entry: dict[str, Any] = {
                    "path_titles": list(path_titles),
                    "title": node.title,
                    "kind": "parent" if is_parent else "leaf",
                    "printed_page": None,
                    "search_scope": [probe_left, probe_right],
                    "result": "unresolved",
                    "page": None,
                    "accept": None,
                    "visual_verify_calls": 0,
                    "react_attempts": [],
                }
                first_child_page = _first_child_start(
                    node, path_titles, out, toc_first_children
                )
                scope_pages = [
                    page
                    for page in body_pages
                    if probe_left <= page <= probe_right
                ]
                if first_child_page is not None and _parent_start_is_forced(
                    left=probe_left,
                    left_is_located=cursor_is_located,
                    first_child_page=first_child_page,
                    body_pages=body_pages,
                ):
                    out[path_titles] = TitleMatch(
                        page=first_child_page,
                        source="inferred_descendant",
                        matched_line="",
                        candidates=[first_child_page],
                        evidence={"accept": "first_child_inference"},
                    )
                    entry["result"] = "inferred_first_child"
                    entry["page"] = first_child_page
                    entry["accept"] = "first_child_inference"
                elif probe_right < probe_left:
                    entry["result"] = "skipped_bad_window"
                elif not scope_pages:
                    entry["result"] = "no_scope_pages"
                elif ctx is None or pool is None:
                    entry["result"] = "unresolved_no_ctx"
                else:
                    running.append(
                        _RunningProbe(
                            entry=entry,
                            path_titles=path_titles,
                            right=probe_right,
                            greenlet=pool.spawn(
                                locate_title_start,
                                ctx=fork_tool_context(ctx),
                                title=node.title,
                                parent_titles=parent_titles,
                                left=probe_left,
                                right=probe_right,
                                body_pages=body_pages,
                                visual_query_prefix="",
                            ),
                        )
                    )
                report.append(entry)

            own_match = out.get(path_titles)
            if own_match is not None:
                advance_cursor(int(own_match.page))

            if node.children:
                walk(node.children, path_titles, subtree_right)

    try:
        walk(nodes, (), body_pages[-1])
        settle_running()
    finally:
        if pool is not None:
            pool.kill()
    located = sum(1 for row in report if row.get("page") is not None)
    inferred = sum(1 for row in report if row.get("result") == "inferred_first_child")
    logger.info(
        "[null_page_react] null-page locate: attempted={} located={} "
        "inferred={} unresolved={} planner_budget={}",
        len(report),
        located,
        inferred,
        len(report) - located,
        react_budget(),
    )
    return out, report
