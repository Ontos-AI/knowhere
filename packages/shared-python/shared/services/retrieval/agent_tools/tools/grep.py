"""``corpus.grep`` — exact string lookup against published term text.

Current private OpenSearch publications use the dedicated grep index.
The index uses Unicode default case folding for literal substrings.
Only Demo and the PostgreSQL backend use SQL ``LIKE`` on ``lower(coalesce(term_search_text, ''))``.
The field is already published (body + filename + section path; tables
use summary/title/entities/caption; images use their description).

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
(see ``shared.services.retrieval.word_tokens``): lowercase, split into tokens,
and a text mentions a term when the term's tokens appear as one consecutive
run in the text's tokens. The SQL prefilter then uses the term's longest
token instead of the whole term (any true match contains every token), and
the rule is applied in Python. Without ``whole_word`` nothing changes.

Matching every chunk of a namespace can take tens of seconds of CPU. The rows
query returns addresses and text sizes only; the texts are then read and
matched a batch at a time, in a worker thread, inside the process's one
``MatchSlot``. No transaction is open while a call waits or matches.

``document_counts`` returns no rows: ``payload.details.document_counts``
lists, per term, the documents that mention it, over every match (``limit``
does not apply). A document counts once.
"""

from __future__ import annotations

from shared.services.retrieval.corpus_revision_context import CorpusRevisionContext

from shared.services.retrieval.corpus_storage import CorpusStorage
from shared.services.retrieval.lexical.additivevisibility import AdditiveVisibility

import re
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import nullcontext
from time import perf_counter
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select

from shared.services.retrieval.agent_tools.asset_hosts import (
    hit_addresses,
    host_paths_for_hits,
)
from shared.services.jobs.page_units import is_text_page_row
from shared.services.retrieval.agent_tools.enrichment_state import (
    STATUS_COMPLETE,
    STATUS_TEXT,
    format_scanned_pages_pending_ocr_note,
    load_revision_enrichment_status,
)
from shared.services.retrieval.agent_tools.match_slot import MatchSlot
from shared.services.retrieval.agent_tools.grep_predicate import buildGrepPredicate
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
    resolve_search_scope,
    scope_note_lines,
    scope_orm_clause,
)
from shared.services.retrieval.agent_tools.snippet import build_row, format_row
from shared.services.retrieval.agent_tools.term_matching import (
    ChunkText,
    DocumentMentions,
    SectionMentions,
    TermSections,
    allocateSections,
)
from shared.services.retrieval.page_location import (
    PageLocation,
    SectionAddress,
    load_page_locations,
)
from shared.services.retrieval.settings import HOSTED_ASSET_CHUNK_TYPES
from shared.services.retrieval.word_tokens import word_tokens

if TYPE_CHECKING:
    from shared.services.retrieval.agent_tools.grep_scope import GrepScope

_DEFAULT_LIMIT = 30
_DEFAULT_CONTEXT_CHARS = 80
# One batch is what a search holds in memory and how long another one waits:
# 4 MiB takes about 1.5 s for 283 terms on half a CPU core.
_BATCH_TEXT_BYTES = 4 * 1024 * 1024
_BATCH_CHUNKS = 1_000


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
        [max((token for token, _s, _e in word_tokens(term)), key=len, default="") for term in terms]
        if whole_word
        else [term.lower() for term in terms]
    )
    return compiled, buildGrepPredicate(needles, namespace)


def _iterate_batches(
    matched: list[tuple[str, int, dict[str, Any]]],
) -> Iterator[list[tuple[str, dict[str, Any]]]]:
    """Split ``(row id, text bytes, hit)`` in order; a text above the size
    limit is a batch by itself."""
    batch: list[tuple[str, dict[str, Any]]] = []
    batch_bytes = 0
    for row_id, text_bytes, hit in matched:
        if batch and (batch_bytes + text_bytes > _BATCH_TEXT_BYTES or len(batch) >= _BATCH_CHUNKS):
            yield batch
            batch, batch_bytes = [], 0
        batch.append((row_id, hit))
        batch_bytes += text_bytes
    if batch:
        yield batch


