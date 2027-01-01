"""Per-round addresses, pick ids, and the episode evidence pool.

Results of one round become usable only when the next round begins: their
addresses become readable, and their pick ids open a pick phase.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Literal

from shared.services.retrieval.agent_explore.budget import EpisodeBudget
from shared.services.retrieval.agent_tools import Decision, ReadableAddresses, ToolResult
from shared.services.retrieval.hydration.evidence_compose import group_evidence_units
from shared.services.retrieval.hydration.row_utils import (
    coerce_page_nums,
    extract_page_nums,
    iter_connected_target_ids,
    normalize_chunk_type,
)
from shared.services.retrieval.settings import HOSTED_ASSET_CHUNK_TYPES


_BODY_CHUNK_TYPES = frozenset({"text", "page"})


@dataclass(frozen=True)
class ChunkPlace:
    """Where a chunk sits in its document, which outlives the chunk's own id."""

    section_path: str
    chunk_type: str
    scope_id: str
    page_nums: tuple[int, ...]

    @staticmethod
    def from_row(row: Mapping[str, Any]) -> ChunkPlace:
        metadata = row.get("chunk_metadata")
        return ChunkPlace(
            section_path=str(row.get("section_path") or "").strip(),
            chunk_type=normalize_chunk_type(row.get("chunk_type")),
            scope_id=str(metadata.get("scope_id") or "").strip()
            if isinstance(metadata, dict)
            else "",
            page_nums=tuple(coerce_page_nums(extract_page_nums(dict(row)))),
        )

    def has_same_kind(self, other: ChunkPlace) -> bool:
        """Refining turns page rows into text rows, so body types are one kind."""
        if self.chunk_type in _BODY_CHUNK_TYPES:
            return other.chunk_type in _BODY_CHUNK_TYPES
        return self.chunk_type == other.chunk_type

    def is_within(self, section_path: str) -> bool:
        if not section_path:
            return False
        return self.section_path == section_path or self.section_path.startswith(
            f"{section_path} / "
        )

    def shared_pages(self, other: ChunkPlace) -> tuple[int, ...]:
        return tuple(page for page in self.page_nums if page in other.page_nums)


@dataclass(frozen=True)
class TableSelection:
    revision: str
    row_count: int
    html: str = field(repr=False)


@dataclass(frozen=True)
class Candidate:
    handle: str
    kind: Literal["read", "outline", "table"]
    document_id: str
    source_file_name: str
    section_path: str | None = None
    chunk_type: str | None = None
    chunk_ids: tuple[str, ...] = ()
    summary: str = ""
    extra_sections: int = 0
    outline_lines: tuple[str, ...] = ()
    lit_pages_by_chunk: dict[str, tuple[int, ...]] = field(default_factory=dict)
    places: Mapping[str, ChunkPlace] = field(default_factory=dict)
    table: TableSelection | None = None


@dataclass
class PickOutcome:
    added: list[str] = field(default_factory=list)
    rejected: list[dict[str, str]] = field(default_factory=list)


