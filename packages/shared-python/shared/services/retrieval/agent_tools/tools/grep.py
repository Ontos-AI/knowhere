"""``corpus.grep`` — exact string lookup against published term text.

SQL ``LIKE`` on ``lower(coalesce(term_search_text, ''))``, scoped to the
current revision. That expression is the existing term trigram index.
The field is already published (body + filename + section path; tables
use summary/keywords/caption; images use their description).

Several terms are matched in one query (OR). Hits are then split back
into one block per term, one row per matching section (first chunk in
document / sort order). Terms with fewer matching sections are listed
first so a rare term is not buried by a generic one. Visible rows stop
at the existing ``limit``; leftover sections become one fold line per
document with a reusable ``scope``.

Snippets are built by the shared ``agent_tools.snippet.build_snippet`` (head
+ first-match window + tail, ``...``-joined, overlap-merged). Rows render
through the shared ``agent_tools.snippet.format_row`` — the same row shape
``corpus.outline``/``corpus.node_filter``/``corpus.recall``/``corpus.assets``
use, so a model reads one shape regardless of which tool produced it.

``whole_word`` follows the one word rule Hipo, Memento and Knowhere share
(Memento is its source; see ``_LANGUAGES``): lowercase, split into tokens,
and a text mentions a term when the term's tokens appear as one consecutive
run in the text's tokens. The SQL prefilter then uses the term's longest
token instead of the whole term (any true match contains every token), and
the rule is applied in Python. Without ``whole_word`` nothing changes.

``document_counts`` returns no rows: ``payload.details.document_counts``
holds, per term, the number of matching sections in each document, over
every match (``limit`` does not apply).
"""

from __future__ import annotations

from shared.services.retrieval.corpus_revision_context import CorpusRevisionContext

from shared.services.retrieval.corpus_storage import CorpusStorage
from shared.services.retrieval.lexical.additivevisibility import AdditiveVisibility

import re
from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from sqlalchemy import false, func, or_, select

from shared.services.retrieval.agent_tools.asset_hosts import host_paths_for_hits
from shared.services.retrieval.agent_tools.enrichment_state import (
    STATUS_TEXT,
    format_scanned_pages_pending_ocr_note,
    load_revision_enrichment_status,
)
from shared.services.retrieval.agent_tools.registry import (
    ToolContext,
    ToolResult,
    capped_limit,
    chunk_types_schema,
    register_tool,
)
from shared.services.retrieval.agent_tools.scope import (
    SCOPE_SCHEMA,
    ScopeTarget,
    resolve_scope,
    scope_orm_clause,
)
from shared.services.retrieval.agent_tools.snippet import build_row, build_snippet, format_row
from shared.services.retrieval.settings import HOSTED_ASSET_CHUNK_TYPES

_DEFAULT_LIMIT = 30
_DEFAULT_CONTEXT_CHARS = 80


@dataclass(frozen=True)
class _Language:
    """Which characters form tokens for one language (regex class bodies).

    ``word_chars``: a run of these is one token. Case is folded by lowercasing
    each token, so upper-case letters are listed beside lower-case ones.
    ``single_chars``: each of these is a token by itself.
    """

    word_chars: str = ""
    single_chars: str = ""


# TODO: add other languages' letters here as new entries, in step with
# Memento's ``tokenSequence`` and Hipo's follow-topic key.
_LANGUAGES = (
    # English: letters, digits and the symbols that are part of words
    # (C++, C#, $NVDA, AT&T, 100%).
    _Language(word_chars=r"a-zA-Z0-9+#$¥￥€£%&@"),
    # Chinese ideographs: CJK Extension A, Unified, Compatibility.
    _Language(single_chars="\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"),
)
# Every other character (whitespace, hyphen, underscore, dot, slash, other
# punctuation, unsupported scripts) separates tokens.
_TOKEN = re.compile(
    "|".join(
        part
        for language in _LANGUAGES
        for part in (
            f"[{language.word_chars}]+" if language.word_chars else "",
            f"[{language.single_chars}]" if language.single_chars else "",
        )
        if part
    )
)


def _tokens(text: str) -> list[tuple[str, int, int]]:
    """Lowercased tokens of ``text`` with their character spans."""
    return [(m.group().lower(), m.start(), m.end()) for m in _TOKEN.finditer(text)]