async def _match_texts(
    ctx: ToolContext,
    matched: list[tuple[str, int, dict[str, Any]]],
    add: Callable[[list[ChunkText]], None],
) -> None:
    """Pass every matched chunk's text to ``add``, batch by batch, in order."""
    chunk = CorpusStorage.resolve_namespace(ctx.namespace).DocumentChunk
    waited = matching = 0.0
    for batch in _iterate_batches(matched):

        async def load() -> list[ChunkText]:
            nonlocal waited
            waited += perf_counter() - queued_at
            rows = await ctx.db.execute(
                select(chunk.id, chunk.term_search_text).where(
                    chunk.id.in_([row_id for row_id, _hit in batch])
                )
            )
            texts = {str(row_id): str(text or "") for row_id, text in rows.all()}
            await ctx.db.commit()
            # A chunk removed since the rows query no longer matches.
            return [(hit, texts[row_id]) for row_id, hit in batch if row_id in texts]

        def match(chunks: list[ChunkText]) -> None:
            nonlocal matching
            started_at = perf_counter()
            add(chunks)
            matching += perf_counter() - started_at

        queued_at = perf_counter()
        try:
            await MatchSlot.run(load, match)
        finally:
            # Also for a call cancelled part-way.
            ctx.log_fields["wait_ms"] = round(waited * 1000)
            ctx.log_fields["match_ms"] = round(matching * 1000)


def _document_counts_result(counts: list[tuple[str, list[str]]]) -> ToolResult:
    """Per term, the documents that mention it, in document order."""
    return ToolResult(
        text="\n".join(f"{term}: {len(documents)} documents" for term, documents in counts),
        payload={
            "rows": [],
            "details": {
                "document_counts": [
                    {
                        "term": term,
                        "documents": [{"document_id": document_id} for document_id in documents],
                    }
                    for term, documents in counts
                ]
            },
        },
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
    locations: dict[SectionAddress, PageLocation],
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
        location=locations.get((str(hit["document_id"]), str(section_path))),
    )


def _needsRevisionPins(ctx: ToolContext) -> bool:
    # The indexed search checks the documents it matched against one instant.
    return not CorpusStorage.resolve_namespace(ctx.namespace).usesAdditivePublication()


