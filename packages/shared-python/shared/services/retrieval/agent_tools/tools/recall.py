"""``corpus.recall`` — fuzzy ranked candidate search.

One live scoring path: ``search.visual_discovery.hybrid_discovery`` —
persisted map-unit BM25 over path + content (already RRF-fused in
``search.map_unit_discovery``) plus visual page-embedding hits over every
page image. Exact-string lookup is ``corpus.grep``, not a second channel here.

``scope`` is applied in that same discovery SQL: a named section is that
section and everything under it, scored before ranking. Classic retrieval
does not pass section targets, so its SQL is unchanged.

Rows render through the shared ``agent_tools.snippet.format_row`` — the
same row shape ``corpus.outline``/``corpus.node_filter``/``corpus.grep``/
``corpus.assets`` use.
"""

from __future__ import annotations

from shared.services.retrieval.corpus_revision_context import CorpusRevisionContext

from typing import Any

from shared.services.retrieval.agent_tools.asset_hosts import (
    hit_addresses,
    host_paths_for_hits,
)
from shared.services.retrieval.agent_tools.explore_mount import mount_explore_hits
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
    scope_document_ids,
)
from shared.services.retrieval.agent_tools.snippet import build_row, build_snippet, format_row
from shared.services.retrieval.hydration.row_utils import (
    coerce_page_nums,
    normalize_chunk_type,
)
from shared.services.retrieval.page_location import load_page_locations
from shared.services.retrieval.section_target import SectionTarget
from shared.services.retrieval.settings import HOSTED_ASSET_CHUNK_TYPES
from shared.services.retrieval.search.visual_discovery import hybrid_discovery

_DEFAULT_LIMIT = 10


def _identifier_snippet(row: dict[str, Any]) -> str:
    """Body/image fall back to content; tables never use the stored path."""
    snippet = str(row.get("snippet") or "").strip()
    if snippet:
        return snippet
    chunk_type = normalize_chunk_type(row.get("chunk_type"))
    if chunk_type == "table":
        metadata = row.get("chunk_metadata") or {}
        if not isinstance(metadata, dict):
            metadata = {}
        summary = str(metadata.get("summary") or "").strip()
        return build_snippet(summary) if summary else ""
    text_snippet = build_snippet(str(row.get("content") or ""))
    if text_snippet:
        return text_snippet
    if chunk_type == "page":
        metadata = row.get("chunk_metadata") or {}
        if isinstance(metadata, dict) and metadata.get("page_assets"):
            return "(scanned page image — call corpus.read to inspect page image)"
    return ""


