"""Capture grep membership in one short SQL snapshot and recheck access separately."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass

from sqlalchemy import (
    ColumnElement, Result, String, TableValuedAlias, all_, and_, any_, cast, func, literal, or_, select, tuple_,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from shared.models.database.document import Document, DocumentChunk, DocumentSection
from shared.services.retrieval.agent_tools.enrichment_state import (
    STATUS_TEXT, format_scanned_pages_pending_ocr_note, load_revision_enrichment_status,
)
from shared.services.retrieval.agent_tools.registry import ToolContext
from shared.services.retrieval.agent_tools.scope import ScopeTarget, describeUnknownPath, parseScopeItems
from shared.services.retrieval.corpus_revision_context import CorpusRevisionContext
from shared.services.retrieval.document_scope import DocumentScope
from shared.services.retrieval.execution.postgresql_snapshot import open_postgresql_snapshot
from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepindex.selection import GrepSelection
from shared.services.retrieval.lexical.grepselection import SelectedGrepBuild
from shared.services.retrieval.search.lexical_text import normalize_section_path

# PostgreSQL btrim defaults to spaces. Match the full set removed by str.strip().
_WHITESPACE: str = (
    "\t\n\v\f\r\x1c\x1d\x1e\x1f \x85\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005"
    "\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000"
)


class InvalidGrepScope(ValueError):
    """A caller-supplied target is not visible in the committed publication."""


def _hasScannedPage() -> ColumnElement[bool]:
    # Missing keys are SQL NULL, distinct from an explicit JSON null. Neither
    # can be skipped by bool_and when there are other pages in the document.
    assets: ColumnElement[object] = cast(DocumentChunk.chunk_metadata["page_assets"], JSONB)
    falsy: tuple[str, ...] = ("null", "false", "0", '""', "[]", "{}")
    return and_(
        func.btrim(func.coalesce(DocumentChunk.content, ""), _WHITESPACE) == "",
        assets.is_not(None),
        assets.not_in([cast(literal(value), JSONB) for value in falsy]),
    )


@dataclass(frozen=True)
class GrepScope:
    revisions: Mapping[str, str]
    names: Mapping[str, str]
    targets: list[ScopeTarget]
    builds: Mapping[str, SelectedGrepBuild]
    sections: Mapping[str, tuple[str, ...]]
    historical: frozenset[str] = frozenset()

    @staticmethod
    def allowDocuments(ctx: ToolContext, documents: list[str] | None = None) -> ColumnElement[bool]:
        # A pinned roster can exceed asyncpg's parameter limit. Keep access
        # checks atomic with one array per membership filter.
        scope: DocumentScope = ctx.document_scope if documents is None else ctx.document_scope.narrow(documents)
        clauses: list[ColumnElement[bool]] = []
        if scope.include is not None:
            allowed: list[str] = sorted(scope.include - scope.exclude)
            clauses.append(Document.document_id == any_(literal(allowed, ARRAY(String))))
        elif scope.exclude:
            clauses.append(Document.document_id != all_(literal(sorted(scope.exclude), ARRAY(String))))
        return and_(
            Document.user_id == ctx.user_id, Document.namespace == ctx.namespace,
            Document.status == "active", Document.current_job_result_id.is_not(None),
            *clauses,
        )

    @classmethod
    async def hasDocuments(cls, ctx: ToolContext) -> bool:
        """An empty namespace needs no physical index or lease."""
        async with open_postgresql_snapshot(ctx.db) as database:
            return bool(await database.scalar(select(select(Document.document_id).where(cls.allowDocuments(ctx)).exists())))

    @classmethod
    async def capture(cls, ctx: ToolContext, rawScope: object) -> GrepScope:
        """Intersect the pinned roster with fresh revisions, as required by additive visibility."""
        items: list[tuple[str, str]] = []
        if rawScope is not None:
            items, error = parseScopeItems(rawScope)
            if error:
                raise InvalidGrepScope(error)
        async with open_postgresql_snapshot(ctx.db) as database:
            requested: list[str] | None = [identity for identity, _ in items] if items else None
            statement = select(
                Document.document_id, Document.current_job_result_id, Document.source_file_name,
            ).where(cls.allowDocuments(ctx, requested)).order_by(Document.document_id)
            revisions: dict[str, str] = {}
            names: dict[str, str] = {}
            historical: set[str] = set()
            for identity, current, name in (await database.execute(statement)).all():
                revision: str | None = CorpusRevisionContext.resolve_revision(identity, current)
                if revision and revision != current:
                    historical.add(identity)
                elif revision:
                    revisions[identity] = revision
                    names[identity] = name or ""
            targets: list[ScopeTarget] = []
            for identity, path in items:
                if identity in historical:
                    # Historical sections cannot satisfy allowsFreshSection.
                    if path:
                        raise InvalidGrepScope(describeUnknownPath(identity, normalize_section_path(path)))
                    continue
                if identity not in revisions:
                    raise InvalidGrepScope(f"unknown document_id: {identity}")
                targets.append(ScopeTarget(identity, revisions[identity], normalize_section_path(path) if path else None))
            if not revisions:
                return cls({}, {}, [], {}, {}, frozenset(historical))
            selected: tuple[SelectedGrepBuild, ...] = await SelectedGrepBuild.load(
                database, userId=ctx.user_id, namespace=ctx.namespace, revisions=revisions,
            )
            builds: dict[str, SelectedGrepBuild] = {build.buildId: build for build in selected}
            if (len(builds) != len(selected) or
                    {(build.documentId, build.revisionId) for build in selected} != set(revisions.items())):
                raise LexicalIndexError("Incomplete committed grep selection", isRetryable=True)
            scope: GrepScope = cls(revisions, names, targets, builds, {})
            sections: dict[str, tuple[str, ...]] = await scope._resolveSections(database, ctx)
            return cls(revisions, names, targets, builds, sections, frozenset(historical))

    def selectBuilds(self, *, epoch: int, indexUuid: str) -> tuple[GrepSelection, ...]:
        if any(build.epoch != epoch or build.indexUuid != indexUuid for build in self.builds.values()):
            raise LexicalIndexError("Grep lease differs from committed index", isRetryable=True)
        return tuple(
            GrepSelection(
                documentId=build.documentId, revisionId=build.revisionId, buildId=build.buildId,
                expectedCount=build.expectedCount, sectionIds=self.sections.get(build.documentId),
                sourceHash=build.sourceHash,
            ) for build in self.builds.values()
        )

    def _allowRevisions(
        self, model: type[DocumentChunk] | type[DocumentSection], documentIds: set[str],
    ) -> ColumnElement[bool]:
        # Preserve document/revision pairs without expanding a bind per key.
        documents: list[str] = sorted(documentIds)
        revisions: list[str] = [self.revisions[identity] for identity in documents]
        pairs: TableValuedAlias = func.unnest(
            literal(documents, ARRAY(String)), literal(revisions, ARRAY(String)),
        ).table_valued("document_id", "revision_id").render_derived()
        return tuple_(model.document_id, model.job_result_id).in_(select(pairs.c.document_id, pairs.c.revision_id))

    def _allowAttempts(self, documentIds: set[str]) -> ColumnElement[bool]:
        attempts: set[str] = {
            build.attemptId for build in self.builds.values()
            if build.attemptId is not None and build.documentId in documentIds
        }
        return or_(
            DocumentChunk.enrichment_attempt_id.is_(None),
            DocumentChunk.enrichment_attempt_id == any_(literal(sorted(attempts), ARRAY(String))),
        )

    def allowChunks(self, documentIds: set[str]) -> ColumnElement[bool]:
        """Constrain SQL supplements to captured revisions and contributing attempts."""
        return and_(self._allowRevisions(DocumentChunk, documentIds), self._allowAttempts(documentIds))

    async def _resolveSections(self, database: AsyncSession, ctx: ToolContext) -> dict[str, tuple[str, ...]]:
        requested: set[str] = {target.document_id for target in self.targets if target.section_path is not None}
        if not requested:
            return {}
        # Capture all exact paths for the targeted documents in one query. An
        # ancestor without its own chunks is valid only with committed children.
        committed = select(DocumentChunk.id).where(
            DocumentChunk.user_id == ctx.user_id, DocumentChunk.namespace == ctx.namespace,
            DocumentChunk.document_id == DocumentSection.document_id,
            DocumentChunk.job_result_id == DocumentSection.job_result_id,
            DocumentChunk.section_id == DocumentSection.section_id, self._allowAttempts(requested),
        ).exists()
        rows: Result[tuple[str, str, str, bool]] = await database.execute(select(
            DocumentSection.document_id, DocumentSection.section_id, DocumentSection.section_path, committed,
        ).where(
            DocumentSection.user_id == ctx.user_id, DocumentSection.namespace == ctx.namespace,
            self._allowRevisions(DocumentSection, requested),
        ))
        paths: dict[str, dict[str, tuple[str, bool]]] = defaultdict(dict)
        for identity, section, path, hasChunks in rows:
            paths[identity][path] = section, hasChunks
        unrestricted: set[str] = {target.document_id for target in self.targets if target.section_path is None}
        allowed: dict[str, set[str]] = defaultdict(set)
        for target in self.targets:
            if target.section_path is None:
                continue
            path: str = target.section_path
            members: set[str] = {
                section for candidate, (section, hasChunks) in paths[target.document_id].items()
                if hasChunks and (candidate == path or candidate.startswith(path + " / "))
            }
            if not members or path not in paths[target.document_id]:
                raise InvalidGrepScope(describeUnknownPath(target.document_id, path))
            if target.document_id not in unrestricted:
                allowed[target.document_id].update(members)
        return {identity: tuple(sorted(members)) for identity, members in allowed.items()}

    async def checkAccess(self, ctx: ToolContext) -> None:
        # Replacements can change the current revision without revoking access
        # to the captured one. Do not restart just because a publication won.
        if not self.revisions:
            return
        active: set[str] = set(await ctx.db.scalars(select(Document.document_id).where(
            self.allowDocuments(ctx, list(self.revisions)),
        )))
        await ctx.db.commit()
        if active != set(self.revisions):
            ctx.log_fields["access_changed"] = 1
            raise LexicalIndexError("Grep document access changed", isRetryable=True)

    async def requireBodies(self, ctx: ToolContext, documents: set[str]) -> None:
        """A retired host must not turn a visible asset into a free-standing asset."""
        expected: int = sum(build.expectedCount for build in self.builds.values() if build.documentId in documents)
        count: int | None = await ctx.db.scalar(select(func.count()).select_from(DocumentChunk).where(
            DocumentChunk.user_id == ctx.user_id, DocumentChunk.namespace == ctx.namespace,
            DocumentChunk.term_search_text.is_not(None), self.allowChunks(documents),
        ))
        if count != expected:
            ctx.log_fields["missing_source"] = 1
            raise LexicalIndexError("Selected grep bodies were retired", isRetryable=True)

    async def loadPendingNote(self, ctx: ToolContext) -> str | None:
        status: dict[str, str] = await load_revision_enrichment_status(ctx.db, set(self.revisions.values()))
        documents: set[str] = {
            identity for identity, revision in self.revisions.items() if status.get(revision) == STATUS_TEXT
        }
        if not documents:
            return None
        await self.requireBodies(ctx, documents)
        awaiting: set[str] = set(await ctx.db.scalars(
            select(DocumentChunk.document_id)
            .join(Document, Document.document_id == DocumentChunk.document_id)
            .where(
                self.allowDocuments(ctx, list(documents)), self.allowChunks(documents),
                DocumentChunk.user_id == ctx.user_id, DocumentChunk.namespace == ctx.namespace,
                DocumentChunk.chunk_type == "page",
            )
            .group_by(DocumentChunk.document_id)
            .having(func.bool_and(_hasScannedPage()))
        ))
        names: list[str] = [self.names[identity] or identity for identity in self.revisions if identity in awaiting]
        return format_scanned_pages_pending_ocr_note(names) if names else None
