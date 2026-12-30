from __future__ import annotations


from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import pandas as pd

from app.services.document_parser.tables.dataframe_helpers import process_dup_paths_df
from app.services.document_parser.formats.markdown.deferred_task import (
    MarkdownDeferredSummaryTask,
    TextDeferredSummaryTask,
)
from app.services.document_parser.support.parser_rows import (
    COL_ENTITIES,
    COL_SUMMARY,
    ParsedRow,
    ParsedRowsBuilder,
)
from app.services.document_parser.support.path_helpers import (
    needs_title_row,
)
from shared.services.chunks.path_segments import escape_path_segment

ParserRowValues = list[str | int]

RowUpdater = Callable[
    [list[ParserRowValues], list[str], str, dict[str, Any], str, str, int, bool],
    list[ParserRowValues],
]


@dataclass
class MarkdownParseState:
    relative_root: str
    split_char: str
    llm_parameters: dict[str, Any]
    timestamp: str
    row_updater: RowUpdater
    rows: list[ParserRowValues] = field(default_factory=list)
    content_items: list[str] = field(default_factory=list)
    path_stack: list[tuple[str, int]] = field(default_factory=list)
    error_line_numbers: list[int] = field(default_factory=list)
    table_lines: list[str] = field(default_factory=list)

    base_level: int | None = None
    path: str = ""
    path_counter: dict[str, int] = field(default_factory=dict)
    deferred_llm_tasks: list[MarkdownDeferredSummaryTask] = field(default_factory=list)
    seen_images: dict[str, dict[str, str]] = field(default_factory=dict)
    image_count: int = 1
    table_count: int = 1

    def __post_init__(self) -> None:
        if not self.path:
            self.path = self.relative_root

    def record_page_marker(self, line: str) -> bool:
        """Detect and skip HTML comment lines (page markers, slide markers).

        Page number tracking has been removed; PAGE MEMORY will provide
        accurate page numbers in a future release.
        """
        if "<!--" not in line or "-->" not in line:
            return False
        if "page" not in line and "Slide number" not in line:
            return False
        return True

    def close_section(self, next_path: str = "") -> None:
        """Write the current section before the title at ``next_path``, or at the end of the document."""
        if self.content_items or needs_title_row(
            self.path, root_path=self.relative_root, next_path=next_path
        ):
            self.flush_current_content()

    def flush_current_content(self) -> None:
        self.rows = self.row_updater(
            self.rows,
            self.content_items,
            self.path,
            self.llm_parameters,
            self.timestamp,
            "",
            1500,
            True,
        )
        self.content_items = []

    def enter_heading(self, heading: str, level: int) -> None:
        if self.base_level is None:
            self.base_level = level
        elif level < self.base_level:
            self.base_level = level

        adjusted_level = level - self.base_level + 1
        self.path_stack = [
            (item_heading, item_level)
            for item_heading, item_level in self.path_stack
            if item_level < adjusted_level
        ]

        current_heading = escape_path_segment(heading)
        tentative_names = [item_heading for item_heading, _ in self.path_stack]
        tentative_names.append(current_heading)
        tentative_path_parts = [self.relative_root] if self.relative_root else []
        tentative_path_parts.extend(tentative_names)
        tentative_path = self.split_char.join(tentative_path_parts)

        if tentative_path in self.path_counter:
            self.path_counter[tentative_path] += 1
            current_heading = f"{current_heading}_{self.path_counter[tentative_path]}"
        else:
            self.path_counter[tentative_path] = 1

        self.path_stack.append((current_heading, adjusted_level))
        heading_names = [item_heading for item_heading, _ in self.path_stack]
        path_parts = [self.relative_root] if self.relative_root else []
        path_parts.extend(heading_names)
        next_path = self.split_char.join(path_parts)
        self.close_section(next_path)
        self.path = next_path

    def append_content_item(self, item: str) -> None:
        self.content_items.append(item)

    def append_plain_text(self, text: str) -> None:
        self.content_items.append(text.strip())

    def append_row(self, row: ParserRowValues) -> None:
        self.rows.append(row)

    def schedule_deferred_task(self, task: MarkdownDeferredSummaryTask) -> None:
        self.deferred_llm_tasks.append(task)

    def collect_text_summary_tasks(self, summary_len: int) -> None:
        if not self.llm_parameters.get("summary_txt"):
            return

        for index, entry in enumerate(self.rows):
            marker = entry[2]
            if isinstance(marker, str) and marker.strip().split("\n", 1)[0].lower() in {
                "image",
                "table",
            }:
                continue
            content = str(entry[0])
            if (
                len(content) > summary_len
                and not entry[COL_SUMMARY]
                and not entry[COL_ENTITIES]
            ):
                self.deferred_llm_tasks.append(
                    TextDeferredSummaryTask(row_index=index, content=content)
                )

    def to_dataframe(self) -> pd.DataFrame:
        rows_builder = ParsedRowsBuilder()
        for row_values in self.rows:
            rows_builder.append(ParsedRow.from_values(row_values))
        return process_dup_paths_df(rows_builder.to_dataframe())


