"""Merge ordered grep hits and PostgreSQL exceptions before any section is counted."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
from time import perf_counter
from typing import TYPE_CHECKING

from sqlalchemy import case, func, select

from shared.models.database.document import Document, DocumentChunk, DocumentSection
from shared.services.retrieval.agent_tools.grep_predicate import buildGrepPredicate
from shared.services.retrieval.agent_tools.grep_scope import GrepScope
from shared.services.retrieval.agent_tools.match_slot import MatchSlot
from shared.services.retrieval.agent_tools.registry import ToolContext
from shared.services.retrieval.agent_tools.term_matching import DocumentMentions, SectionMentions, TermSections
from shared.services.retrieval.lexical.error import LexicalIndexError
from shared.services.retrieval.lexical.grepindex.hit import GrepHit

if TYPE_CHECKING:
    from shared.services.retrieval.lexical.grepindex.snapshot import GrepSnapshot

_BATCH_CHUNKS: int = 1_000
_BATCH_TEXT_BYTES: int = 4 * 1024 * 1024


async def _mergeRows(
    matches: AsyncIterator[GrepHit] | None, exceptions: AsyncIterator[GrepHit] | None,
) -> AsyncIterator[GrepHit]:
    """Both streams are complete in source order and must be disjoint."""
    match: GrepHit | None = await anext(matches, None) if matches is not None else None
    exception: GrepHit | None = await anext(exceptions, None) if exceptions is not None else None
    while match is not None or exception is not None:
        if match is not None and (exception is None or match.order < exception.order):
            if not match.terms or matches is None:
                raise LexicalIndexError("Missing grep match labels", isRetryable=True)
            yield match
            match = await anext(matches, None)
        else:
            if (exception is None or exceptions is None or exception.terms or
                    (match is not None and exception.order == match.order)):
                raise LexicalIndexError("Invalid grep exception membership", isRetryable=True)
            yield exception
            exception = await anext(exceptions, None)


async def _iterateBatches(rows: AsyncIterator[GrepHit], *, visible: bool = False) -> AsyncIterator[list[GrepHit]]:
    batch: list[GrepHit] = []
    batchBytes: int = 0
    async for hit in rows:
        size: int = hit.textBytes if visible or not hit.terms else 0
        if batch and (batchBytes + size > _BATCH_TEXT_BYTES or len(batch) >= _BATCH_CHUNKS):
            yield batch
            batch, batchBytes = [], 0
        batch.append(hit)
        batchBytes += size
    if batch:
        yield batch


@dataclass(frozen=True)
class GrepCandidates:
    ctx: ToolContext
    scope: GrepScope
    terms: tuple[str, ...]
    wholeWord: bool
    contextChars: int
    limit: int

    async def collectDocuments(self, snapshot: GrepSnapshot) -> list[tuple[str, list[str]]]:
        groups: dict[str, set[str]] = await snapshot.findDocuments(self.terms, wholeWord=self.wholeWord)
        if set(groups) != set(self.terms) or any(
            not documents.issubset(self.scope.revisions) for documents in groups.values()
        ):
            raise LexicalIndexError("Invalid grep document groups", isRetryable=True)
        if not self.wholeWord:
            mentions: DocumentMentions = DocumentMentions(list(self.terms), whole_word=False)
            async for batch in _iterateBatches(_mergeRows(None, snapshot.findExceptions())):
                await self._matchBatch(batch, documents=mentions)
            for term, documents in mentions.list_documents():
                groups[term].update(documents)
        return [(term, sorted(groups[term])) for term in self.terms]

    async def collectSections(self, snapshot: GrepSnapshot) -> list[TermSections]:
        sections: SectionMentions = SectionMentions(
            list(self.terms), whole_word=self.wholeWord, context_chars=self.contextChars, limit=self.limit,
        )
        rows: AsyncIterator[GrepHit] = _mergeRows(
            snapshot.findMatches(self.terms, wholeWord=self.wholeWord),
            None if self.wholeWord else snapshot.findExceptions(),
        )
        async for batch in _iterateBatches(rows):
            await self._matchBatch(batch, sections=sections)
        return sections.list_sections()

    async def _matchBatch(
        self, batch: list[GrepHit], *, documents: DocumentMentions | None = None,
        sections: SectionMentions | None = None,
    ) -> None:
        metrics: dict[str, int] = self.ctx.log_fields
        metrics["chunks"] += len(batch)
        flagged: list[GrepHit] = [hit for hit in batch if not hit.terms]
        paths: dict[str, str] = await self._loadPaths(batch) if sections is not None else {}
        started: float = perf_counter()

        async def load() -> dict[str, str]:
            if not flagged:
                return {}
            metrics["flagged_rows"] += len(flagged)
            metrics["flagged_bytes"] += sum(hit.textBytes for hit in flagged)
            return await self._loadTexts(flagged, verifyExceptions=True)

        def match(texts: dict[str, str]) -> None:
            for hit in batch:
                if not hit.terms and hit.rowId not in texts:
                    continue
                address: dict[str, object] = {
                    "document_id": hit.documentId, "chunk_id": hit.chunkId, "chunk_type": hit.chunkType,
                    "source_file_name": self.scope.names[hit.documentId],
                    "section_path": paths.get(hit.sectionId) if hit.sectionId is not None else None,
                    "_source": hit,
                }
                if documents is not None:
                    documents.add([(address, texts[hit.rowId])])
                elif sections is not None and hit.terms:
                    sections.addIndexed(address, hit.terms)
                elif sections is not None:
                    sections.add([(address, texts[hit.rowId])])

        await MatchSlot.run(load, match)
        if flagged:
            metrics["flagged_ms"] += round((perf_counter() - started) * 1000)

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
        await self.ctx.db.commit()
        for hit in batch:
            if hit.sectionId is not None and (
                hit.sectionId not in found or found[hit.sectionId][:2] != (hit.documentId, hit.revisionId)
            ):
                self.ctx.log_fields["missing_section"] = 1
                raise LexicalIndexError("Missing selected grep section", isRetryable=True)
        return {section: path for section, (_, _, path) in found.items()}

    async def _loadTexts(self, batch: list[GrepHit], *, verifyExceptions: bool) -> dict[str, str]:
        """Read only admitted row IDs. A rejected LIKE is distinct from a missing row."""
        chunk = DocumentChunk
        byId: dict[str, GrepHit] = {hit.rowId: hit for hit in batch}
        # All original terms are ORed. A different term can admit a row where
        # Python's case-insensitive regex and PostgreSQL lower() disagree.
        body = case(
            (buildGrepPredicate((term.lower() for term in self.terms), self.ctx.namespace),
             chunk.term_search_text), else_=None,
        ) if verifyExceptions else chunk.term_search_text
        rows = await self.ctx.db.execute(select(
            chunk.id, chunk.document_id, chunk.job_result_id, chunk.enrichment_attempt_id,
            chunk.chunk_id, chunk.chunk_type, chunk.section_id, chunk.sort_order,
            func.octet_length(chunk.term_search_text), body,
        ).join(Document, Document.document_id == chunk.document_id).where(
            chunk.id.in_(list(byId)), chunk.user_id == self.ctx.user_id, chunk.namespace == self.ctx.namespace,
            self.scope.allowDocuments(self.ctx, [hit.documentId for hit in batch]),
        ))
        # AsyncSession.execute buffers this bounded batch. Finish the read
        # before checking identities so cleanup never waits on the same pool.
        await self.ctx.db.commit()
        texts: dict[str, str] = {}
        for identity, document, revision, attempt, chunkId, kind, section, order, size, value in rows:
            hit: GrepHit = byId.pop(identity)
            if (document, revision, attempt, chunkId, kind, section, order, size) != (
                hit.documentId, hit.revisionId, self.scope.builds[hit.buildId].attemptId,
                hit.chunkId, hit.chunkType, hit.sectionId, hit.sortOrder, hit.textBytes,
            ):
                self.ctx.log_fields["source_changed"] = 1
                raise LexicalIndexError("Selected grep source changed", isRetryable=True)
            if value is not None:
                texts[identity] = value
                self.ctx.log_fields["text_bytes"] += size
        if byId:
            self.ctx.log_fields["missing_source"] = 1
            raise LexicalIndexError("Missing selected grep source", isRetryable=True)
        return texts

    async def hydrate(self, sections: list[TermSections]) -> None:
        """Only winners of the global budget need text. Flagged hits already have it."""
        selected: dict[str, list[tuple[str, dict[str, object]]]] = {}
        remaining: int = self.limit
        for group in sections:
            for address in group.shown[:remaining]:
                remaining -= 1
                if "snippet" not in address:
                    hit: GrepHit = address["_source"]
                    selected.setdefault(hit.rowId, []).append((group.term, address))

        async def iterateVisible() -> AsyncIterator[GrepHit]:
            for targets in selected.values():
                source: object = targets[0][1]["_source"]
                assert isinstance(source, GrepHit)
                yield source

        def verify(texts: dict[str, str]) -> None:
            for identity, text in texts.items():
                targets: list[tuple[str, dict[str, object]]] = selected[identity]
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

        async for batch in _iterateBatches(iterateVisible(), visible=True):
            async def load() -> dict[str, str]:
                return await self._loadTexts(batch, verifyExceptions=False)

            await MatchSlot.run(load, verify)
