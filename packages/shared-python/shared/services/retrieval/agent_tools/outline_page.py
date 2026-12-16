"""Opt-in outline pages. The cursor and headers share the model's text budget."""

from typing import Any

from shared.services.retrieval.agent_tools.enrichment_state import STATUS_TEXT, format_still_structuring_note
from shared.services.retrieval.agent_tools.outline_cursor import OutlineCursor, OutlinePosition
from shared.services.retrieval.agent_tools.outline_query import loadRootLevels, readPageSections
from shared.services.retrieval.agent_tools.outline_section import buildOutlineRow
from shared.services.retrieval.agent_tools.registry import MAP_TOOL_CHAR_BUDGET, ToolContext, ToolResult
from shared.services.retrieval.agent_tools.scope import ScopeTarget
from shared.services.retrieval.agent_tools.snippet import format_row
from shared.services.retrieval.corpus_storage import CorpusStorage

_RESTART: str = (
    "outline: invalid or stale cursor. Keep scope and depth unchanged. "
    "If a document changed, restart without cursor and pass limit."
)


async def readOutlinePage(
    ctx: ToolContext,
    storage: CorpusStorage,
    targets: list[ScopeTarget],
    depth: int | None,
    names: dict[str, str],
    textTargets: list[ScopeTarget],
    limit: int,
    cursor: str | None,
) -> ToolResult:
    continuation: OutlineCursor = OutlineCursor(ctx, targets, depth)
    position: OutlinePosition | None = continuation.decode(cursor) if cursor is not None else None
    if cursor is not None and position is None:
        return ToolResult(text="", error=_RESTART)

    note: str = ""
    if textTargets:
        files: list[str] = [names[target.document_id] for target in textTargets]
        if sum(map(len, files)) + len(files) * 2 > 1000:
            files = [f"{len(files)} documents"]
        note = f"note: {format_still_structuring_note(files)}\n"
    if len(textTargets) == len(targets):
        return ToolResult(text=note.rstrip(), payload={"rows": [], "details": {
            "nextCursor": None, "documents": names, "enrichment_status": STATUS_TEXT,
        }})

    levels: dict[ScopeTarget, int] = await loadRootLevels(ctx, storage, targets)
    for target in targets:
        if target not in levels:
            return ToolResult(text="", error=(
                f"outline: {target.section_path} in {target.document_id} is a "
                "leaf section (no child sections) — call corpus.read on it directly instead."
            ))

    candidates = [
        item async for item in readPageSections(
            ctx, storage, targets, levels, depth, position, limit + 1,
        )
    ]
    if position and (not candidates or candidates[0][0] != position):
        return ToolResult(text="", error=_RESTART)

    rows: list[dict[str, Any]] = []
    documents: dict[str, str] = {}
    lines: list[str] = []
    length: int = 0
    header: str = f"{note}sections=0"
    nextCursor: str | None = None
    footer: str = ""
    for i, (key, section) in enumerate(candidates[:limit]):
        row = buildOutlineRow(section, levels[targets[key.targetIndex]])
        line: str = format_row(row)
        documentId: str = section.document_id
        pageNames = {**documents, documentId: names[documentId]}
        filesLabel = ", ".join(f"{name} ({item})" for item, name in pageNames.items())
        candidateHeader = f"{note}documents={filesLabel} sections={i + 1}"
        # Budget for the exact continuation that follows this row. On overflow
        # the previous continuation points to this row, even at a document boundary.
        following = continuation.encode(candidates[i + 1][0]) if i + 1 < len(candidates) else None
        candidateFooter = f"\nnextCursor={following}" if following else ""
        size: int = len(candidateHeader) + length + 1 + len(line) + len(candidateFooter)
        if size > MAP_TOOL_CHAR_BUDGET:
            if rows:
                break
            return ToolResult(text="", error=(
                f"outline: one section in {documentId} exceeds the {MAP_TOOL_CHAR_BUDGET}-character "
                "page budget. Use corpus.read for a known path or corpus.grep on this document."
            ))
        rows.append(row)
        lines.append(line)
        length += 1 + len(line)
        header, documents = candidateHeader, pageNames
        nextCursor, footer = following, candidateFooter

    return ToolResult(
        text="\n".join([header, *lines]) + footer,
        payload={"rows": rows, "details": {
            "hidden_count": 0, "documents": documents, "nextCursor": nextCursor,
        }},
        refs=[{"document_id": row["document_id"], "section_path": row["section_path"]} for row in rows],
    )