@register_tool(
    name="corpus.recall",
    description=(
        "Fuzzy ranked candidate search for a question when you don't know "
        "where the answer lives. Ranks by how well section path and text "
        "match the query. "
        "Returns candidates with chunk_type, document_id, path and snippet. "
        "Table and image hits show their content; body hits also show the "
        "images and tables they contain. Exact string / identifier lookup is "
        "corpus.grep, not this tool. Read the candidate's document_id + "
        "section_path (or chunk_id, for image/table hits) with corpus.read "
        "next, not the filename."
    ),
    json_schema={
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "The fuzzy question to rank path and content against.",
            },
            "scope": SCOPE_SCHEMA,
            "chunk_types": chunk_types_schema(
                "Restrict hits to these chunk types. Old type names are rejected."
            ),
            "limit": {
                "type": "integer",
                "minimum": 1,
                "default": _DEFAULT_LIMIT,
                "description": "Max ranked candidates to return.",
            },
        },
        "required": ["query"],
        "additionalProperties": False,
    },
)
async def recall(ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
    query = str(args.get("query") or "").strip()
    if not query:
        return ToolResult(text="", error="recall requires query")
    requested_limit = int(args.get("limit", _DEFAULT_LIMIT))
    limit = capped_limit(requested_limit, ctx.budget)
    chunk_types = {
        str(t).strip().lower() for t in (args.get("chunk_types") or []) if str(t).strip()
    } or None

    scope: list[ScopeTarget] = []
    if args.get("scope") is not None:
        scope, scope_error = await resolve_search_scope(
            ctx.db,
            user_id=ctx.user_id,
            namespace=ctx.namespace,
            document_scope=ctx.document_scope,
            raw_scope=args.get("scope"),
        )
        if scope_error is not None:
            return ToolResult(text="", error=f"recall: {scope_error}")

    document_scope = (
        ctx.document_scope.narrow(scope_document_ids(scope)) if scope else ctx.document_scope
    )
    discovery = await hybrid_discovery(
        ctx.db,
        user_id=ctx.user_id,
        namespace=ctx.namespace,
        query=query,
        top_k=limit,
        exclude_document_ids=[],
        document_scope=document_scope,
        exclude_sections=[],
        chunk_types=chunk_types,
        revision_pins=CorpusRevisionContext.get_pins(),
        section_targets=[
            SectionTarget(
                target.document_id,
                target.section_path,
                target.page_paths,
                target.with_descendants,
            )
            for target in scope
        ]
        or None,
    )
    rows = list(discovery.payload.get("fused_rows") or [])

    media: list[dict[str, str]] = []
    if rows:
        rows, media = await mount_explore_hits(
            ctx, rows, char_budget=ctx.budget.max_chars
        )
    host_paths = await host_paths_for_hits(ctx, rows, scope)
    locations = await load_page_locations(ctx.db, hit_addresses(rows, host_paths))

    payload_rows: list[dict[str, Any]] = []
    lit_pages: list[dict[str, Any]] = []
    lines = [f"candidates={len(rows)}", *scope_note_lines(scope)]
    if len(rows) < 2:
        # No tool name named here on purpose — this fires on *every* weak
        # recall regardless of what a better next step happens to be for
        # this corpus/query, so it nudges the agent to change approach
        # without prescribing which other tool to reach for (that's already
        # covered generically in each other tool's own description).
        lines.append(
            "note: few or no candidates for this phrasing — rephrasing the "
            "query and calling recall again rarely surfaces more; a "
            "different exploration approach is more likely to help than "
            "repeating recall with synonyms."
        )
    if requested_limit > limit:
        lines.append(f"note: capped to budget.max_items={ctx.budget.max_items}")
    for hit in rows:
        snippet = _identifier_snippet(hit)
        chunk_type = str(hit.get("chunk_type") or "").strip()
        is_asset = chunk_type in HOSTED_ASSET_CHUNK_TYPES
        key = (str(hit.get("document_id") or ""), str(hit.get("chunk_id") or ""))
        section_path, hosted = (
            host_paths[key]
            if is_asset and key in host_paths
            else (hit.get("section_path"), None)
        )
        raw_score = hit.get("score")
        row = build_row(
            kind=chunk_type or "text",
            document_id=hit.get("document_id"),
            section_path=section_path,
            title=hit.get("source_file_name"),
            chunk_id=hit.get("chunk_id") if is_asset else None,
            snippet=snippet,
            score=float(raw_score) if raw_score is not None else None,
            hosted=hosted if is_asset else None,
            location=locations.get((str(hit.get("document_id") or ""), str(section_path))),
        )
        row["mounted_chunk_ids"] = hit["mounted_chunk_ids"]
        payload_rows.append(row)
        lines.append(format_row(row))
        matched_pages = coerce_page_nums(hit.get("matched_page_nums"))
        if matched_pages:
            row["matched_page_nums"] = matched_pages
            lit_pages.append(
                {
                    "document_id": str(hit.get("document_id") or ""),
                    "chunk_id": str(hit.get("chunk_id") or ""),
                    "section_path": str(section_path or ""),
                    "matched_page_nums": matched_pages,
                }
            )
            lines.append(f"  matched_pages={matched_pages}")
        rendered = str(hit.get("rendered") or "").strip()
        if rendered:
            lines.append(rendered)

    return ToolResult(
        text="\n".join(lines),
        payload={
            "rows": payload_rows,
            "details": {"capped": requested_limit > limit},
            "lit_pages": lit_pages,
        },
        refs=[
            {"document_id": hit.get("document_id"), "chunk_id": hit.get("chunk_id")}
            for hit in rows
        ],
        media=media,
    )
