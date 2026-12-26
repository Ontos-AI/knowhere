"""Shared ``scope`` parameter: narrow a tool call to one or more documents,
optionally to a section subtree within each.

Unifies what used to be five different narrowing parameters (``outline``'s
``document_id``/``path_prefix``, and ``document_ids`` on ``node_filter``,
``grep``, ``recall``, ``assets``) into one shape every map/hit tool shares:
``scope: [{document_id, section_path?}]``. Omitting ``section_path`` scopes to
the whole document; a given ``section_path`` scopes to that section and
everything under it.

A ``section_path`` that does not exist on the document's current revision is
an error — this never silently narrows to "whatever did resolve" or falls
back to the whole document. This is intentionally stricter than
``corpus.read``'s suffix-tolerant ``section_path_lookup.resolve_section_path_anchor``:
that module is a citation convenience for a model that may abbreviate a path
when *reading*; ``scope`` is a caller-declared boundary for *searching*, so
an exact match is required — the caller got this path from a prior
``outline``/``node_filter``/hit row and should copy it verbatim.
"""

from __future__ import annotations

from shared.services.retrieval.corpus_revision_context import CorpusRevisionContext

from shared.services.retrieval.corpus_storage import CorpusStorage
from shared.services.retrieval.lexical.additivevisibility import AdditiveVisibility

from dataclasses import dataclass, replace
from typing import Any

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from shared.services.retrieval.agent_tools.title_pages import TitleAddress, load_title_pages
from shared.services.retrieval.document_scope import DocumentScope
from shared.services.retrieval.search.lexical_text import normalize_section_path

SCOPE_ITEM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "document_id": {
            "type": "string",
            "description": "Document to include in this call's scope.",
        },
        "section_path": {
            "type": "string",
            "description": (
                "Restrict this document to this section and everything "
                "under it. Must be the exact section_path from a prior "
                "outline/node_filter/grep/recall row — not a partial or "
                "ancestor-omitting path. Omit for the whole document."
            ),
        },
    },
    "required": ["document_id"],
    "additionalProperties": False,
}

SCOPE_SCHEMA: dict[str, Any] = {
    "type": "array",
    "items": SCOPE_ITEM_SCHEMA,
    "minItems": 1,
    "description": (
        "One or more {document_id, section_path?} targets to search. "
        "Omitting section_path on an item scopes to that whole document; "
        "giving one scopes to that section and its full subtree. An "
        "unknown document_id or section_path fails the call instead of "
        "silently searching less than requested."
    ),
}


@dataclass(frozen=True)
class ScopeTarget:
    document_id: str
    job_result_id: str
    # ``None`` means the whole document; otherwise the exact, already
    # section_path-normalized subtree root.
    section_path: str | None
    # Set for a search of content only (``title_pages``): whether everything under
    # ``section_path`` is searched, the page rows its titles stand for, and what the
    # agent is told when they are short of the section.
    with_descendants: bool = True
    page_paths: frozenset[str] = frozenset()
    note: str | None = None


def parseScopeItems(raw_scope: object) -> tuple[list[tuple[str, str]], str | None]:
    """Parse caller targets before resolving them against a tool's publication."""
    items = raw_scope if isinstance(raw_scope, list) else []
    if not items:
        return [], "scope requires at least one {document_id, section_path?} item"

    scope_items: list[tuple[str, str]] = []
    for item in items:
        if not isinstance(item, dict):
            return [], f"scope item must be an object with document_id, got {item!r}"
        document_id: str = str(item.get("document_id") or "").strip()
        if not document_id:
            return [], "scope item requires document_id"
        raw_path: str = str(item.get("section_path") or "").strip()
        if "\x00" in raw_path:
            return [], "scope item section_path must not contain NUL characters"
        scope_items.append((document_id, raw_path))
    return scope_items, None


def describeUnknownPath(documentId: str, path: str) -> str:
    return (
        f"unknown section_path for {documentId}: {path!r} — "
        "use the exact section_path from a prior outline/node_filter/"
        "grep/recall row"
    )