class EvidencePool:
    def __init__(self) -> None:
        self.entries: list[Candidate] = []
        self.round_index = 0
        self.pick_phase = False
        self._read_calls = 0
        self._outline_calls = 0
        self._chunk_keys: set[tuple[str, str]] = set()
        self._seen_active: set[tuple[str, str]] = set()
        self._seen_staged: set[tuple[str, str]] = set()
        self._batch: dict[str, Candidate] = {}
        self._batch_staged: dict[str, Candidate] = {}
        self._batch_round = 0
        self._decided: dict[tuple[str, str], Decision] = {}
        self._table_calls = 0
        self._table_pick_failed = False
        self._lit_pages_by_chunk: dict[tuple[str, str], tuple[int, ...]] = {}
        self._lit_pages_by_path: dict[tuple[str, str], tuple[int, ...]] = {}

    def begin_round(self) -> None:
        self.round_index += 1
        self._seen_active |= self._seen_staged
        self._seen_staged = set()
        if self._batch_staged:
            self._batch.update(self._batch_staged)
            self._batch_staged = {}
            self._batch_round = self.round_index - 1
        self.pick_phase = bool(self._batch)

    def issue(self, tool_name: str, result: ToolResult) -> list[Candidate]:
        if result.error:
            return []
        self._collect_seen(result)
        if tool_name == "corpus.query_table":
            return self._issue_table(result)
        if tool_name == "corpus.recall":
            self._record_lit_pages(result)
            return []
        if tool_name == "corpus.read":
            return self._issue_read(result)
        if tool_name == "corpus.outline":
            return self._issue_outline(result)
        return []

    def apply_pick(self, handles: list[str]) -> PickOutcome:
        outcome = PickOutcome()
        seen: set[str] = set()
        for handle in handles:
            if handle in seen:
                continue
            seen.add(handle)
            candidate = self._batch.get(handle)
            if candidate is None:
                outcome.rejected.append({"handle": handle, "reason": "unknown id"})
                continue
            if candidate.kind == "read" and self._all_chunks_in_pool(candidate):
                outcome.rejected.append({"handle": handle, "reason": "already in pool"})
                continue
            self.entries.append(candidate)
            for chunk_id in candidate.chunk_ids:
                self._chunk_keys.add((candidate.document_id, chunk_id))
            outcome.added.append(handle)
        picked = set(outcome.added)
        if any(rejection["handle"].startswith("T") for rejection in outcome.rejected):
            self._table_pick_failed = True
        for candidate in self._batch.values():
            if candidate.kind != "read":
                continue
            picked_handle = candidate.handle if candidate.handle in picked else None
            for chunk_id in candidate.chunk_ids:
                self._decided[(candidate.document_id, chunk_id)] = Decision(
                    read_round=self._batch_round,
                    picked_handle=picked_handle,
                    handle=candidate.handle,
                )
        self._batch = {}
        self.pick_phase = False
        return outcome

    @property
    def table_selection_incomplete(self) -> bool:
        return self._table_pick_failed or any(
            item.table for batch in (self._batch, self._batch_staged) for item in batch.values()
        )

    def readable(self) -> ReadableAddresses:
        return frozenset(self._seen_active)

    def decided(self) -> Mapping[tuple[str, str], Decision]:
        return MappingProxyType(dict(self._decided))

    def lit_pages_by_chunk(self) -> Mapping[tuple[str, str], tuple[int, ...]]:
        return MappingProxyType(dict(self._lit_pages_by_chunk))

    def lit_pages_by_path(self) -> Mapping[tuple[str, str], tuple[int, ...]]:
        return MappingProxyType(dict(self._lit_pages_by_path))

    def render_candidates(self, candidates: list[Candidate]) -> str:
        if not candidates:
            return ""
        if len(candidates) == 1 and candidates[0].kind == "outline":
            return f"[pick id for this result: {candidates[0].handle} = this outline]"
        parts: list[str] = []
        for candidate in candidates:
            if candidate.table:
                parts.append(f"{candidate.handle} = {candidate.table.row_count} rows")
                continue
            label = candidate.section_path or candidate.handle
            parts.append(f"{candidate.handle} = {label}")
        return f"[pick ids for this result: {', '.join(parts)}]"

    def render_pool(self) -> str:
        if not self.entries:
            return "evidence pool: empty"
        lines = [f"evidence pool ({len(self.entries)}):"]
        for candidate in self.entries:
            if candidate.kind == "outline":
                lines.extend(candidate.outline_lines)
                continue
            path = candidate.section_path or ""
            kind = candidate.chunk_type or "text"
            lines.append(
                f"  [{candidate.handle}] {candidate.source_file_name} / {path} [{kind}]"
            )
            if candidate.summary:
                lines.append(f"    summary: {candidate.summary}")
        return "\n".join(lines)

    def chunk_refs(self) -> list[dict[str, str]]:
        return pool_chunk_refs(self.entries)

    def _all_chunks_in_pool(self, candidate: Candidate) -> bool:
        if not candidate.chunk_ids:
            return False
        return all(
            (candidate.document_id, chunk_id) in self._chunk_keys
            for chunk_id in candidate.chunk_ids
        )

    def _record_lit_pages(self, result: ToolResult) -> None:
        records = result.payload.get("lit_pages")
        if not isinstance(records, list):
            return
        for record in records:
            if not isinstance(record, dict):
                continue
            document_id = str(record.get("document_id") or "").strip()
            pages = coerce_page_nums(record.get("matched_page_nums"))
            if not document_id or not pages:
                continue
            chunk_id = str(record.get("chunk_id") or "").strip()
            section_path = str(record.get("section_path") or "").strip()
            self._store_lit_pages(
                document_id=document_id,
                section_path=section_path,
                pages_by_chunk={chunk_id: tuple(pages)} if chunk_id else {},
                path_pages=tuple(pages) if section_path else None,
            )

    def _store_lit_pages(
        self,
        *,
        document_id: str,
        section_path: str,
        pages_by_chunk: Mapping[str, tuple[int, ...]],
        path_pages: tuple[int, ...] | None = None,
    ) -> None:
        for chunk_id, pages in pages_by_chunk.items():
            if chunk_id and pages:
                self._lit_pages_by_chunk[(document_id, chunk_id)] = tuple(pages)
        if section_path:
            pages = path_pages
            if pages is None:
                merged: list[int] = []
                for chunk_pages in pages_by_chunk.values():
                    for page in chunk_pages:
                        if page not in merged:
                            merged.append(page)
                pages = tuple(merged)
            if pages:
                self._lit_pages_by_path[(document_id, section_path)] = pages

    def _issue_table(self, result: ToolResult) -> list[Candidate]:
        document_id = str(result.payload.get("document_id") or "").strip()
        chunk_id = str(result.payload.get("chunk_id") or "").strip()
        table_html = result.payload.get("table_html")
        rows = result.payload.get("rows")
        if not isinstance(rows, list) or not rows:
            return []
        if not document_id or not chunk_id or not result.source_revision:
            self._table_pick_failed = True
            return []
        if not isinstance(table_html, str) or not table_html.strip():
            self._table_pick_failed = True
            return []
        self._table_calls += 1
        candidate = Candidate(
            handle=f"T{self._table_calls}",
            kind="table",
            document_id=document_id,
            source_file_name=str(result.payload.get("source_file_name") or ""),
            section_path=result.payload.get("section_path"),
            chunk_type="table",
            chunk_ids=(chunk_id,),
            summary=f"{len(rows)} selected rows",
            table=TableSelection(result.source_revision, len(rows), table_html),
        )
        self._batch_staged[candidate.handle] = candidate
        return [candidate]

    def _collect_seen(self, result: ToolResult) -> None:
        for key in ("rows", "chunks"):
            rows = result.payload.get(key)
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict):
                    continue
                document_id = str(row.get("document_id") or "")
                if not document_id:
                    continue
                section_path = str(row.get("section_path") or "").strip()
                if section_path:
                    self._seen_staged.add((document_id, section_path))
                chunk_ids = [
                    row.get("chunk_id"),
                    *(row.get("mounted_chunk_ids") or []),
                    *iter_connected_target_ids(row),
                ]
                for chunk_id in chunk_ids:
                    if chunk_id:
                        self._seen_staged.add((document_id, str(chunk_id)))

    def _issue_read(self, result: ToolResult) -> list[Candidate]:
        self._read_calls += 1
        statuses = result.payload.get("refs")
        chunks = result.payload.get("chunks")
        if not isinstance(statuses, list):
            return []
        chunk_rows = chunks if isinstance(chunks, list) else []
        rows_by_id = {
            str(row.get("chunk_id") or ""): row
            for row in chunk_rows
            if isinstance(row, dict) and row.get("chunk_id")
        }
        issued: list[Candidate] = []
        for index, entry in enumerate(statuses, start=1):
            if not isinstance(entry, dict) or entry.get("status") != "ok":
                continue
            chunk_ids = tuple(
                str(item) for item in (entry.get("chunk_ids") or []) if str(item)
            )
            first = rows_by_id.get(chunk_ids[0]) if chunk_ids else None
            document_id = str(entry.get("document_id") or "")
            section_path = str(entry.get("section_path") or "").strip() or None
            if first and not section_path:
                section_path = str(first.get("section_path") or "").strip() or None
            chunk_type = normalize_chunk_type((first or {}).get("chunk_type"))
            summary = _read_summary(first, chunk_type)
            lit_pages_by_chunk = _lit_pages_from_rows(chunk_ids, rows_by_id)
            self._store_lit_pages(
                document_id=document_id,
                section_path=section_path or "",
                pages_by_chunk=lit_pages_by_chunk,
            )
            candidate = Candidate(
                handle=f"R{self._read_calls}.{index}",
                kind="read",
                document_id=document_id,
                source_file_name=str((first or {}).get("source_file_name") or ""),
                section_path=section_path,
                chunk_type=chunk_type or None,
                chunk_ids=chunk_ids,
                summary=summary,
                extra_sections=max(len(chunk_ids) - 1, 0),
                lit_pages_by_chunk=lit_pages_by_chunk,
                places={
                    chunk_id: ChunkPlace.from_row(rows_by_id[chunk_id])
                    for chunk_id in chunk_ids
                    if chunk_id in rows_by_id
                },
            )
            issued.append(candidate)
            self._batch_staged[candidate.handle] = candidate
        return issued

    def _issue_outline(self, result: ToolResult) -> list[Candidate]:
        self._outline_calls += 1
        rows = result.payload.get("rows")
        details = result.payload.get("details")
        if not isinstance(rows, list) or not rows:
            return []
        documents = details.get("documents") if isinstance(details, dict) else None
        names: Mapping[str, Any] = documents if isinstance(documents, dict) else {}
        handle = f"O{self._outline_calls}"
        first = rows[0] if isinstance(rows[0], dict) else {}
        document_id = str(first.get("document_id") or "")
        source_file_name = str(names.get(document_id) or first.get("title") or "")
        lines = _outline_title_tree(rows, names, handle=handle)
        candidate = Candidate(
            handle=handle,
            kind="outline",
            document_id=document_id,
            source_file_name=source_file_name,
            outline_lines=tuple(lines),
        )
        self._batch_staged[candidate.handle] = candidate
        return [candidate]