def _terms_from_args(args: dict[str, Any]) -> list[str]:
    """Merge ``pattern`` (single) and ``patterns`` (list) into one ordered,
    de-duplicated term list — see ``register_tool`` description above for
    why both exist (collapsing what used to be several parallel
    ``corpus.grep`` calls into one multi-term call)."""
    single = str(args.get("pattern") or "").strip()
    many = [str(p).strip() for p in (args.get("patterns") or []) if str(p).strip()]
    seen: set[str] = set()
    terms: list[str] = []
    for term in ([single] if single else []) + many:
        if term and term not in seen:
            seen.add(term)
            terms.append(term)
    return terms


def _indexed_term_search_text(namespace: str = "default") -> Any:
    """Haystack expression for ``idx_document_chunks_term_trgm``."""
    return func.lower(func.coalesce(CorpusStorage.resolve_namespace(namespace).DocumentChunk.term_search_text, ""))


def _term_search(
    terms: list[str], namespace: str = "default", whole_word: bool = False
) -> tuple[re.Pattern[str], Any]:
    """Build the Python matcher and the SQL term predicate.

    Every term uses ``LIKE`` on the indexed lowercased haystack. Several
    terms become ``OR`` of those same clauses. With ``whole_word`` a term is
    prefiltered by its longest token: the whole-word rule can match across
    separators ("claude code" in "claude-code"), but every match contains
    every token. A term without tokens matches nothing.
    """
    compiled = re.compile(
        "|".join(re.escape(term) for term in terms),
        flags=re.IGNORECASE,
    )
    needles = (
        [max((token for token, _s, _e in _tokens(term)), key=len, default="") for term in terms]
        if whole_word
        else [term.lower() for term in terms]
    )
    return compiled, or_(
        false(),
        *(
            _indexed_term_search_text(namespace).like(f"%{needle}%")
            for needle in needles
            if needle
        ),
    )


def _term_span(text: str, term: str, whole_word: bool) -> tuple[int, int] | None:
    if not whole_word:
        match = re.search(re.escape(term), text, flags=re.IGNORECASE)
        return match.span() if match else None
    wanted = [token for token, _s, _e in _tokens(term)]
    if not wanted:
        return None
    found = _tokens(text)
    for first in range(len(found) - len(wanted) + 1):
        run = found[first : first + len(wanted)]
        if [token for token, _s, _e in run] == wanted:
            return run[0][1], run[-1][2]
    return None


def _first_hit_per_section(
    hits: list[dict[str, Any]], term: str, whole_word: bool
) -> list[tuple[dict[str, Any], tuple[int, int]]]:
    """Keep the first hit per ``(document_id, section_path)`` for this term,
    with the span of its first counted occurrence.

    ``hits`` must already be in document / sort order.
    """
    kept: dict[tuple[str, str], tuple[dict[str, Any], tuple[int, int]]] = {}
    for hit in hits:
        key = (str(hit["document_id"]), str(hit["section_path"] or ""))
        if key in kept:
            continue
        span = _term_span(str(hit["term_search_text"] or ""), term, whole_word)
        if span is None:
            continue
        kept[key] = (hit, span)
    return list(kept.values())


def _sections_for_term(
    hits: list[dict[str, Any]], term: str, context_chars: int, whole_word: bool
) -> list[dict[str, Any]]:
    """One snippet-bearing hit per matching section, in document / sort order."""
    return [
        {
            **hit,
            "snippet": build_snippet(
                str(hit["term_search_text"] or ""), span, hit_context=context_chars
            ),
        }
        for hit, span in _first_hit_per_section(hits, term, whole_word)
    ]


def _document_counts_result(
    hits: list[dict[str, Any]], terms: list[str], whole_word: bool
) -> ToolResult:
    """Per term, the number of matching sections in each document."""
    counts: list[dict[str, Any]] = []
    lines: list[str] = []
    for term in terms:
        per_document: dict[str, int] = {}
        for hit, _span in _first_hit_per_section(hits, term, whole_word):
            document_id = str(hit["document_id"])
            per_document[document_id] = per_document.get(document_id, 0) + 1
        counts.append(
            {
                "term": term,
                "documents": [
                    {"document_id": document_id, "sections": sections}
                    for document_id, sections in per_document.items()
                ],
            }
        )
        lines.append(
            f"{term}: {sum(per_document.values())} sections in "
            f"{len(per_document)} documents"
        )
    return ToolResult(
        text="\n".join(lines),
        payload={"rows": [], "details": {"document_counts": counts}},
        refs=[],
    )


