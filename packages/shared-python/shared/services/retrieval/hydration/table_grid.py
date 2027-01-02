"""Load table HTML from storage and expand rowspan/colspan into a grid.

Used by explore-phase ``corpus.read``, grep/recall hit mounting,
``corpus.query_table``, and final evidence compose for table HTML.
"""

from __future__ import annotations

import html
from html.parser import HTMLParser
import math
import re
import sys
import tempfile
import time
from collections.abc import Iterator, Mapping
from concurrent.futures import Future
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import Any

from bs4 import BeautifulSoup, Tag
from loguru import logger

from shared.services.retrieval.publication_preparation_cache import (
    PublicationPreparationCache,
)
from shared.services.retrieval.settings import (
    CLASSIC_TABLE_EVIDENCE_CHAR_BUDGET,
    EVIDENCE_TEXT_CHAR_BUDGET,
    LARGE_TABLE_AXIS,
    QUERY_TABLE_NAME,
)
from shared.services.retrieval.hydration.artifact_origin import resolve_artifact_raw_prefix
from shared.services.storage.result_storage import get_result_storage
from shared.utils.text_utils import _get_retrieval_stopwords

_TABLE_HTML_RE = re.compile(r"<table(?:\s|>)", re.IGNORECASE)
_COMPOUND_TERM_RE = re.compile(r"[A-Za-z0-9]+(?:[-_./][A-Za-z0-9]+)+")
_ASCII_TOKEN_RE = re.compile(r"[a-z0-9]+")
_FORBIDDEN_SQL = re.compile(
    r"\b(insert|update|delete|drop|alter|create|attach|detach|"
    r"pragma|replace|vacuum|reindex|into)\b",
    re.IGNORECASE,
)


class TableDownloadError(RuntimeError):
    """Raised when stored table HTML exists but fails to download."""


_MAX_TABLES = 4
_MAX_TABLE_BYTES = 16 * 1024 * 1024
_Table = tuple[str, list[list[str]]]
_TableKey = tuple[str, ...]


def _table_key(row: Mapping[str, Any]) -> _TableKey | None:
    identity = tuple(str(row.get(field) or "") for field in ("document_id", "chunk_id", "job_result_id"))
    if not all(identity):
        return None
    content = str(row.get("content") or "")
    if looks_like_table_html(content):
        return (*identity, "inline", content)
    job_id = str(row.get("job_id") or "").strip()
    storage = get_result_storage()
    artifact = storage.normalize_artifact_ref(str(row.get("file_path") or content).strip())
    if not job_id or not artifact:
        return None
    try:
        prefix = resolve_artifact_raw_prefix(row, artifact, storage=storage)
    except ValueError:
        # Let the canonical loader report the invalid origin as a download error.
        return None
    return (*identity, job_id, artifact, prefix.get("raw_prefix", ""))


def _parse_table(row: Mapping[str, Any]) -> _Table:
    source = load_table_html(row)
    return source, html_to_grid(source) if source else []


class _ExploreTables:
    """Share only the read-only grid and HTML. SQL and authorization stay per call."""

    def __init__(self) -> None:
        self.lock = Lock()
        self.entries: dict[_TableKey, Future[_Table]] = {}
        self.retained_bytes = 0
        self.hits = 0
        self.loads = 0
        self.bypasses = 0
        self.load_seconds = 0.0
        self.closed = False

    def load(self, key: _TableKey, row: Mapping[str, Any]) -> _Table:
        owner: Future[_Table] | None = None
        with self.lock:
            pending = self.entries.get(key)
            if pending is not None:
                self.hits += 1
            elif self.closed or len(self.entries) >= _MAX_TABLES or self.retained_bytes >= _MAX_TABLE_BYTES:
                self.bypasses += 1
            else:
                owner = Future()
                self.entries[key] = owner
                self.loads += 1
        # Only the first worker loads a given table. Never wait while holding the lock.
        if pending is not None:
            return pending.result()
        if owner is None:
            return _parse_table(row)

        started = time.perf_counter()
        try:
            table = _parse_table(row)
            source, grid = table
            size = sys.getsizeof(source) + sys.getsizeof(grid)
            size += sum(sys.getsizeof(part) for part in key if part is not source)
            size += sum(sys.getsizeof(cells) + sum(map(sys.getsizeof, cells)) for cells in grid)
        except BaseException as exc:
            with self.lock:
                self.entries.pop(key, None)
            owner.set_exception(exc)
            raise
        with self.lock:
            self.load_seconds += time.perf_counter() - started
            if self.closed or not grid or self.retained_bytes + size > _MAX_TABLE_BYTES:
                self.entries.pop(key, None)
                self.bypasses += 1
            else:
                self.retained_bytes += size
        owner.set_result(table)
        return table


