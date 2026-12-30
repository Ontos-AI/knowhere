"""Check ordered OpenSearch matches and load only the visible snippet sources.

Every method that queries runs in the caller's ``open_postgresql_snapshot``.
"""

from __future__ import annotations

from sqlalchemy import func, select

from shared.models.database.document import Document, DocumentChunk, DocumentSection
from shared.services.retrieval.agent_tools.grep_scope import GrepScope
from shared.services.retrieval.agent_tools.match_slot import MatchSlot
from shared.services.retrieval.agent_tools.registry import ToolContext
from shared.services.retrieval.agent_tools.snippet import build_snippet
from shared.services.retrieval.agent_tools.term_matching import SectionMentions, TermSections, allocateSections
from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepindex.hit import GrepHit
from shared.services.retrieval.lexical.grepindex.literal import GrepLiteral
from shared.services.retrieval.lexical.grepselection import SelectedGrepBuild

# The matches that one transaction checks, and the text that one batch holds in memory.
MAXIMUM_BATCH_CHUNKS: int = 1_000
_BATCH_TEXT_BYTES: int = 4 * 1024 * 1024


class GrepCandidates:
    """The matches of one search attempt, added in source order."""

    def __init__(self, ctx: ToolContext, scope: GrepScope, terms: tuple[str, ...], wholeWord: bool,
                 contextChars: int, limit: int) -> None:
        self.ctx: ToolContext = ctx
        self.scope: GrepScope = scope
        self.terms: tuple[str, ...] = terms
        self.wholeWord: bool = wholeWord
        self.contextChars: int = contextChars
        self.limit: int = limit
        self._sections: SectionMentions = SectionMentions(
            list(terms), whole_word=wholeWord, context_chars=contextChars, limit=limit,
        )
        # Per visible row, the terms and addresses that need a snippet from its text.
        self._selected: dict[str, list[tuple[str, dict[str, object]]]] = {}

    async def listDocuments(self, matched: dict[str, set[str]]) -> list[tuple[str, list[str]]]:
        """Per term, the documents of its committed builds."""
        found: set[str] = set().union(*matched.values())
        await self.scope.decideBuilds(found)
        documents: dict[str, str] = {
            build.buildId: build.documentId for build in map(self.scope.getBuild, found) if build is not None
        }
        self.ctx.log_fields["ignored_builds"] = len(found) - len(documents)
        return [
            (term, sorted({documents[identity] for identity in matched[term] if identity in documents}))
            for term in self.terms
        ]

    async def _selectCommitted(self, batch: list[GrepHit]) -> list[GrepHit]:
        await self.scope.decideBuilds({hit.buildId for hit in batch})
        committed: list[GrepHit] = []
        for hit in batch:
            build: SelectedGrepBuild | None = self.scope.getBuild(hit.buildId)
            if build is None:
                continue
            if ((hit.documentId, hit.revisionId) != (build.documentId, build.revisionId)
                    or hit.binding != self.scope.getBinding(build)):
                raise LexicalIndexError("Grep hit differs from its committed build", isRetryable=True)
            committed.append(hit)
        self.ctx.log_fields["ignored_chunks"] = (
            self.ctx.log_fields.get("ignored_chunks", 0) + len(batch) - len(committed)
        )
        return committed

    async def add(self, matched: list[GrepHit]) -> None:
        batch: list[GrepHit] = await self._selectCommitted(matched)
        self.ctx.log_fields["chunks"] += len(batch)
        paths: dict[str, str] = await self._loadPaths(batch)
        for hit in batch:
            self._sections.addIndexed({
                "document_id": hit.documentId, "chunk_id": hit.chunkId, "chunk_type": hit.chunkType,
                "source_file_name": self.scope.getName(hit.documentId),
                "section_path": paths[hit.sectionId] if hit.sectionId is not None else None,
                "_source": hit,
            }, hit.terms)

    def listSections(self) -> list[TermSections]:
        return self._sections.list_sections()

    async def _loadPaths(self, batch: list[GrepHit]) -> dict[str, str]:
        sectionIds: set[str] = {hit.sectionId for hit in batch if hit.sectionId is not None}
        if not sectionIds:
            return {}
        rows = await self.ctx.db.execute(select(
            DocumentSection.section_id, DocumentSection.section_path,
            DocumentSection.document_id, DocumentSection.job_result_id,
        ).where(
            DocumentSection.section_id.in_(sectionIds),
            DocumentSection.user_id == self.ctx.user_id, DocumentSection.namespace == self.ctx.namespace,
        ))
        found: dict[str, tuple[str, str, str]] = {
            section: (document, revision, path) for section, path, document, revision in rows
        }
        for hit in batch:
            if hit.sectionId is not None and (
                hit.sectionId not in found or found[hit.sectionId][:2] != (hit.documentId, hit.revisionId)
            ):
                self.ctx.log_fields["missing_section"] = 1
                raise LexicalIndexError("Missing selected grep section", isRetryable=True)
        return {section: path for section, (_, _, path) in found.items()}

    async def loadTexts(self, batch: list[GrepHit]) -> dict[str, str]:
        """Read only the selected IDs and validate their publication identities."""
        chunk = DocumentChunk
        byId: dict[str, GrepHit] = {hit.rowId: hit for hit in batch}
        rows = await self.ctx.db.execute(select(
            chunk.id, chunk.document_id, chunk.job_result_id, chunk.enrichment_attempt_id,
            chunk.chunk_id, chunk.chunk_type, chunk.section_id, chunk.sort_order,
            func.octet_length(chunk.term_search_text), chunk.term_search_text,
        ).join(Document, Document.document_id == chunk.document_id).where(
            chunk.id.in_(list(byId)), chunk.user_id == self.ctx.user_id, chunk.namespace == self.ctx.namespace,
            self.scope.allowDocuments(self.ctx, [hit.documentId for hit in batch]),
        ))
        texts: dict[str, str] = {}
        for identity, document, revision, attempt, chunkId, kind, section, order, size, value in rows:
            hit: GrepHit = byId.pop(identity)
            build: SelectedGrepBuild | None = self.scope.getBuild(hit.buildId)
            if build is None or value is None or (document, revision, attempt, chunkId, kind, section, order, size) != (
                hit.documentId, hit.revisionId, build.attemptId,
                hit.chunkId, hit.chunkType, hit.sectionId, hit.sortOrder, hit.textBytes,
            ):
                self.ctx.log_fields["source_changed"] = 1
                raise LexicalIndexError("Selected grep source changed", isRetryable=True)
            texts[identity] = value
            self.ctx.log_fields["text_bytes"] += size
        if byId:
            self.ctx.log_fields["missing_source"] = 1
            raise LexicalIndexError("Missing selected grep source", isRetryable=True)
        return texts

    def batchVisible(self, sections: list[TermSections]) -> list[list[GrepHit]]:
        """Only winners of the global display budget need text. A text above the size limit is a batch by itself."""
        batches: list[list[GrepHit]] = []
        batchBytes: int = 0
        for group, visible in allocateSections(sections, self.limit):
            for address in visible:
                hit: GrepHit = address["_source"]
                if hit.rowId not in self._selected:
                    if not batches or batchBytes + hit.textBytes > _BATCH_TEXT_BYTES:
                        batches.append([])
                        batchBytes = 0
                    batches[-1].append(hit)
                    batchBytes += hit.textBytes
                self._selected.setdefault(hit.rowId, []).append((group.term, address))
        return batches

    async def addSnippets(self, texts: dict[str, str]) -> None:
        """Locate the matches in the loaded texts. Uses no database connection."""
        def verify(texts: dict[str, str]) -> None:
            for identity, text in texts.items():
                targets: list[tuple[str, dict[str, object]]] = self._selected[identity]
                if not self.wholeWord:
                    normalized: str = GrepLiteral.normalize(text)
                    for term, address in targets:
                        span: tuple[int, int] | None = GrepLiteral.locate(text, normalized, term)
                        if span is None:
                            self.ctx.log_fields["missing_span"] = 1
                            raise LexicalIndexError("Selected grep span is missing", isRetryable=True)
                        address["snippet"] = build_snippet(text, span, hit_context=self.contextChars)
                    continue
                # The section matcher finds boundaries in the original text
                # before lowercasing. Its character offsets drive build_snippet.
                matcher: SectionMentions = SectionMentions(
                    [term for term, _ in targets], whole_word=self.wholeWord,
                    context_chars=self.contextChars, limit=1,
                )
                matcher.add([(targets[0][1], text)])
                matched: list[TermSections] = matcher.list_sections()
                if len(matched) != len(targets):
                    self.ctx.log_fields["missing_span"] = 1
                    raise LexicalIndexError("Selected grep span is missing", isRetryable=True)
                snippets: dict[str, str] = {group.term: group.shown[0]["snippet"] for group in matched}
                for term, address in targets:
                    address["snippet"] = snippets[term]

        async def getTexts() -> dict[str, str]:
            return texts

        if texts:
            await MatchSlot.run(getTexts, verify)