def render_budget(budget: EpisodeBudget) -> str:
    return f"budget: steps {budget.steps_used}/{budget.max_steps}"


def render_pick_outcome(outcome: PickOutcome) -> str:
    text = f"picked: {', '.join(outcome.added) or 'none'}"
    if outcome.rejected:
        rejected = ", ".join(
            f"{item['handle']} ({item['reason']})" for item in outcome.rejected
        )
        text += f"; rejected: {rejected}"
    return text


def render_trace_line(
    index: int,
    wire_name: str,
    args: dict[str, Any],
    status: str,
) -> str:
    encoded = json.dumps(args, ensure_ascii=False, default=str)
    return f"{index}. {wire_name} {encoded} -> {status}"


def pool_chunk_refs(entries: list[Candidate]) -> list[dict[str, str]]:
    refs: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for candidate in entries:
        if candidate.kind == "outline":
            continue
        for chunk_id in candidate.chunk_ids:
            key = (candidate.document_id, chunk_id)
            if candidate.table and key in seen:
                continue
            seen.add(key)
            refs.append({"document_id": candidate.document_id, "chunk_id": chunk_id})
    return refs


def attach_candidate_lit_pages(
    rows: list[dict[str, Any]],
    candidates: list[Candidate],
) -> None:
    pages_by_key: dict[tuple[str, str], list[int]] = {}
    for candidate in candidates:
        for chunk_id, pages in candidate.lit_pages_by_chunk.items():
            if pages:
                pages_by_key[(candidate.document_id, chunk_id)] = list(pages)
    for row in rows:
        key = (str(row.get("document_id") or ""), str(row.get("chunk_id") or ""))
        pages = pages_by_key.get(key)
        if pages:
            row["matched_page_nums"] = pages