def _fold_line(source_file_name: str, document_id: str, leftover: int) -> str:
    return (
        f"{source_file_name} 还有 {leftover} 节命中 — "
        f"scope=[{{document_id: {document_id}}}]"
    )


def _build_hit_row(
    hit: dict[str, Any],
    host_paths: dict[tuple[str, str], tuple[str, bool]],
) -> dict[str, Any]:
    chunk_type = str(hit["chunk_type"] or "").strip()
    is_asset = chunk_type in HOSTED_ASSET_CHUNK_TYPES
    key = (str(hit["document_id"]), str(hit["chunk_id"]))
    section_path, hosted = (
        host_paths[key] if is_asset and key in host_paths else (hit["section_path"], None)
    )
    return build_row(
        kind=chunk_type or "text",
        document_id=hit["document_id"],
        section_path=section_path,
        title=hit["source_file_name"],
        chunk_id=hit["chunk_id"] if is_asset else None,
        snippet=hit["snippet"],
        hosted=hosted if is_asset else None,
    )


@register_tool(
    name="corpus.grep",
    description=(
        "Exact string search over body text, image descriptions, table "
        "summaries and keywords, file names and section paths. Table cell "
        "values are not searched. Requires pattern or patterns — do not "
        "call without a term. Each term is a separate block of section "
        "rows (score-free — this is an exact match, not a ranked search; "
        "use corpus.recall for ranking). Terms with fewer matching "
        "sections are listed first. Rows past limit are folded per "
        "document with a reusable scope — copy that scope onto a later "
        "corpus.grep call to search only that document. Table and image "
        "hits are address + snippet rows; read the hit's document_id + "
        "section_path (or chunk_id for image/table) with corpus.read "
        "next. Provide 'pattern' for one term, or 'patterns' for several "
        "terms in this single call instead of several parallel "
        "corpus.grep calls. At least one of pattern/patterns is required. "
        "Set whole_word to count a match only when it does not split a "
        "word. Set document_counts to get, instead of rows, the number of "
        "matching sections per document for each term."
    ),
    json_schema={
        "type": "object",
        "properties": {
            "pattern": {
                "type": "string",
                "description": "One search term.",
            },
            "patterns": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "Several search terms in this one call. Each term is "
                    "listed as its own block. Terms with fewer matching "
                    "sections are shown first. This tool does not rank "
                    "by relevance."
                ),
            },
            "scope": SCOPE_SCHEMA,
            "chunk_types": chunk_types_schema(
                "Restrict hits to these chunk types. Old type names are rejected."
            ),
            "context_chars": {
                "type": "integer",
                "minimum": 1,
                "default": _DEFAULT_CONTEXT_CHARS,
                "description": "Characters of context around the first match in the snippet.",
            },
            "limit": {
                "type": "integer",
                "minimum": 1,
                "default": _DEFAULT_LIMIT,
                "description": (
                    "Max section rows to show. Further matching sections "
                    "are folded per document with a reusable scope."
                ),
            },
            "whole_word": {
                "type": "boolean",
                "default": False,
                "description": (
                    "Count a match only when the term's words appear as one "
                    "consecutive run of the text's words. Case-insensitive; "
                    "spaces, hyphens, underscores, dots and other "
                    "punctuation separate words, so 'claude code' matches "
                    "'claude-code'; letters, digits and + # $ % & @ and "
                    "currency symbols belong to words, so 'C' does not "
                    "match 'C++'. Each Chinese character is its own word."
                ),
            },
            "document_counts": {
                "type": "boolean",
                "default": False,
                "description": (
                    "Return no rows. Instead, details.document_counts lists, "
                    "for every term, each matching document with its number "
                    "of matching sections, over all matches; limit and "
                    "context_chars do not apply."
                ),
            },
        },
        "anyOf": [
            {"required": ["pattern"]},
            {"required": ["patterns"]},
        ],
        "additionalProperties": False,
    },
)
async def grep(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    corpusStorage: CorpusStorage = CorpusStorage.resolve_namespace(ctx.namespace)
    terms = _terms_from_args(args)
    if not terms:
        return ToolResult(text="", error="grep requires pattern or patterns")
    whole_word = bool(args.get("whole_word", False))
    document_counts = bool(args.get("document_counts", False))
    context_chars = int(args.get("context_chars", _DEFAULT_CONTEXT_CHARS))
    requested_limit = int(args.get("limit", _DEFAULT_LIMIT))
    limit = capped_limit(requested_limit, ctx.budget)
    chunk_types = {
        str(t).strip().lower() for t in (args.get("chunk_types") or []) if str(t).strip()
    }

    scope: list[ScopeTarget] = []
    scope_filter = None
    if args.get("scope") is not None:
        scope, scope_error = await resolve_scope(
            ctx.db,
            user_id=ctx.user_id,
            namespace=ctx.namespace,
            document_scope=ctx.document_scope,
            raw_scope=args.get("scope"),
        )
        if scope_error is not None:
            return ToolResult(text="", error=f"grep: {scope_error}")
        scope_filter = scope_orm_clause(
            scope,
            document_id_col=corpusStorage.DocumentChunk.document_id,
            section_path_col=corpusStorage.DocumentSection.section_path,
        )

    _compiled, term_filter = _term_search(terms, ctx.namespace, whole_word)
    # Match the indexed haystack first so PostgreSQL can use
    # idx_document_chunks_term_trgm. Section is joined here (not later) so a
    # scope's section-subtree condition can apply inside this same CTE.
    matched = (
        select(
            corpusStorage.DocumentChunk.id,
            corpusStorage.DocumentChunk.chunk_id,
            corpusStorage.DocumentChunk.document_id,
            corpusStorage.DocumentChunk.job_result_id,
            corpusStorage.DocumentChunk.chunk_type,
            corpusStorage.DocumentChunk.term_search_text,
            corpusStorage.DocumentChunk.section_id,
            corpusStorage.DocumentChunk.sort_order,
            corpusStorage.DocumentSection.section_path,
        )
        .select_from(corpusStorage.DocumentChunk)
        .outerjoin(corpusStorage.DocumentSection, corpusStorage.DocumentSection.section_id == corpusStorage.DocumentChunk.section_id)
        .where(
            corpusStorage.DocumentChunk.term_search_text.is_not(None),
            term_filter,
            corpusStorage.DocumentChunk.user_id == corpusStorage.resolve_owner(ctx.user_id),
            corpusStorage.DocumentChunk.namespace == ctx.namespace,
            ctx.document_scope.predicate(corpusStorage.DocumentChunk.document_id),
        )
    )
    matched = matched.where(AdditiveVisibility.allowsFreshChunk(ctx.namespace))
    if scope_filter is not None:
        matched = matched.where(scope_filter)
    if chunk_types:
        matched = matched.where(
            func.lower(corpusStorage.DocumentChunk.chunk_type).in_(sorted(chunk_types))
        )
    matched = matched.cte("matched").prefix_with("MATERIALIZED")

    rows_stmt = (
        select(
            matched.c.chunk_id,
            matched.c.document_id,
            matched.c.chunk_type,
            matched.c.term_search_text,
            matched.c.sort_order,
            matched.c.section_path,
            corpusStorage.Document.source_file_name,
        )
        .select_from(matched)
        .join(corpusStorage.Document, corpusStorage.Document.document_id == matched.c.document_id)
        .where(
            corpusStorage.Document.user_id == corpusStorage.resolve_owner(ctx.user_id),
            corpusStorage.Document.namespace == ctx.namespace,
            corpusStorage.Document.status == "active",
            CorpusRevisionContext.build_revision_column(corpusStorage.Document) == matched.c.job_result_id,
        )
        .order_by(matched.c.document_id, matched.c.sort_order, matched.c.chunk_id)
    )
    matched_rows = (await ctx.db.execute(rows_stmt)).all()

    hits: list[dict[str, Any]] = []
    for (
        chunk_id,
        document_id,
        chunk_type,
        term_search_text,
        _sort_order,
        section_path,
        source_file_name,
    ) in matched_rows:
        hits.append(
            {
                "document_id": document_id,
                "source_file_name": source_file_name,
                "chunk_id": chunk_id,
                "chunk_type": chunk_type,
                "section_path": section_path,
                "term_search_text": term_search_text,
            }
        )

    if document_counts:
        return _document_counts_result(hits, terms, whole_word)

    blocks: list[tuple[int, int, str, list[dict[str, Any]]]] = []
    for index, term in enumerate(terms):
        sections = _sections_for_term(hits, term, context_chars, whole_word)
        if sections:
            blocks.append((len(sections), index, term, sections))
    blocks.sort()

    shown_hits: list[dict[str, Any]] = []
    remaining = limit
    allocated: list[tuple[str, list[dict[str, Any]], list[dict[str, Any]]]] = []
    for _count, _index, term, sections in blocks:
        visible = sections[:remaining]
        leftover = sections[remaining:]
        remaining -= len(visible)
        shown_hits.extend(visible)
        allocated.append((term, visible, leftover))

    host_paths = await host_paths_for_hits(ctx, shown_hits, scope)

    lines: list[str] = []
    if requested_limit > limit:
        lines.append(f"note: capped to budget.max_items={ctx.budget.max_items}")
    rows: list[dict[str, Any]] = []
    for term, visible, leftover in allocated:
        lines.append(term)
        for hit in visible:
            row = _build_hit_row(hit, host_paths)
            rows.append(row)
            lines.append(format_row(row))
        leftover_by_doc: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for hit in leftover:
            leftover_by_doc[str(hit["document_id"])].append(hit)
        for document_id in leftover_by_doc:
            group = leftover_by_doc[document_id]
            lines.append(
                _fold_line(str(group[0]["source_file_name"] or ""), document_id, len(group))
            )

    if not rows:
        scanned_note = await _check_scanned_pending_ocr_note(ctx, scope=scope)
        if scanned_note is not None:
            if lines:
                lines.append(scanned_note)
            else:
                lines = [scanned_note]
            return ToolResult(
                text="\n".join(lines),
                payload={"rows": [], "details": {"enrichment_status": STATUS_TEXT}},
                refs=[],
            )

    return ToolResult(
        text="\n".join(lines),
        payload={"rows": rows, "details": {}},
        refs=[
            {"document_id": hit["document_id"], "chunk_id": hit["chunk_id"]}
            for hit in shown_hits
        ],
    )


async def _check_scanned_pending_ocr_note(
    ctx: ToolContext,
    *,
    scope: list[ScopeTarget],
) -> str | None:
    corpusStorage: CorpusStorage = CorpusStorage.resolve_namespace(ctx.namespace)
    targets = scope
    if not targets:
        docs = (
            (
                await ctx.db.execute(
                    select(corpusStorage.Document).where(
                        ctx.document_scope.predicate(
                            corpusStorage.Document.document_id
                        ),
                        corpusStorage.Document.user_id
                        == corpusStorage.resolve_owner(ctx.user_id),
                        corpusStorage.Document.namespace == ctx.namespace,
                        corpusStorage.Document.status == "active",
                    )
                )
            )
            .scalars()
            .all()
        )
        targets = [
            ScopeTarget(d.document_id, rev, None)
            for d in docs
            if (
                rev := CorpusRevisionContext.resolve_revision(
                    d.document_id, d.current_job_result_id
                )
            )
        ]
    if not targets:
        return None

    revision_status = await load_revision_enrichment_status(
        ctx.db,
        {t.job_result_id for t in targets},
    )
    text_targets = [
        t for t in targets if revision_status.get(t.job_result_id) == STATUS_TEXT
    ]
    if not text_targets:
        return None

    scanned_doc_ids: list[str] = []
    seen_docs: set[str] = set()
    for target in text_targets:
        if target.document_id in seen_docs:
            continue
        seen_docs.add(target.document_id)
        page_rows = (
            await ctx.db.execute(
                select(
                    corpusStorage.DocumentChunk.content,
                    corpusStorage.DocumentChunk.chunk_metadata,
                )
                .where(corpusStorage.DocumentChunk.document_id == target.document_id)
                .where(
                    corpusStorage.DocumentChunk.job_result_id
                    == target.job_result_id
                )
                .where(corpusStorage.DocumentChunk.chunk_type == "page")
            )
        ).all()
        if page_rows and all(
            not str(content or "").strip()
            and isinstance(meta, dict)
            and bool(meta.get("page_assets"))
            for content, meta in page_rows
        ):
            scanned_doc_ids.append(target.document_id)

    if not scanned_doc_ids:
        return None
    doc_rows = (
        (
            await ctx.db.execute(
                select(corpusStorage.Document).where(
                    corpusStorage.Document.document_id.in_(scanned_doc_ids)
                )
            )
        )
        .scalars()
        .all()
    )
    names = [d.source_file_name or d.document_id for d in doc_rows]
    return format_scanned_pages_pending_ocr_note(names)
