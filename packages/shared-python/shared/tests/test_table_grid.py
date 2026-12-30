from __future__ import annotations

import asyncio
from collections.abc import Mapping
from threading import Event

import pytest

from shared.services.retrieval.hydration import table_grid
from shared.services.retrieval.hydration.table_grid import (
    grid_sql_rows,
    html_to_grid,
    render_explore_table,
    sql_columns,
)
from shared.services.retrieval.settings import LARGE_TABLE_AXIS

FLAT_HTML = (
    "<table>"
    "<thead>"
    '<tr><th colspan="2">2024</th></tr>'
    "<tr><th>Q1</th><th>Q2</th></tr>"
    "</thead>"
    "<tbody>"
    '<tr><th scope="row">North</th><td>10</td><td>20</td></tr>'
    "</tbody>"
    "</table>"
)

FLAT_METADATA = {
    "header_row_count": 2,
    "row_header_col_count": 1,
    "column_headers": ["Item", "2024-->Q1", "2024-->Q2"],
}


_ROW = {"document_id": "doc", "chunk_id": "table", "job_result_id": "revision", "content": FLAT_HTML}


@pytest.mark.asyncio
async def test_concurrent_loads_share_a_single_parse_even_if_first_reader_is_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started, release = Event(), Event()
    calls = 0

    def load(row: Mapping[str, object]) -> str:
        nonlocal calls
        calls += 1
        started.set()
        assert release.wait(timeout=10)
        return FLAT_HTML

    monkeypatch.setattr(table_grid, "load_table_html", load)
    with table_grid.reuse_explore_tables():
        first = asyncio.create_task(asyncio.to_thread(table_grid.load_explore_table, _ROW))
        try:
            assert await asyncio.to_thread(started.wait, 5)
            second = asyncio.create_task(asyncio.to_thread(table_grid.load_explore_table, _ROW))
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
        finally:
            release.set()
        assert (await asyncio.wait_for(second, 10))[0] == FLAT_HTML
        assert calls == 1


def test_failure_does_not_poison_following_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    def load(row: Mapping[str, object]) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise table_grid.TableDownloadError("unavailable")
        return FLAT_HTML

    monkeypatch.setattr(table_grid, "load_table_html", load)
    with table_grid.reuse_explore_tables():
        with pytest.raises(table_grid.TableDownloadError):
            table_grid.load_explore_table(_ROW)
        assert table_grid.load_explore_table(_ROW)[0] == FLAT_HTML
        assert calls == 2


def test_limits_bypass_reuse_without_dropping_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(table_grid, "_MAX_TABLES", 1)
    with table_grid.reuse_explore_tables():
        first = table_grid.load_explore_table(_ROW)
        assert first is table_grid.load_explore_table(_ROW)
        next_revision = {**_ROW, "job_result_id": "next"}
        other = table_grid.load_explore_table(next_revision)
        assert other == first and other is not first
        assert other is not table_grid.load_explore_table(next_revision)
    monkeypatch.setattr(table_grid, "_MAX_TABLE_BYTES", 1)
    with table_grid.reuse_explore_tables():
        oversized = table_grid.load_explore_table(_ROW)
        assert oversized == first
        assert oversized is not table_grid.load_explore_table(_ROW)


def test_sql_columns_without_metadata_keeps_first_row_mapping() -> None:
    grid = [["Dose", "Unit"], ["30 mg", "tablet"]]
    assert sql_columns(grid) == ["row_header", "Unit"]
    assert grid_sql_rows(grid) == [["30 mg", "tablet"]]


def test_sql_columns_uses_flattened_headers_and_skips_header_rows() -> None:
    grid = html_to_grid(FLAT_HTML)
    columns = sql_columns(grid, FLAT_METADATA)
    rows = grid_sql_rows(grid, FLAT_METADATA)
    assert columns[0] == "row_header"
    assert "c_2024___Q1" in columns
    assert "c_2024___Q2" in columns
    assert rows == [["North", "10", "20"]]


def test_sql_columns_header_row_count_zero_uses_col_index() -> None:
    grid = [["Alice", "90"], ["Bob", "80"]]
    metadata = {
        "header_row_count": 0,
        "row_header_col_count": 0,
        "column_headers": [],
    }
    assert sql_columns(grid, metadata) == ["col_0", "col_1"]
    assert grid_sql_rows(grid, metadata) == [["Alice", "90"], ["Bob", "80"]]


def test_render_explore_table_large_preview_uses_flattened_headers() -> None:
    parts = ["<table>"]
    parts.append(
        "<tr>" + "".join(f"<th>H{col}</th>" for col in range(LARGE_TABLE_AXIS)) + "</tr>"
    )
    parts.append(
        "<tr>" + "".join(f"<td>R1C{col}</td>" for col in range(LARGE_TABLE_AXIS)) + "</tr>"
    )
    parts.append("</table>")
    text = render_explore_table(
        {
            "chunk_id": "chunk_flat",
            "document_id": "doc_a",
            "content": "".join(parts),
            "chunk_metadata": {
                "header_row_count": 1,
                "row_header_col_count": 0,
                "column_headers": ["Year-->Q1", "Year-->Q2", "Year-->Q3"],
            },
        }
    )
    assert "too large" in text
    assert "Year-->Q1" in text
    assert "Year-->Q2" in text
    assert "H0" not in text


def test_sql_columns_preserves_cjk_headers() -> None:
    grid = html_to_grid(FLAT_HTML)
    metadata = {
        "header_row_count": 2,
        "row_header_col_count": 1,
        "column_headers": ["序号", "金额（元）-->综合单价", "工程量"],
    }
    assert sql_columns(grid, metadata) == [
        "row_header",
        "金额_元____综合单价",
        "工程量",
    ]