_EXPLORE_TABLES: ContextVar[_ExploreTables | None] = ContextVar("explore_tables", default=None)


@contextmanager
def reuse_explore_tables() -> Iterator[None]:
    """Scope table reuse to one agent episode, including its worker threads."""
    tables = _ExploreTables()
    token = _EXPLORE_TABLES.set(tables)
    try:
        yield
    finally:
        _EXPLORE_TABLES.reset(token)
        with tables.lock:
            tables.closed = True
            tables.entries.clear()
            if tables.loads:
                logger.info(
                    "retrieval agent_explore stage=tables loads={} hits={} bypasses={} "
                    "retained_bytes={} load_seconds={:.3f}",
                    tables.loads, tables.hits, tables.bypasses, tables.retained_bytes, tables.load_seconds,
                )


def load_explore_table(row: Mapping[str, Any]) -> _Table:
    tables = _EXPLORE_TABLES.get()
    if tables is not None and (key := _table_key(row)) is not None:
        return tables.load(key, row)
    return _parse_table(row)


def looks_like_table_html(text: str) -> bool:
    return bool(_TABLE_HTML_RE.search(str(text or "")))


def load_table_html(row: Mapping[str, Any]) -> str:
    """Return table HTML from inline content or the stored artifact file.

    Returns ``""`` when there is no artifact to load (nothing to fetch).
    Raises ``TableDownloadError`` when an artifact reference exists but the
    download itself fails (network/storage error) — callers decide how to
    surface that (a warning note, not a crash of the whole tool call).
    """
    content = str(row.get("content") or "").strip()
    if looks_like_table_html(content):
        return content
    job_id = str(row.get("job_id") or "").strip()
    artifact = str(row.get("file_path") or content or "").strip()
    storage = get_result_storage()
    normalized = storage.normalize_artifact_ref(artifact)
    if not job_id or not normalized:
        return ""
    try:
        # The download lands in a directory removed once the HTML is read.
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_path = storage.download_raw_to_temp(
                **resolve_artifact_raw_prefix(row, normalized, storage=storage),
                job_id=job_id,
                relative_path=normalized,
                suffix=".html",
                temp_dir=temp_dir,
            )
            return Path(temp_path).read_text(encoding="utf-8")
    except Exception as exc:
        raise TableDownloadError(
            f"job_id={job_id} path={normalized}: {exc}"
        ) from exc


def html_to_grid(table_html: str) -> list[list[str]]:
    soup = BeautifulSoup(str(table_html or ""), "html.parser")
    table = soup.find("table")
    if not isinstance(table, Tag):
        return []
    source_rows = table.find_all("tr")
    parsed: list[list[tuple[str, int, int]]] = []
    max_cols = 0
    for tr in source_rows:
        if not isinstance(tr, Tag):
            continue
        cells: list[tuple[str, int, int]] = []
        for td in tr.find_all(["td", "th"], recursive=False):
            if not isinstance(td, Tag):
                continue
            rowspan = _span(td.get("rowspan"))
            colspan = _span(td.get("colspan"))
            cells.append((td.get_text(strip=True), rowspan, colspan))
        max_cols = max(max_cols, sum(cell[2] for cell in cells))
        parsed.append(cells)
    extra = 0
    for row_idx, cells in enumerate(parsed):
        for _text, rowspan, _colspan in cells:
            extra = max(extra, row_idx + rowspan - len(parsed))
    row_count = len(parsed) + extra
    if row_count == 0 or max_cols == 0:
        return []
    grid = [[""] * max_cols for _ in range(row_count)]
    occupied = [[False] * max_cols for _ in range(row_count)]
    for row_idx, cells in enumerate(parsed):
        col_ptr = 0
        for text, rowspan, colspan in cells:
            while col_ptr < max_cols and occupied[row_idx][col_ptr]:
                col_ptr += 1
            if col_ptr >= max_cols:
                break
            for r in range(row_idx, min(row_idx + rowspan, row_count)):
                for c in range(col_ptr, min(col_ptr + colspan, max_cols)):
                    grid[r][c] = text
                    occupied[r][c] = True
            col_ptr += colspan
    while grid and not any(cell for cell in grid[-1]):
        grid.pop()
    return grid


