"""Decide which matched grep builds a caller may see.

A search covers the whole physical index, so its hits can belong to a build that
is not published yet, was replaced, or belongs to an archived or hidden document.
Only the documents that matched are checked. The work follows the matches, not
the size of the namespace.

A build is committed for a read if it was live at the read's instant, which is not
after the search began (see ``GrepReadPoint``). Cleanup keeps its rows for longer
than a read can last, so a publication during the read cannot remove them or mix
two versions. Missing rows are found by the hourly ``GrepCoverage`` check, not here.

Every method that queries runs in the caller's ``open_postgresql_snapshot``.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import replace
from collections.abc import Iterable
from contextlib import AbstractContextManager
from datetime import datetime
import time
from typing import NamedTuple

from sqlalchemy import (
    ColumnElement, Result, Select, String, TableValuedAlias, and_, cast, func, literal, not_, or_, select,
    tuple_,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from shared.models.database.document import Document, DocumentChunk, DocumentSection
from shared.models.database.grepbuild import GrepBuildReceipt
from shared.models.database.job import Job
from shared.models.database.job_result import JobResult
from shared.models.database.lexicalnamespace import LexicalNamespaceIndex
from shared.services.jobs.lifecycle.directory_titles import is_directory_title_section
from shared.services.jobs.page_units import is_text_page_row
from shared.services.retrieval.agent_tools.enrichment_state import (
    STATUS_COARSE, STATUS_COMPLETE, STATUS_TEXT, format_scanned_pages_pending_ocr_note, load_revision_enrichment_status,
)
from shared.services.retrieval.agent_tools.registry import ToolContext
from shared.services.retrieval.agent_tools.scope import ScopeTarget, describeUnknownPath, parseScopeItems
from shared.services.retrieval.agent_tools.title_pages import TitleAddress, TitlePages, load_title_pages
from shared.services.retrieval.corpus_revision_context import CorpusRevisionContext
from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepindex.filter import MAXIMUM_FILTER_VALUES, GrepFilter
from shared.services.retrieval.lexical.grepindex.readpoint import GrepReadPoint
from shared.services.retrieval.lexical.grepindex.selection import GrepSelection
from shared.services.retrieval.lexical.grepselection import SelectedGrepBuild
from shared.services.retrieval.lexical.scope import LexicalScope
from shared.services.retrieval.search.lexical_text import normalize_section_path

# PostgreSQL btrim defaults to spaces. Match the full set removed by str.strip().
_WHITESPACE: str = (
    "\t\n\v\f\r\x1c\x1d\x1e\x1f \x85\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005"
    "\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000"
)


class InvalidGrepScope(ValueError):
    """A caller-supplied target is not visible in the committed publication."""


class PublishedDuringSearch(Exception):
    """A matched document changed version around the start of the search. Search again."""

    def __init__(self, observedAt: datetime) -> None:
        super().__init__("A matched document was published during the search")
        # The next search starts after this database time.
        self.observedAt: datetime = observedAt


def _selectIds(values: list[str]) -> Select[tuple[str]]:
    """Keep one bind parameter without scanning a generic-plan array for each candidate row."""
    return select(func.unnest(literal(values, ARRAY(String)), type_=String))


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


class _CommittedDocument(NamedTuple):
    name: str
    revisionId: str
    builds: tuple[SelectedGrepBuild, ...]


class GrepScope:
    """One read attempt. Every document is decided once, so all its results use one version."""

    def __init__(self, ctx: ToolContext, *, readDocuments: set[str], earliest: datetime | None = None) -> None:
        """``readDocuments`` collects the documents of all attempts of one call."""
        self.targets: list[ScopeTarget] = []
        # None searches the whole namespace.
        self.filter: GrepFilter | None = None
        self._coversNamespace: bool = False
        self._ctx: ToolContext = ctx
        self._earliest: datetime | None = earliest
        self._searchStartedAt: float | None = None
        self._point: GrepReadPoint | None = None
        self._readDocuments: set[str] = readDocuments
        self._documents: dict[str, _CommittedDocument] = {}
        self._builds: dict[str, SelectedGrepBuild | None] = {}
        self._bindings: dict[str, str] = {}

    @staticmethod
    def allowDocuments(ctx: ToolContext, documents: Iterable[str] | None = None) -> ColumnElement[bool]:
        """Without ``documents``, the caller must apply ``ctx.document_scope`` to the result."""
        clauses: list[ColumnElement[bool]] = []
        if documents is not None:
            # One array per filter. The list can exceed asyncpg's parameter limit.
            allowed: list[str] = sorted(filter(ctx.document_scope.allows, set(documents)))
            clauses.append(Document.document_id.in_(_selectIds(allowed)))
        return and_(
            Document.user_id == ctx.user_id, Document.namespace == ctx.namespace,
            Document.status == "active", Document.current_job_result_id.is_not(None),
            *clauses,
        )

    async def hasDocuments(self) -> bool:
        ctx: ToolContext = self._ctx
        return bool(await ctx.db.scalar(select(select(Document.document_id).where(self.allowDocuments(ctx)).exists())))

    def startSearch(self) -> None:
        self._searchStartedAt = time.monotonic()

    async def requireIndex(self) -> GrepReadPoint:
        """Fail unless the registry allows reads. The first call fixes the instant of this attempt."""
        if self._point is None:
            self._point = await GrepReadPoint.load(
                self._ctx.db, LexicalScope(ownerId=self._ctx.user_id, namespace=self._ctx.namespace),
                searchStartedAt=self._searchStartedAt, earliest=self._earliest,
            )
        return self._point

    async def confirmIndex(self, indexUuid: str) -> None:
        """The searched index must be the registered one."""
        if (await self.requireIndex()).indexUuid != indexUuid:
            raise LexicalIndexError("Grep snapshot index changed", isRetryable=True)

    async def resolveTargets(self, rawScope: object, *, documentCounts: bool = False) -> None:
        """Resolve the documents and sections that the caller named."""
        items, error = parseScopeItems(rawScope)
        if error:
            raise InvalidGrepScope(error)
        if items:
            await self._resolveTargets(self._ctx.db, items)
        if documentCounts and self.filter is not None and not self.filter.sectionIds:
            count: int = len(self.filter.documentIds)
            if count > MAXIMUM_FILTER_VALUES:
                # Every distinct ID was authorized in this snapshot. A bounded
                # probe for one more active document proves the roster is complete.
                extra = select(Document.document_id).where(self.allowDocuments(self._ctx)).offset(count).limit(1)
                self._coversNamespace = await self._ctx.db.scalar(extra) is None

    async def _resolveTargets(self, database: AsyncSession, items: list[tuple[str, str]]) -> None:
        rows: Result[tuple[str, str | None]] = await database.execute(select(
            Document.document_id, Document.current_job_result_id,
        ).where(self.allowDocuments(self._ctx, [identity for identity, _ in items])))
        current: dict[str, str] = {identity: revision for identity, revision in rows if revision is not None}
        for identity, path in items:
            revision: str | None = CorpusRevisionContext.resolve_revision(identity, current.get(identity))
            if identity not in current or not revision:
                raise InvalidGrepScope(f"unknown document_id: {identity}")
            if revision != current[identity]:
                self._requireReadable(identity)
                # Historical sections cannot satisfy allowsFreshSection.
                if path:
                    raise InvalidGrepScope(describeUnknownPath(identity, normalize_section_path(path)))
                continue
            self.targets.append(ScopeTarget(identity, revision, normalize_section_path(path) if path else None))
        documents: set[str] = {target.document_id for target in self.targets}
        if documents:
            await self._decide(database, GrepBuildReceipt.documentId.in_(_selectIds(sorted(documents))))
        if not documents.issubset(self._documents):
            raise LexicalIndexError("Committed grep coverage is incomplete", isRetryable=True)
        self.filter = GrepFilter(
            documentIds=frozenset(target.document_id for target in self.targets if target.section_path is None),
            sectionIds=await self._resolveSections(database),
        )

    async def decideBuilds(self, buildIds: set[str]) -> None:
        unknown: list[str] = sorted(buildIds - self._builds.keys())
        if not unknown:
            return
        if self._coversNamespace:
            # An unfiltered search can see archived or newly published builds.
            # Only the builds captured for the named documents may contribute.
            self._builds.update(dict.fromkeys(unknown))
            return
        # Read every build of the matched documents. A later page may match
        # another one, and by then a publication can have replaced it.
        matched = aliased(GrepBuildReceipt)
        await self._decide(self._ctx.db, GrepBuildReceipt.documentId.in_(
            select(matched.documentId).where(matched.id.in_(_selectIds(unknown))),
        ))
        for identity in unknown:
            # Cleanup already removed the receipt. No running read can need it.
            self._builds.setdefault(identity, None)

    async def _decide(self, database: AsyncSession, condition: ColumnElement[bool]) -> None:
        point: GrepReadPoint = await self.requireIndex()
        receipt = GrepBuildReceipt
        wasLive: ColumnElement[bool] = and_(
            receipt.verifiedAt.is_not(None), receipt.verifiedAt <= point.instant,
            or_(receipt.state == "published",
                and_(receipt.state == "retired", receipt.cleanupAfter > point.instant)),
        )
        hasChanged: ColumnElement[bool] = and_(
            receipt.verifiedAt.is_not(None),
            or_(and_(receipt.state == "published", receipt.verifiedAt > point.instant),
                and_(receipt.state == "retired", receipt.cleanupAfter > point.instant)),
        )
        # A previous release can replace a document without its grep build.
        matchesIndex: ColumnElement[bool] = and_(
            receipt.indexUuid == point.indexUuid, receipt.epoch == point.epoch, LexicalNamespaceIndex.id.is_not(None),
            or_(receipt.state != "published", receipt.attemptId.is_not(None),
                receipt.sourceBuildId == Document.current_indexing_build_id),
        )
        rows = await database.execute(
            select(receipt.documentId, receipt.revisionId, receipt.id, receipt.sourceBuildId, receipt.attemptId,
                   receipt.indexUuid, receipt.epoch, receipt.expectedCount, receipt.sourceHash,
                   wasLive, hasChanged, matchesIndex, Document.current_job_result_id, Document.source_file_name)
            .outerjoin(Document, and_(Document.document_id == receipt.documentId, self.allowDocuments(self._ctx)))
            .outerjoin(LexicalNamespaceIndex, and_(
                LexicalNamespaceIndex.id == receipt.namespaceIndexId,
                LexicalNamespaceIndex.indexUuid == receipt.bm25IndexUuid,
            ))
            .where(receipt.namespaceIndexId == point.namespaceIndexId, condition)
            .order_by(receipt.documentId, receipt.sourceBuildId)
        )
        committed: dict[str, list[SelectedGrepBuild]] = defaultdict(list)
        names: dict[str, str] = {}
        replaced: dict[str, str] = {}
        for *fields, isLive, isRecent, isCurrent, currentRevision, name in rows:
            build: SelectedGrepBuild = SelectedGrepBuild(*fields)
            self._builds[build.buildId] = None
            if currentRevision is None or not self._ctx.document_scope.allows(build.documentId):
                continue
            # An estimated instant can precede a version the caller already knows.
            if isRecent and point.isEstimated:
                raise PublishedDuringSearch(point.observedAt)
            if not isLive:
                continue
            if CorpusRevisionContext.resolve_revision(build.documentId, build.revisionId) != build.revisionId:
                self._requireReadable(build.documentId)
                continue
            if not isCurrent:
                raise LexicalIndexError("Grep build differs from the committed publication", isRetryable=True)
            self._builds[build.buildId] = build
            committed[build.documentId].append(build)
            if currentRevision == build.revisionId:
                names[build.documentId] = name or ""
            else:
                replaced[build.revisionId] = build.documentId
                names[build.documentId] = build.documentId
        if replaced:
            names.update(await self._loadOriginalNames(database, replaced))
        for identity, builds in committed.items():
            if len({build.revisionId for build in builds}) != 1:
                raise LexicalIndexError("Ambiguous committed grep revision", isRetryable=True)
            self._documents[identity] = _CommittedDocument(names[identity], builds[0].revisionId, tuple(builds))
        self._readDocuments.update(committed)

    async def _loadOriginalNames(self, database: AsyncSession, replaced: dict[str, str]) -> dict[str, str]:
        # A replacement committed after the read point. Only the selected job can name its hits.
        rows = await database.execute(select(
            JobResult.id, JobResult.document_id, Job.job_metadata["source_file_name"].as_string(),
        ).join(Job, Job.job_id == JobResult.job_id).where(
            JobResult.id.in_(_selectIds(list(replaced))), Job.user_id == self._ctx.user_id,
        ))
        return {
            documentId: name for revision, documentId, name in rows
            if documentId is not None and replaced[revision] == documentId and name
        }

    def _requireReadable(self, documentId: str) -> None:
        # An earlier attempt of this call read the pinned revision. Leaving it
        # out now would turn a lost version into an apparently complete result.
        if documentId in self._readDocuments:
            raise LexicalIndexError("Pinned grep publication is no longer readable", isRetryable=True)

    def getBuild(self, buildId: str) -> SelectedGrepBuild | None:
        """The committed build, or None if its rows must be ignored. Requires ``decideBuilds``."""
        return self._builds[buildId]

    def getBinding(self, build: SelectedGrepBuild) -> str:
        assert self._point is not None
        if build.buildId not in self._bindings:
            self._bindings[build.buildId] = GrepSelection(
                build.documentId, build.revisionId, build.buildId, build.expectedCount, build.sourceHash,
            ).getBinding(self._point.namespaceIndexId)
        return self._bindings[build.buildId]

    def getName(self, documentId: str) -> str:
        return self._documents[documentId].name

    def bindRevisions(self, documentIds: Iterable[str]) -> AbstractContextManager[None]:
        """Make shared readers use the committed revisions of these documents."""
        return CorpusRevisionContext.bind({identity: self._documents[identity].revisionId for identity in documentIds})

    def _allowRevisions(
        self, model: type[DocumentChunk] | type[DocumentSection], documentIds: set[str],
    ) -> ColumnElement[bool]:
        # Preserve document/revision pairs without expanding a bind per key.
        documents: list[str] = sorted(documentIds)
        revisions: list[str] = [self._documents[identity].revisionId for identity in documents]
        pairs: TableValuedAlias = func.unnest(
            literal(documents, ARRAY(String)), literal(revisions, ARRAY(String)),
        ).table_valued("document_id", "revision_id").render_derived()
        return tuple_(model.document_id, model.job_result_id).in_(select(pairs.c.document_id, pairs.c.revision_id))

    def _allowAttempts(self, documentIds: set[str]) -> ColumnElement[bool]:
        attempts: set[str] = {
            build.attemptId for identity in documentIds for build in self._documents[identity].builds
            if build.attemptId is not None
        }
        return or_(
            DocumentChunk.enrichment_attempt_id.is_(None),
            DocumentChunk.enrichment_attempt_id.in_(_selectIds(sorted(attempts))),
        )

    def allowChunks(self, documentIds: set[str]) -> ColumnElement[bool]:
        """Constrain SQL supplements to captured revisions and contributing attempts."""
        return and_(self._allowRevisions(DocumentChunk, documentIds), self._allowAttempts(documentIds))

    async def _resolveSections(self, database: AsyncSession) -> frozenset[str]:
        ctx: ToolContext = self._ctx
        requested: set[str] = {target.document_id for target in self.targets if target.section_path is not None}
        if not requested:
            return frozenset()
        # Capture all exact paths for the targeted documents in one query. An
        # ancestor without its own chunks is valid only with committed children.
        committed = select(DocumentChunk.id).where(
            DocumentChunk.user_id == ctx.user_id, DocumentChunk.namespace == ctx.namespace,
            DocumentChunk.document_id == DocumentSection.document_id,
            DocumentChunk.job_result_id == DocumentSection.job_result_id,
            DocumentChunk.section_id == DocumentSection.section_id, self._allowAttempts(requested),
        ).exists()
        rows: Result[tuple[str, str, str, bool, bool]] = await database.execute(select(
            DocumentSection.document_id, DocumentSection.section_id, DocumentSection.section_path, committed,
            is_directory_title_section(DocumentSection),
        ).where(
            DocumentSection.user_id == ctx.user_id, DocumentSection.namespace == ctx.namespace,
            self._allowRevisions(DocumentSection, requested),
        ))
        paths: dict[str, dict[str, tuple[str, bool]]] = defaultdict(dict)
        chapters: set[tuple[str, str]] = set()
        for identity, section, path, hasChunks, isChapter in rows:
            paths[identity][path] = section, hasChunks
            if isChapter:
                chapters.add((identity, path))
        # Group committed paths once, even when the caller names thousands of siblings.
        descendants: dict[tuple[str, str], set[str]] = defaultdict(set)
        for identity, sections in paths.items():
            for path, (section, hasChunks) in sections.items():
                if hasChunks:
                    parent = path.rpartition(" / ")[0]
                    while parent:
                        descendants[identity, parent].add(section)
                        parent = parent.rpartition(" / ")[0]
        # A title of the chapter tree is searched through the page rows it
        # stands for, as resolve_search_scope does for the other searches. Rows
        # that a running refinement stored are not searchable yet, so they must
        # not take the place of the page rows.
        titles: dict[TitleAddress, TitlePages] = await load_title_pages(
            database, namespace=ctx.namespace, with_descendants=True, addresses=[
                TitleAddress(target.document_id, target.job_result_id, target.section_path)
                for target in self.targets if target.section_path is not None
            ], visible_chunks=self.allowChunks(requested),
        )
        unrestricted: set[str] = {target.document_id for target in self.targets if target.section_path is None}
        allowed: set[str] = set()
        searched: list[ScopeTarget] = []
        for target in self.targets:
            if target.section_path is None:
                searched.append(target)
                continue
            path: str = target.section_path
            if path not in paths[target.document_id]:
                raise InvalidGrepScope(describeUnknownPath(target.document_id, path))
            title: TitlePages = titles[TitleAddress(target.document_id, target.job_result_id, path)]
            members: set[str] = set()
            for candidate in (title.section_path, *title.page_paths):
                entry = paths[target.document_id].get(candidate)
                if entry is not None and entry[1]:
                    members.add(entry[0])
            if title.with_descendants:
                members.update(descendants.get((target.document_id, title.section_path), ()))
            if not members and (title.unlocated or (target.document_id, path) not in chapters):
                raise InvalidGrepScope(title.unlocated or describeUnknownPath(target.document_id, path))
            searched.append(replace(
                target, section_path=title.section_path, with_descendants=title.with_descendants,
                page_paths=title.page_paths, note=title.note,
            ))
            if target.document_id not in unrestricted:
                allowed.update(members)
        # The targets as searched: hit hosts and the result's notes follow them.
        self.targets = searched
        return frozenset(allowed)

    async def checkAccess(self) -> None:
        """Repeat the access check of documents that an earlier transaction decided."""
        # Replacements can change the current revision without revoking access
        # to the captured one. Do not restart just because a publication won.
        if not self._documents:
            return
        ctx: ToolContext = self._ctx
        active: set[str] = set(await ctx.db.scalars(select(Document.document_id).where(
            self.allowDocuments(ctx, self._documents),
        )))
        if active != self._documents.keys():
            ctx.log_fields["access_changed"] = 1
            raise LexicalIndexError("Grep document access changed", isRetryable=True)

    def getSearchFilter(self) -> GrepFilter | None:
        """What the index can leave out. ``decideBuilds`` still checks every match.

        A search without its own scope is limited to the documents of the
        request, if one search can list them all.
        """
        if self._coversNamespace:
            return None
        if self.filter is not None:
            return self.filter
        documents: frozenset[str] | None = self._ctx.document_scope.include
        if documents is None or len(documents) > MAXIMUM_FILTER_VALUES:
            return None
        return GrepFilter(documentIds=documents - self._ctx.document_scope.exclude)

    async def requireBodies(self, documents: set[str]) -> None:
        """A retired host must not turn a visible asset into a free-standing asset."""
        ctx: ToolContext = self._ctx
        expected: int = sum(build.expectedCount for identity in documents for build in self._documents[identity].builds)
        count: int | None = await ctx.db.scalar(select(func.count()).select_from(DocumentChunk).where(
            DocumentChunk.user_id == ctx.user_id, DocumentChunk.namespace == ctx.namespace,
            DocumentChunk.term_search_text.is_not(None), self.allowChunks(documents),
        ))
        if count != expected:
            ctx.log_fields["missing_source"] = 1
            raise LexicalIndexError("Selected grep bodies were retired", isRetryable=True)

    async def _findScannedDocuments(self) -> set[str]:
        """Unfinished documents whose remaining page rows are all images without text.

        A document stays unfinished until its last chapter is refined, so most
        of a namespace can be. The page check leaves only the few that need a
        closer look. The shared reader decides their status.
        """
        ctx: ToolContext = self._ctx
        isUnfinished: ColumnElement[bool] = or_(*(
            func.lower(func.btrim(metadata["enrichment_status"].as_string(), _WHITESPACE)).in_(
                (STATUS_TEXT, STATUS_COARSE))
            for metadata in (JobResult.document_metadata, Job.job_metadata)
        ))
        pages = select(DocumentChunk.id).where(
            DocumentChunk.document_id == Document.document_id,
            DocumentChunk.job_result_id == Document.current_job_result_id, is_text_page_row(),
        )
        targets: list[str] | None = None if self.filter is None else [target.document_id for target in self.targets]
        rows: Result[tuple[str, str | None]] = await ctx.db.execute(
            select(Document.document_id, Document.current_job_result_id)
            .join(JobResult, JobResult.id == Document.current_job_result_id)
            .outerjoin(Job, Job.job_id == JobResult.job_id)
            .where(
                self.allowDocuments(ctx, targets), isUnfinished, pages.where(_hasScannedPage()).exists(),
                not_(pages.where(not_(_hasScannedPage())).exists()),
            )
        )
        revisions: dict[str, str] = {
            identity: revision for identity, revision in rows
            if revision is not None and ctx.document_scope.allows(identity)
            and CorpusRevisionContext.resolve_revision(identity, revision) == revision
        }
        status: dict[str, str] = await load_revision_enrichment_status(ctx.db, set(revisions.values()))
        return {identity for identity, revision in revisions.items() if status.get(revision) != STATUS_COMPLETE}

    async def loadPendingNote(self) -> str | None:
        if self._point is None:
            return None
        ctx: ToolContext = self._ctx
        scanned: set[str] = await self._findScannedDocuments()
        unknown: list[str] = sorted(scanned - self._documents.keys())
        if unknown:
            await self._decide(ctx.db, GrepBuildReceipt.documentId.in_(_selectIds(unknown)))
        # A document published after the search began is not part of this result.
        documents: set[str] = scanned & self._documents.keys()
        if not documents:
            return None
        await self.requireBodies(documents)
        awaiting: set[str] = set(await ctx.db.scalars(
            select(DocumentChunk.document_id)
            .join(Document, Document.document_id == DocumentChunk.document_id)
            .where(
                self.allowDocuments(ctx, documents), self.allowChunks(documents),
                DocumentChunk.user_id == ctx.user_id, DocumentChunk.namespace == ctx.namespace,
                is_text_page_row(),
            )
            .group_by(DocumentChunk.document_id)
            .having(func.bool_and(_hasScannedPage()))
        ))
        names: list[str] = [self.getName(identity) or identity for identity in sorted(awaiting)]
        return format_scanned_pages_pending_ocr_note(names) if names else None