async def resolve_scope(
    db: AsyncSession,
    *,
    user_id: str,
    namespace: str,
    document_scope: DocumentScope,
    raw_scope: Any,
) -> tuple[list[ScopeTarget], str | None]:
    """Resolve each explicitly named document and exact path or fail the call."""
    corpusStorage: CorpusStorage = CorpusStorage.resolve_namespace(namespace)
    scope_items, error = parseScopeItems(raw_scope)
    if error is not None:
        return [], error

    document_ids: list[str] = [document_id for document_id, _ in scope_items]
    documents = (
        (
            await db.execute(
                select(corpusStorage.Document)
                .where(corpusStorage.Document.document_id.in_(document_ids))
                .where(corpusStorage.Document.user_id == corpusStorage.resolve_owner(user_id))
                .where(corpusStorage.Document.namespace == namespace)
                .where(corpusStorage.Document.status == "active")
                .where(document_scope.predicate(corpusStorage.Document.document_id))
            )
        )
        .scalars()
        .all()
    )
    revision_by_doc = {
        d.document_id: revision for d in documents if (revision := CorpusRevisionContext.resolve_revision(d.document_id, d.current_job_result_id))
    }

    targets: list[ScopeTarget] = []
    for document_id, raw_path in scope_items:
        job_result_id = revision_by_doc.get(document_id)
        if not job_result_id:
            return [], f"unknown document_id: {document_id}"
        if not raw_path:
            targets.append(ScopeTarget(document_id, job_result_id, None))
            continue
        normalized = normalize_section_path(raw_path)
        exists = (
            await db.execute(
                select(corpusStorage.DocumentSection.section_id)
                .where(corpusStorage.DocumentSection.document_id == document_id)
                .where(corpusStorage.DocumentSection.job_result_id == job_result_id)
                .where(corpusStorage.DocumentSection.section_path == normalized)
                .where(AdditiveVisibility.allowsAddressedSection(namespace))
            )
        ).first()
        if exists is None:
            return [], describeUnknownPath(document_id, normalized)
        targets.append(ScopeTarget(document_id, job_result_id, normalized))
    return targets, None


async def resolve_search_scope(
    db: AsyncSession,
    *,
    user_id: str,
    namespace: str,
    document_scope: DocumentScope,
    raw_scope: Any,
) -> tuple[list[ScopeTarget], str | None]:
    """``resolve_scope`` for a search of content: each section target carries its titles' page rows.

    A title of the chapter tree is searched through the page rows it stands
    for (``title_pages``). A target naming a title with neither content nor
    a page is an error.
    """
    targets, error = await resolve_scope(
        db,
        user_id=user_id,
        namespace=namespace,
        document_scope=document_scope,
        raw_scope=raw_scope,
    )
    if error is not None:
        return [], error
    storage: CorpusStorage = CorpusStorage.resolve_namespace(namespace)
    section, chunk = storage.DocumentSection, storage.DocumentChunk
    title_pages = await load_title_pages(
        db,
        namespace=namespace,
        addresses=[
            TitleAddress(target.document_id, target.job_result_id, target.section_path)
            for target in targets
            if target.section_path is not None
        ],
        with_descendants=True,
    )
    searched: list[ScopeTarget] = []
    for target in targets:
        if target.section_path is None:
            searched.append(target)
            continue
        titles = title_pages[
            TitleAddress(target.document_id, target.job_result_id, target.section_path)
        ]
        resolved = replace(
            target,
            section_path=titles.section_path,
            with_descendants=titles.with_descendants,
            page_paths=titles.page_paths,
            note=titles.note,
        )
        searched.append(resolved)
        if titles.unlocated is None:
            continue
        holds_content = (
            await db.execute(
                select(chunk.id)
                .join(section, section.section_id == chunk.section_id)
                .where(
                    chunk.job_result_id == target.job_result_id,
                    scope_orm_clause(
                        [resolved],
                        document_id_col=chunk.document_id,
                        section_path_col=section.section_path,
                    ),
                    AdditiveVisibility.allowsFreshChunk(namespace),
                )
                .limit(1)
            )
        ).first()
        if holds_content is None:
            return [], titles.unlocated
    return searched, None


def scope_note_lines(scope: list[ScopeTarget]) -> list[str]:
    """What a search tells the agent about targets searched short of their section."""
    return [f"note: {target.note}" for target in scope if target.note is not None]


def scope_document_ids(scope: list[ScopeTarget]) -> list[str]:
    return sorted({target.document_id for target in scope})


def scope_orm_clause(
    scope: list[ScopeTarget],
    *,
    document_id_col: Any,
    section_path_col: Any,
) -> Any:
    """OR of per-target ``(document_id AND section)`` clauses for an ORM query."""
    per_target = []
    for target in scope:
        clauses: list[Any] = [document_id_col == target.document_id]
        if target.section_path is not None:
            paths = [section_path_col.in_([target.section_path, *target.page_paths])]
            if target.with_descendants:
                paths.append(section_path_col.like(f"{target.section_path} / %"))
            clauses.append(or_(*paths))
        per_target.append(and_(*clauses))
    return or_(*per_target)