def column_headers(grid: list[list[str]]) -> list[str]:
    return list(grid[0]) if grid else []


def row_headers(grid: list[list[str]]) -> list[str]:
    return [row[0] if row else "" for row in grid]


def is_large_grid(grid: list[list[str]]) -> bool:
    if not grid:
        return False
    return len(grid) >= LARGE_TABLE_AXIS or len(grid[0]) >= LARGE_TABLE_AXIS


def grid_to_html(grid: list[list[str]]) -> str:
    if not grid:
        return ""
    parts = ["<table>"]
    for row_idx, row in enumerate(grid):
        parts.append("<tr>")
        tag = "th" if row_idx == 0 else "td"
        for cell in row:
            parts.append(f"<{tag}>{html.escape(cell)}</{tag}>")
        parts.append("</tr>")
    parts.append("</table>")
    return "".join(parts)


def project_table_for_query(
    table_html: str,
    query: str,
    *,
    row: Mapping[str, Any] | None = None,
    char_budget: int = CLASSIC_TABLE_EVIDENCE_CHAR_BUDGET,
    max_rows: int = LARGE_TABLE_AXIS,
) -> str:
    """Return a bounded, query-relevant HTML excerpt for large tables in classic retrieval.

    Small tables (below ``LARGE_TABLE_AXIS`` on both axes and within ``char_budget``)
    are returned unchanged so existing small-table behavior is preserved. Large tables
    return complete matching rows with column headings and a visible coverage note
    naming the source chunk and how to retrieve additional rows.
    """
    text = str(table_html or "").strip()
    cleaned_query = str(query or "").strip()
    if not text or not cleaned_query:
        return text

    grid = _fast_html_to_grid(text)
    if not grid:
        return text
    if not is_large_grid(grid) and len(text) <= char_budget:
        return text

    metadata = (
        (row.get("chunk_metadata") or row.get("metadata"))
        if isinstance(row, Mapping)
        else None
    )
    headers, data_rows = _table_headers_and_rows(grid, metadata)
    total_rows = len(data_rows)
    if total_rows == 0:
        if len(text) <= char_budget:
            return text
        return _format_table_coverage_note(
            shown=0, matched=0, total=0, headers=headers, row=row
        )[:char_budget]

    ranked_indices = _rank_table_rows(data_rows, headers, cleaned_query)
    matched_count = len(ranked_indices)
    if matched_count == 0:
        note = _format_table_coverage_note(
            shown=0, matched=0, total=total_rows, headers=headers, row=row
        )
        return note[:char_budget]

    header_row_html = _render_row_html(headers, tag="th")
    wrapper_len = len("<table>") + len(header_row_html) + len("</table>") + 1
    selected_row_htmls: list[str] = []
    acc_rows_len = 0

    for row_idx in ranked_indices[:max_rows]:
        candidate_html = _render_row_html(data_rows[row_idx], tag="td")
        candidate_note = _format_table_coverage_note(
            shown=len(selected_row_htmls) + 1,
            matched=matched_count,
            total=total_rows,
            headers=headers,
            row=row,
        )
        if wrapper_len + acc_rows_len + len(candidate_html) + len(candidate_note) <= char_budget:
            selected_row_htmls.append(candidate_html)
            acc_rows_len += len(candidate_html)
            continue
        if selected_row_htmls:
            break
        fitted_html = _fit_single_row_html(
            data_rows[row_idx],
            cleaned_query,
            max_chars=max(0, char_budget - wrapper_len - len(candidate_note)),
        )
        selected_row_htmls.append(fitted_html)
        break

    final_note = _format_table_coverage_note(
        shown=len(selected_row_htmls),
        matched=matched_count,
        total=total_rows,
        headers=headers,
        row=row,
    )
    excerpt = f"<table>{header_row_html}{''.join(selected_row_htmls)}</table>\n{final_note}"
    return excerpt