@register_tool(
    name="corpus.grep",
    needs_revision_pins=_needsRevisionPins,
    description=(
        "Exact string search over body text, image descriptions, table "
        "summaries and entities, file names and section paths. Table cell "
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
        "word. Set document_counts to get, instead of rows, the documents "
        "that mention each term."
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
                    "for every term, each document that mentions it, over all "
                    "matches; limit and context_chars do not apply."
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

    rawScope: object = args.get("scope")
    pins = CorpusRevisionContext.get_pins()
    allowed = ctx.document_scope.include
    ctx.log_fields.update(
        whole_word=int(whole_word), document_counts=int(document_counts),
        scoped=int(rawScope is not None or bool(ctx.document_scope.exclude) or (
            allowed is not None and (pins is None or len(allowed) != len(pins))
        )),
        subtree=int(isinstance(rawScope, list) and any(
            isinstance(item, dict) and item.get("section_path") for item in rawScope
        )),
        typed=int(bool(chunk_types)), terms=len(terms), indexed=0,
    )
    if corpusStorage.usesAdditivePublication():
        from shared.services.retrieval.agent_tools.indexed_grep import IndexedGrep

        async def prepareSections(sections: list[TermSections], publication: GrepScope) -> Callable[[], ToolResult]:
            return await _prepareSections(
                ctx, sections, publication.targets, requested_limit, limit, publication=publication,
            )

        query: IndexedGrep = IndexedGrep(
            tuple(terms), whole_word, document_counts, tuple(sorted(chunk_types)), limit, context_chars,
        )
        return await query.run(
            ctx, rawScope=rawScope, renderDocuments=_document_counts_result, prepareSections=prepareSections,
        )

    scope: list[ScopeTarget] = []
    scope_filter = None
    if args.get("scope") is not None:
        scope, scope_error = await resolve_search_scope(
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
            func.octet_length(corpusStorage.DocumentChunk.term_search_text).label("text_bytes"),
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
            matched.c.id,
            matched.c.chunk_id,
            matched.c.document_id,
            matched.c.chunk_type,
            matched.c.text_bytes,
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
    matched_chunks: list[tuple[str, int, dict[str, Any]]] = [
        (
            str(row_id),
            text_bytes,
            {
                "document_id": document_id,
                "source_file_name": source_file_name,
                "chunk_id": chunk_id,
                "chunk_type": chunk_type,
                "section_path": section_path,
            },
        )
        for (
            row_id,
            chunk_id,
            document_id,
            chunk_type,
            text_bytes,
            section_path,
            source_file_name,
        ) in (await ctx.db.execute(rows_stmt)).all()
    ]
    # The session belongs to this call and has only read: end its transaction,
    # so waiting for the slot and matching hold no database connection.
    await ctx.db.commit()
    ctx.log_fields.update(
        terms=len(terms),
        chunks=len(matched_chunks),
        text_bytes=sum(text_bytes for _row_id, text_bytes, _hit in matched_chunks),
    )

    if document_counts:
        document_mentions = DocumentMentions(terms, whole_word=whole_word)
        await _match_texts(ctx, matched_chunks, document_mentions.add)
        return _document_counts_result(document_mentions.list_documents())

    section_mentions = SectionMentions(
        terms, whole_word=whole_word, context_chars=context_chars, limit=limit
    )
    await _match_texts(ctx, matched_chunks, section_mentions.add)
    render = await _prepareSections(ctx, section_mentions.list_sections(), scope, requested_limit, limit)
    return render()


async def _prepareSections(
    ctx: ToolContext, groups: list[TermSections], scope: list[ScopeTarget], requested_limit: int, limit: int,
    *, publication: GrepScope | None = None,
) -> Callable[[], ToolResult]:
    """Load what the visible rows show beside their snippets. The result renders the rows without a query."""
    allocated = allocateSections(groups, limit)
    shown_hits: list[dict[str, Any]] = [hit for _, visible in allocated for hit in visible]

    if publication is not None:
        hostedDocuments: set[str] = {
            hit["document_id"] for hit in shown_hits if hit["chunk_type"] in HOSTED_ASSET_CHUNK_TYPES
        }
        if hostedDocuments:
            await publication.requireBodies(hostedDocuments)
    host_paths = await host_paths_for_hits(ctx, shown_hits, scope, publication=publication)
    addresses = hit_addresses(shown_hits, host_paths)
    # The chapter shown must come from the revision that was searched, even if a newer one is current now.
    shownDocuments: set[str] = {hit["document_id"] for hit in shown_hits}
    with publication.bindRevisions(shownDocuments) if publication is not None else nullcontext():
        locations = await load_page_locations(ctx.db, addresses)

    scanned_note: str | None = None
    if not shown_hits:
        scanned_note = (
            await publication.loadPendingNote() if publication is not None
            else await _check_scanned_pending_ocr_note(ctx, scope=scope)
        )

    def render() -> ToolResult:
        lines: list[str] = scope_note_lines(scope)
        if requested_limit > limit:
            lines.append(f"note: capped to budget.max_items={ctx.budget.max_items}")
        rows: list[dict[str, Any]] = []
        for sections, visible in allocated:
            lines.append(sections.term)
            visible_by_document: Counter[str] = Counter()
            for hit in visible:
                row = _build_hit_row(hit, host_paths, locations)
                rows.append(row)
                lines.append(format_row(row))
                visible_by_document[str(hit["document_id"])] += 1
            for document_id, count in sections.count_by_document.items():
                leftover = count - visible_by_document[document_id]
                if leftover:
                    lines.append(
                        _fold_line(
                            sections.file_name_by_document[document_id], document_id, leftover
                        )
                    )

        if scanned_note is not None:
            return ToolResult(
                text="\n".join([*lines, scanned_note]),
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

    return render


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
    unfinished_targets = [
        t for t in targets if revision_status.get(t.job_result_id) != STATUS_COMPLETE
    ]
    if not unfinished_targets:
        return None

    scanned_doc_ids: list[str] = []
    seen_docs: set[str] = set()
    for target in unfinished_targets:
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
                .where(is_text_page_row(corpusStorage.DocumentChunk))
            )
        ).all()
        # The page rows of a scanned document hold an image and no text until
        # their chapter is refined.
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