def selected_table_html(
    entries: list[Candidate],
    resolved_rows: list[dict[str, Any]],
) -> dict[tuple[str, str], str] | None:
    """Bind picks to their authorized source revision, never a replacement chunk."""
    revisions = {
        (row["document_id"], row["chunk_id"]): row.get("job_result_id")
        for row in resolved_rows
        if row.get("chunk_type") == "table"
    }
    selections: dict[tuple[str, str], list[str]] = {}
    for entry in entries:
        if entry.table is None:
            continue
        key = (entry.document_id, entry.chunk_ids[0])
        if revisions.get(key) != entry.table.revision:
            return None
        selections.setdefault(key, []).append(entry.table.html)
    return {key: "\n".join(parts) for key, parts in selections.items()}


def bind_selected_table_rows(
    tables: Mapping[tuple[str, str], str],
    assembled_rows: list[dict[str, Any]],
) -> bool:
    """Verify the composed parts and project only the selected rows for standalone tables."""
    delivered: set[tuple[str, str]] = set()
    for row in assembled_rows:
        document_id = row["document_id"]
        for chunk_id in (row["chunk_id"], *iter_connected_target_ids(row)):
            key = (document_id, chunk_id)
            html = tables.get(key)
            if html and any(html in part.get("text", "") for part in row["composed"]):
                delivered.add(key)
                if chunk_id == row["chunk_id"]:
                    row["content"] = html
    return len(delivered) == len(tables)