class _SimpleTableParser(HTMLParser):
    """Streaming table parser for span-free tables without BeautifulSoup DOM overhead."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.table_depth = 0
        self.done = False
        self.aborted = False
        self.in_row = False
        self.in_cell = False
        self.rows: list[list[str]] = []
        self._current_row: list[str] = []
        self._current_cell: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.done or self.aborted:
            return
        lower = tag.lower()
        if lower == "table":
            self.table_depth += 1
            if self.table_depth > 1:
                self.aborted = True
            return
        if self.table_depth != 1:
            return
        if lower == "tr":
            self.in_row = True
            self._current_row = []
        elif lower in ("td", "th") and self.in_row:
            for attr_name, attr_val in attrs:
                if attr_name.lower() in ("rowspan", "colspan") and _span(attr_val) > 1:
                    self.aborted = True
                    return
            self.in_cell = True
            self._current_cell = []

    def handle_endtag(self, tag: str) -> None:
        if self.done or self.aborted:
            return
        lower = tag.lower()
        if lower in ("td", "th") and self.in_cell:
            self._current_row.append("".join(self._current_cell).strip())
            self._current_cell = []
            self.in_cell = False
        elif lower == "tr" and self.in_row:
            if self.in_cell:
                self._current_row.append("".join(self._current_cell).strip())
                self._current_cell = []
                self.in_cell = False
            self.rows.append(self._current_row)
            self._current_row = []
            self.in_row = False
        elif lower == "table" and self.table_depth > 0:
            self.table_depth -= 1
            if self.table_depth == 0:
                self.done = True

    def handle_data(self, data: str) -> None:
        if self.in_cell and not self.aborted and not self.done:
            self._current_cell.append(data)


def _fast_html_to_grid(table_html: str) -> list[list[str]]:
    parser = _SimpleTableParser()
    parser.feed(table_html)
    parser.close()
    if parser.aborted or not parser.rows:
        return html_to_grid(table_html)
    max_cols = max((len(r) for r in parser.rows), default=0)
    if max_cols == 0:
        return []
    grid = [r + [""] * (max_cols - len(r)) for r in parser.rows]
    while grid and not any(cell for cell in grid[-1]):
        grid.pop()
    return grid


def _table_headers_and_rows(
    grid: list[list[str]],
    metadata: object,
) -> tuple[list[str], list[list[str]]]:
    col_count = len(grid[0]) if grid else 0
    spec = table_header_metadata(metadata)
    if spec is not None:
        if spec.header_row_count == 0:
            headers = [f"col_{index}" for index in range(col_count)]
            data_rows = grid
        else:
            headers = (
                list(spec.column_headers)
                if len(spec.column_headers) == col_count
                else list(grid[0])
            )
            data_rows = grid[spec.header_row_count :]
    else:
        headers = list(grid[0])
        data_rows = grid[1:]
    normalized_rows = [
        list(data_row) + [""] * max(0, col_count - len(data_row))
        for data_row in data_rows
    ]
    return headers, normalized_rows


def _render_row_html(cells: list[str], *, tag: str) -> str:
    return "<tr>" + "".join(f"<{tag}>{html.escape(cell)}</{tag}>" for cell in cells) + "</tr>"


def _extract_table_query_terms(
    query: str,
) -> list[tuple[str, bool, re.Pattern[str] | None]]:
    zh_stopwords, en_stopwords = _get_retrieval_stopwords()
    stopwords = zh_stopwords | en_stopwords
    seen: set[tuple[str, bool]] = set()
    terms: list[tuple[str, bool, re.Pattern[str] | None]] = []

    for match in _COMPOUND_TERM_RE.finditer(query):
        compound = match.group(0).lower()
        key = (compound, True)
        if key not in seen:
            seen.add(key)
            pattern = re.compile(rf"(?<![a-z0-9]){re.escape(compound)}(?![a-z0-9])")
            terms.append((compound, True, pattern))

    raw_tokens = PublicationPreparationCache.tokenize(query, dedupe=True)
    filtered = [tok for tok in raw_tokens if tok not in stopwords]
    active_tokens = filtered or raw_tokens
    for token in active_tokens:
        norm = token.lower() if token.isascii() else token
        key = (norm, False)
        if norm and key not in seen:
            seen.add(key)
            terms.append((norm, False, None))
    return terms


def _rank_table_rows(
    data_rows: list[list[str]],
    headers: list[str],
    query: str,
) -> list[int]:
    terms = _extract_table_query_terms(query)
    if not terms or not data_rows:
        return []

    total_rows = len(data_rows)
    row_lowers = [" ".join(cell for cell in data_row if cell).lower() for data_row in data_rows]
    row_ascii_tokens = [set(_ASCII_TOKEN_RE.findall(text)) for text in row_lowers]

    header_text = " ".join(headers).lower()
    header_terms = set(_ASCII_TOKEN_RE.findall(header_text))
    for header in headers:
        stripped = header.strip().lower()
        if stripped:
            header_terms.add(stripped)

    term_matches: list[tuple[str, bool, list[int]]] = []
    for term, is_compound, pattern in terms:
        if is_compound and pattern is not None:
            matched = [idx for idx, text in enumerate(row_lowers) if pattern.search(text)]
        elif term.isascii():
            matched = [idx for idx, tokens in enumerate(row_ascii_tokens) if term in tokens]
        else:
            matched = [idx for idx, text in enumerate(row_lowers) if term in text]
        if matched:
            term_matches.append((term, is_compound, matched))

    if not term_matches:
        return []

    selective_limit = max(1, total_rows // 2)
    preferred = [
        item
        for item in term_matches
        if len(item[2]) <= selective_limit and (item[1] or item[0] not in header_terms)
    ]
    if not preferred:
        preferred = [item for item in term_matches if len(item[2]) <= selective_limit]
    active = preferred or term_matches

    scores: dict[int, float] = {}
    for _term, is_compound, matched in active:
        idf = math.log((total_rows + 1.0) / (len(matched) + 1.0)) + 1.0
        weight = 2.0 * idf if is_compound else idf
        for idx in matched:
            scores[idx] = scores.get(idx, 0.0) + weight

    if not scores:
        return []

    top_score = max(scores.values())
    min_score = top_score * 0.5
    kept = [idx for idx, score in scores.items() if score >= min_score]
    kept.sort(key=lambda idx: (-scores[idx], idx))
    return kept


def _fit_single_row_html(
    cells: list[str],
    query: str,
    *,
    max_chars: int,
) -> str:
    full = _render_row_html(cells, tag="td")
    if len(full) <= max_chars or not cells:
        return full

    terms = [term for term, _is_compound, _pattern in _extract_table_query_terms(query)]
    overhead = len("<tr></tr>") + len(cells) * len("<td></td>")
    available = max(0, max_chars - overhead)
    per_cell = max(16, available // max(1, len(cells)))
    trimmed: list[str] = []
    for cell in cells:
        if len(html.escape(cell)) <= per_cell:
            trimmed.append(cell)
            continue
        cell_lower = cell.lower()
        match_pos = -1
        for term in terms:
            pos = cell_lower.find(term)
            if pos >= 0:
                match_pos = pos
                break
        if match_pos > per_cell // 2:
            start = max(0, match_pos - per_cell // 4)
            snippet = "..." + cell[start : start + max(8, per_cell - 6)] + "..."
        else:
            snippet = cell[: max(8, per_cell - 3)] + "..."
        while len(html.escape(snippet)) > per_cell and len(snippet) > 4:
            snippet = snippet[: max(1, len(snippet) * 3 // 4)] + "..."
        trimmed.append(snippet)
    return _render_row_html(trimmed, tag="td")


def _format_table_coverage_note(
    *,
    shown: int,
    matched: int,
    total: int,
    headers: list[str],
    row: Mapping[str, Any] | None,
) -> str:
    col_summary = ", ".join(header for header in headers if header) or "(none)"
    if len(col_summary) > 240:
        col_summary = col_summary[:237] + "..."
    source_parts: list[str] = []
    if isinstance(row, Mapping):
        doc_id = str(row.get("document_id") or "").strip()
        chunk_id = str(row.get("chunk_id") or "").strip()
        if doc_id:
            source_parts.append(f"document_id={doc_id}")
        if chunk_id:
            source_parts.append(f"chunk_id={chunk_id}")
    source_clause = f"Source: {' '.join(source_parts)}. " if source_parts else ""
    if matched == 0:
        return (
            f"[Table excerpt: 0 of {total} rows matched query (partial coverage). "
            f"Columns: {col_summary}. {source_clause}"
            "Narrow the query using terms from these columns or rerun with "
            "use_agentic=true to inspect the table.]"
        )
    if shown < matched:
        return (
            f"[Table excerpt: showing {shown} of {matched} matching rows "
            f"({total} total rows, partial coverage). Columns: {col_summary}. "
            f"{source_clause}Narrow the query by column values or rerun with "
            "use_agentic=true to retrieve remaining rows.]"
        )
    return (
        f"[Table excerpt: showing {shown} of {matched} matching rows "
        f"({total} total rows). Columns: {col_summary}. "
        f"{source_clause}Rerun with use_agentic=true to inspect additional rows.]"
    )


def render_explore_table(
    row: Mapping[str, Any],
    *,
    char_budget: int = EVIDENCE_TEXT_CHAR_BUDGET,
) -> str:
    chunk_id = str(row.get("chunk_id") or "")
    try:
        table_html, grid = load_explore_table(row)
    except TableDownloadError as exc:
        logger.warning(f"table download failed for chunk_id={chunk_id}: {exc}")
        return f"[table unavailable: chunk_id={chunk_id} — download failed]"
    if not table_html:
        return ""
    if not grid:
        return table_html if looks_like_table_html(table_html) else ""
    too_large = is_large_grid(grid) or len(table_html) > char_budget
    if not too_large:
        return table_html
    document_id = str(row.get("document_id") or "")
    spec = table_header_metadata(row.get("chunk_metadata") or row.get("metadata"))
    preview_columns, preview_rows = _explore_header_preview(grid, spec)
    lines = [
        (
            f"This table is too large ({len(grid)} rows × {len(grid[0])} cols). "
            "Read does not return the full table. Use corpus.query_table with "
            f"document_id={document_id} chunk_id={chunk_id} and a SELECT."
        ),
        f"Column headers: {_join_headers(preview_columns)}",
        f"Row headers: {_join_headers(preview_rows)}",
        f"SQL table name: {QUERY_TABLE_NAME}",
    ]
    return "\n".join(line for line in lines if line)


def normalize_select_sql(sql: str) -> str | None:
    text = str(sql or "").strip().rstrip(";")
    if not text or ";" in text:
        return None
    if not re.match(r"^select\b", text, flags=re.IGNORECASE):
        return None
    if _FORBIDDEN_SQL.search(text):
        return None
    if not re.search(r"\blimit\b", text, flags=re.IGNORECASE):
        text = f"{text} LIMIT {LARGE_TABLE_AXIS}"
    return text


@dataclass(frozen=True)
class TableHeaderMetadata:
    header_row_count: int
    row_header_col_count: int
    column_headers: tuple[str, ...]


def table_header_metadata(metadata: object) -> TableHeaderMetadata | None:
    if not isinstance(metadata, Mapping):
        return None
    header_row_count = metadata.get("header_row_count")
    row_header_col_count = metadata.get("row_header_col_count")
    column_headers_value = metadata.get("column_headers")
    if type(header_row_count) is not int or header_row_count < 0:
        return None
    if type(row_header_col_count) is not int or row_header_col_count < 0:
        return None
    if not isinstance(column_headers_value, list):
        return None
    names: list[str] = []
    for name in column_headers_value:
        if not isinstance(name, str):
            return None
        names.append(name)
    return TableHeaderMetadata(
        header_row_count=header_row_count,
        row_header_col_count=row_header_col_count,
        column_headers=tuple(names),
    )


def sql_columns(
    grid: list[list[str]],
    metadata: Mapping[str, Any] | None = None,
) -> list[str]:
    spec = table_header_metadata(metadata)
    if spec is None:
        return _sql_columns_from_first_row(grid)
    if spec.header_row_count == 0:
        width = len(grid[0]) if grid else 0
        return [f"col_{index}" for index in range(width)]
    value_headers = list(spec.column_headers[spec.row_header_col_count :])
    used = {"row_header"}
    columns = ["row_header"]
    for index, header in enumerate(value_headers, start=1):
        columns.append(_sql_ident(header, used, fallback=f"col_{index}"))
    return columns


def grid_sql_rows(
    grid: list[list[str]],
    metadata: Mapping[str, Any] | None = None,
) -> list[list[str]]:
    spec = table_header_metadata(metadata)
    if spec is None:
        return _grid_sql_rows_from_first_row(grid)
    data_rows = grid[spec.header_row_count :]
    if spec.header_row_count == 0:
        return [list(row) for row in data_rows]
    row_header_col_count = spec.row_header_col_count
    rows: list[list[str]] = []
    for row in data_rows:
        if row_header_col_count <= 0:
            row_header = ""
            values = list(row)
        else:
            row_header = " ".join(
                part for part in row[:row_header_col_count] if part
            )
            values = list(row[row_header_col_count:])
        rows.append([row_header, *values])
    return rows


def _sql_columns_from_first_row(grid: list[list[str]]) -> list[str]:
    if not grid:
        return ["row_header"]
    headers = column_headers(grid)
    used = {"row_header"}
    columns = ["row_header"]
    rest = headers[1:] if len(headers) > 1 else []
    if not rest and len(grid[0]) > 1:
        rest = [f"col_{index}" for index in range(1, len(grid[0]))]
    for index, header in enumerate(rest, start=1):
        columns.append(_sql_ident(header, used, fallback=f"col_{index}"))
    return columns


def _grid_sql_rows_from_first_row(grid: list[list[str]]) -> list[list[str]]:
    if len(grid) <= 1:
        return []
    col_count = len(grid[0])
    rows: list[list[str]] = []
    for row in grid[1:]:
        padded = list(row) + [""] * (col_count - len(row))
        values = [padded[0]]
        values.extend(padded[1:] if col_count > 1 else [])
        rows.append(values)
    return rows


def _explore_header_preview(
    grid: list[list[str]],
    spec: TableHeaderMetadata | None,
) -> tuple[list[str], list[str]]:
    if spec is None:
        return column_headers(grid), row_headers(grid)
    if spec.header_row_count == 0:
        width = len(grid[0]) if grid else 0
        return [f"col_{index}" for index in range(width)], []
    value_headers = list(spec.column_headers[spec.row_header_col_count :])
    data_rows = grid[spec.header_row_count :]
    if spec.row_header_col_count <= 0:
        return value_headers, []
    preview_rows = [
        " ".join(part for part in row[: spec.row_header_col_count] if part)
        for row in data_rows
    ]
    return value_headers, preview_rows


def _join_headers(values: list[str]) -> str:
    return " | ".join(value for value in values if value) or "(none)"


def _span(value: object) -> int:
    try:
        parsed = int(str(value or 1))
    except (TypeError, ValueError):
        return 1
    return parsed if parsed > 0 else 1


def _sql_ident(name: str, used: set[str], *, fallback: str) -> str:
    base = re.sub(r"[^\w]", "_", str(name or "").strip()).strip("_") or fallback
    if base[0].isdigit():
        base = f"c_{base}"
    candidate = base
    suffix = 2
    while candidate.lower() in used:
        candidate = f"{base}_{suffix}"
        suffix += 1
    used.add(candidate.lower())
    return candidate