def compose_pool_evidence(
    entries: list[Candidate],
    assembled_rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    rows_by_id = {
        (row["document_id"], row["chunk_id"]): row
        for row in assembled_rows
        if row.get("chunk_id")
    }
    units: list[dict[str, Any]] = []
    shown: set[tuple[str, str]] = set()
    for candidate in entries:
        if candidate.kind == "outline":
            text = "\n".join(candidate.outline_lines)
            if not text:
                continue
            units.append(
                {
                    "document_id": candidate.document_id,
                    "source_file_name": candidate.source_file_name,
                    "section_path": "",
                    "sort_order": None,
                    "parts": [{"type": "text", "text": text}],
                    "kind": "outline",
                }
            )
            continue
        keys = [(candidate.document_id, chunk_id) for chunk_id in candidate.chunk_ids]
        # Multiple selected queries share one composed table. Keep ordinary read overlap intact.
        if candidate.table and all(key in shown for key in keys):
            continue
        chunk_rows = sorted(
            (rows_by_id[key] for key in keys if key in rows_by_id),
            key=lambda row: row["sort_order"],
        )
        shown.update(keys)
        parts = [part for row in chunk_rows for part in row["composed"]]
        if not parts:
            continue
        units.append(
            {
                "document_id": candidate.document_id,
                "source_file_name": candidate.source_file_name,
                "section_path": candidate.section_path or "",
                "page_location": chunk_rows[0].get("page_location"),
                "sort_order": chunk_rows[0]["sort_order"],
                "parts": parts,
                "kind": "read",
            }
        )
    return group_evidence_units(units)


def pool_trace_records(entries: list[Candidate]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for candidate in entries:
        records.append(
            {
                "handle": candidate.handle,
                "kind": candidate.kind,
                "document_id": candidate.document_id,
                "section_path": candidate.section_path,
                "chunk_ids": list(candidate.chunk_ids),
            }
        )
    return records


def trace_status(result: ToolResult) -> str:
    if result.error:
        return f"failed: {result.error}"
    statuses = result.payload.get("refs")
    if isinstance(statuses, list):
        failures: list[str] = []
        for index, entry in enumerate(statuses, start=1):
            if isinstance(entry, dict) and entry.get("status") == "failed":
                reason = str(entry.get("reason") or "failed")
                failures.append(f"ref {index} failed: {reason}")
        if failures:
            return "partial: " + "; ".join(failures)
    return "ok"


def _lit_pages_from_rows(
    chunk_ids: tuple[str, ...],
    rows_by_id: Mapping[str, dict[str, Any]],
) -> dict[str, tuple[int, ...]]:
    pages_by_chunk: dict[str, tuple[int, ...]] = {}
    for chunk_id in chunk_ids:
        row = rows_by_id.get(chunk_id)
        if row is None:
            continue
        pages = coerce_page_nums(row.get("matched_page_nums"))
        if pages:
            pages_by_chunk[chunk_id] = tuple(pages)
    return pages_by_chunk


def _read_summary(row: dict[str, Any] | None, chunk_type: str) -> str:
    if not row:
        return ""
    if chunk_type in HOSTED_ASSET_CHUNK_TYPES:
        metadata = row.get("chunk_metadata") or {}
        if isinstance(metadata, dict):
            return str(metadata.get("summary") or "").strip()
        return ""
    return str(row.get("section_summary") or "").strip()


def _outline_title_tree(
    rows: list[Any], names: Mapping[str, Any], *, handle: str
) -> list[str]:
    lines: list[str] = []
    current_doc = ""
    first_doc = True
    for row in rows:
        if not isinstance(row, dict):
            continue
        document_id = str(row.get("document_id") or "")
        if document_id != current_doc:
            current_doc = document_id
            file_name = str(names.get(document_id) or row.get("title") or document_id)
            if first_doc:
                lines.append(f"  [{handle}] {file_name}")
                first_doc = False
            else:
                lines.append(f"  {file_name}")
        title = str(row.get("title") or "").strip()
        if title:
            depth = int(row.get("depth") or 0)
            lines.append(f"{'  ' * (depth + 1)}{title}")
    return lines
