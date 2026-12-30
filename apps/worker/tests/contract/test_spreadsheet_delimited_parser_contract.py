from __future__ import annotations

import os
from pathlib import Path

import pytest
from pytest import MonkeyPatch

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://test:test@localhost/test")
os.environ.setdefault("TMP_PATH", "/tmp/knowhere-test")
os.environ.setdefault("S3_BUCKET_NAME", "test-uploads")
os.environ.setdefault("S3_ACCESS_KEY_ID", "test")
os.environ.setdefault("S3_SECRET_ACCESS_KEY", "test")
os.environ.setdefault("S3_TEMP_PATH", "/tmp")


@pytest.fixture(autouse=True)
def _fail_closed_spreadsheet_headers(
    monkeypatch: MonkeyPatch,
    worker_contract_environment: None,
) -> None:
    del worker_contract_environment
    monkeypatch.setattr(
        "app.services.document_parser.formats.excel.header_detect."
        "TextClientSpreadsheetHeaderDetector.detect_spreadsheet_headers",
        lambda self, rows_text: None,
    )
    monkeypatch.setattr(
        "app.services.document_parser.formats.excel.header_detect."
        "TextClientSpreadsheetHeaderDetector.locate_header_start",
        lambda self, rows_text: None,
    )
    monkeypatch.setattr(
        "app.services.document_parser.support.choice_judge."
        "GatewayLunaJudge.choose",
        lambda self, **kwargs: None,
    )


def _parse_table_source(
    *,
    source_path: Path,
    filename: str,
    output_root: Path,
):
    from app.services.document_parser.parse_service import checkerboard_parse_output

    return checkerboard_parse_output(
        file_full_path=str(source_path),
        filename=filename,
        output_dir=str(output_root),
        internal_output_filename=filename,
        summary_image=False,
        summary_table=False,
        summary_txt=False,
        smart_title_parse=False,
        stopwords=[],
    )


def _assert_single_table_chunk(parse_output, *, filename: str, sheet_title: str) -> str:
    parsed_df = parse_output.parsed_df
    assert parsed_df is not None
    assert len(parsed_df) == 1
    assert parsed_df["type"].iloc[0].startswith("table")
    assert parsed_df["path"].tolist() == [f"{filename}/{sheet_title}"]
    assert str(parsed_df["content"].iloc[0]).startswith("tables/")
    table_html = (
        Path(parse_output.output_dir) / parsed_df["content"].iloc[0]
    ).read_text(encoding="utf-8")
    work_xlsx = Path(parse_output.output_dir) / ".work" / f"{Path(filename).stem}.xlsx"
    assert work_xlsx.is_file()
    return table_html


def _csv_projection(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    data: bytes,
    prediction: tuple[int, int],
) -> tuple[str, dict, list[str], list[list[str]]]:
    from shared.services.chunks.dataframe_chunk_converter import dataframe_to_chunks
    from shared.services.retrieval.hydration.table_grid import (
        grid_sql_rows,
        html_to_grid,
        sql_columns,
    )

    monkeypatch.setattr(
        "app.services.document_parser.formats.excel.header_detect."
        "TextClientSpreadsheetHeaderDetector.detect_spreadsheet_headers",
        lambda self, rows_text: prediction,
    )
    source = tmp_path / "upload.CSV"
    source.write_bytes(data)
    # The router uses the source path even when the display name has no suffix.
    parsed = _parse_table_source(
        source_path=source, filename="vendors", output_root=tmp_path / "parser-output"
    )
    html = _assert_single_table_chunk(parsed, filename="vendors", sheet_title="vendors")
    metadata = dataframe_to_chunks(parsed.parsed_df)[0]["metadata"]
    assert isinstance(metadata, dict)
    grid = html_to_grid(html)
    return html, metadata, sql_columns(grid, metadata), grid_sql_rows(grid, metadata)


@pytest.mark.parametrize("row_header_width", [0, 1, 2])
def test_flat_csv_keeps_repeated_leading_fields_queryable(
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
    row_header_width: int,
) -> None:
    data = (
        b"Region,Supplier,Product,Description,Requirements\n"
        b"North,Acme,Apple,A,Small\n"
        b"North,Acme,Berry,B,Small\n"
        b"North,Sun,Cherry,C,Heavy\n"
        b"South,Acme,Dates,D,Large\n"
        b"South,Sun,Fig,F,Medium\n"
    )
    html, metadata, columns, rows = _csv_projection(
        tmp_path, monkeypatch, data, (1, row_header_width)
    )
    fields = ["Region", "Supplier", "Product", "Description", "Requirements"]
    assert metadata["header_row_count"] == 1
    assert metadata["row_header_col_count"] == 0
    assert metadata["column_headers"] == fields
    assert 'scope="row"' not in html
    assert columns == ["row_header", *fields]
    assert all(row[0] == "" for row in rows)
    records = [dict(zip(columns, row, strict=True)) for row in rows]
    assert [r["Product"] for r in records if r["Supplier"] == "Acme"] == [
        "Apple",
        "Berry",
        "Dates",
    ]
    assert [r["Product"] for r in records if r["Region"] == "North"] == [
        "Apple",
        "Berry",
        "Cherry",
    ]


def test_headerless_csv_keeps_first_record(
    tmp_path: Path, monkeypatch: MonkeyPatch
) -> None:
    _, _, columns, rows = _csv_projection(
        tmp_path, monkeypatch, b"North,Acme\nSouth,Acme\n", (0, 1)
    )
    assert columns == ["col_0", "col_1"]
    assert rows == [["North", "Acme"], ["South", "Acme"]]


@pytest.mark.parametrize("header", [b",Score", b"Score,score"])
def test_ambiguous_csv_keeps_detected_row_headers(
    tmp_path: Path, monkeypatch: MonkeyPatch, header: bytes
) -> None:
    html, metadata, _, rows = _csv_projection(
        tmp_path, monkeypatch, header + b"\nNorth,10\nSouth,20\n", (1, 1)
    )
    assert metadata["row_header_col_count"] == 1
    assert 'scope="row"' in html
    assert rows == [["North", "10"], ["South", "20"]]


def test_utf8_sig_csv_parses_to_table_html(
    worker_contract_environment: None,
    tmp_path: Path,
) -> None:
    del worker_contract_environment
    source_path = tmp_path / "budget.csv"
    source_path.write_bytes("Region,Value\nNorth,10\n".encode("utf-8-sig"))

    parse_output = _parse_table_source(
        source_path=source_path,
        filename="budget.csv",
        output_root=tmp_path / "parser-output",
    )
    table_html = _assert_single_table_chunk(
        parse_output,
        filename="budget.csv",
        sheet_title="budget",
    )
    assert "Region" in table_html
    assert "North" in table_html
    assert "10" in table_html


def test_gb18030_csv_parses_to_table_html(
    worker_contract_environment: None,
    tmp_path: Path,
) -> None:
    del worker_contract_environment
    source_path = tmp_path / "products.csv"
    source_path.write_bytes("产品,数量\n茶叶,2\n".encode("gb18030"))

    parse_output = _parse_table_source(
        source_path=source_path,
        filename="products.csv",
        output_root=tmp_path / "parser-output",
    )
    table_html = _assert_single_table_chunk(
        parse_output,
        filename="products.csv",
        sheet_title="products",
    )
    assert "产品" in table_html
    assert "茶叶" in table_html


def test_quoted_newline_csv_parses_to_table_html(
    worker_contract_environment: None,
    tmp_path: Path,
) -> None:
    del worker_contract_environment
    source_path = tmp_path / "notes.csv"
    source_path.write_text('title,note\n"hello\nworld",ok\n', encoding="utf-8")

    parse_output = _parse_table_source(
        source_path=source_path,
        filename="notes.csv",
        output_root=tmp_path / "parser-output",
    )
    table_html = _assert_single_table_chunk(
        parse_output,
        filename="notes.csv",
        sheet_title="notes",
    )
    assert "hello" in table_html
    assert "world" in table_html
    assert "ok" in table_html


def test_tsv_tab_parses_to_table_html(
    worker_contract_environment: None,
    tmp_path: Path,
) -> None:
    del worker_contract_environment
    source_path = tmp_path / "budget.tsv"
    source_path.write_text("Region\tValue\nNorth\t10\n", encoding="utf-8")

    parse_output = _parse_table_source(
        source_path=source_path,
        filename="budget.tsv",
        output_root=tmp_path / "parser-output",
    )
    table_html = _assert_single_table_chunk(
        parse_output,
        filename="budget.tsv",
        sheet_title="budget",
    )
    assert "Region" in table_html
    assert "North" in table_html
    assert "10" in table_html


def _table_cells(table_html: str) -> list[str]:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(table_html, "html.parser")
    return [cell.get_text(strip=True) for cell in soup.find_all(["th", "td"])]


def _parse_single_table(tmp_path: Path, filename: str, data: bytes, sheet_title: str) -> str:
    source_path = tmp_path / filename
    source_path.write_bytes(data)
    parse_output = _parse_table_source(
        source_path=source_path,
        filename=filename,
        output_root=tmp_path / "parser-output",
    )
    return _assert_single_table_chunk(
        parse_output,
        filename=filename,
        sheet_title=sheet_title,
    )


def test_single_column_csv_parses_as_one_column(
    worker_contract_environment: None,
    tmp_path: Path,
) -> None:
    del worker_contract_environment
    table_html = _parse_single_table(tmp_path, "names.csv", b"name\nalice\nbob\n", "names")
    assert _table_cells(table_html) == ["name", "alice", "bob"]


def test_semicolon_csv_detects_its_delimiter(
    worker_contract_environment: None,
    tmp_path: Path,
) -> None:
    del worker_contract_environment
    table_html = _parse_single_table(
        tmp_path, "eu.csv", b"Region;Value\nNorth;10\nSouth;20\n", "eu"
    )
    assert _table_cells(table_html) == ["Region", "Value", "North", "10", "South", "20"]


def test_csv_filename_with_sheet_title_characters_parses(
    worker_contract_environment: None,
    tmp_path: Path,
) -> None:
    del worker_contract_environment
    table_html = _parse_single_table(
        tmp_path, "report[2024].csv", b"a,b\nx,y\n", "report_2024_"
    )
    assert _table_cells(table_html) == ["a", "b", "x", "y"]


def test_csv_numbers_keep_their_written_form(
    worker_contract_environment: None,
    tmp_path: Path,
) -> None:
    del worker_contract_environment
    table_html = _parse_single_table(
        tmp_path,
        "numbers.csv",
        b"id,amt,phone,sci,padded,plain\n001,1.10,+8613800000000,1e5, 12 ,3.5\n",
        "numbers",
    )
    assert _table_cells(table_html) == [
        "id", "amt", "phone", "sci", "padded", "plain",
        "001", "1.10", "+8613800000000", "1e5", "12", "3.5",
    ]


def test_short_gb18030_csv_is_not_read_as_utf16(
    worker_contract_environment: None,
    tmp_path: Path,
) -> None:
    del worker_contract_environment
    data = "名名,数量\n".encode("gb18030")
    assert data.decode("utf-16")  # these bytes are also valid UTF-16 without a BOM
    table_html = _parse_single_table(tmp_path, "short.csv", data, "short")
    assert _table_cells(table_html) == ["名名", "数量"]


def test_utf16_csv_with_bom_parses(
    worker_contract_environment: None,
    tmp_path: Path,
) -> None:
    del worker_contract_environment
    table_html = _parse_single_table(
        tmp_path, "wide.csv", "产品,数量\n茶叶,2\n".encode("utf-16"), "wide"
    )
    assert _table_cells(table_html) == ["产品", "数量", "茶叶", "2"]


@pytest.mark.parametrize(
    ("filename", "data"),
    [
        ("admission.csv", b"school,text\nnorth,Computer\x02 Science\n"),
        ("admission.tsv", b"school\ttext\nnorth\tComputer\x02 Science\n"),
    ],
)
def test_control_characters_are_removed_from_cells(
    worker_contract_environment: None,
    tmp_path: Path,
    filename: str,
    data: bytes,
) -> None:
    del worker_contract_environment
    table_html = _parse_single_table(tmp_path, filename, data, "admission")
    assert _table_cells(table_html) == ["school", "text", "north", "Computer Science"]


def _work_copy_rows(source_path: Path, output_dir: Path) -> list[list[object]]:
    from openpyxl import load_workbook

    from app.services.document_parser.formats.excel.normalize import (
        normalize_table_source,
    )

    workbook = load_workbook(
        normalize_table_source(str(source_path), source_path.name, str(output_dir))
    )
    try:
        return [list(row) for row in workbook.worksheets[0].iter_rows(values_only=True)]
    finally:
        workbook.close()


def test_vertical_tab_and_form_feed_become_line_breaks(
    worker_contract_environment: None,
    tmp_path: Path,
) -> None:
    del worker_contract_environment
    source_path = tmp_path / "breaks.csv"
    source_path.write_bytes(b"id,text\n1,one\x0btwo\x0cthree\n")
    assert _work_copy_rows(source_path, tmp_path) == [
        ["id", "text"],
        [1, "one\ntwo\nthree"],
    ]


def test_fields_without_control_characters_are_unchanged(
    worker_contract_environment: None,
    tmp_path: Path,
) -> None:
    del worker_contract_environment
    from app.services.document_parser.formats.excel.normalize import read_delimited_rows

    source_path = tmp_path / "plain.csv"
    source_path.write_bytes(
        'name,note\n 茶叶 ,"line\nbreak\tand tab"\n001,=SUM(1)\n'.encode()
    )
    assert read_delimited_rows(str(source_path)) == [
        ["name", "note"],
        [" 茶叶 ", "line\nbreak\tand tab"],
        ["001", "=SUM(1)"],
    ]


def test_estimate_counts_the_cells_left_after_removing_control_characters(
    worker_contract_environment: None,
    tmp_path: Path,
) -> None:
    del worker_contract_environment
    from app.services.document_parser.formats.excel.normalize import read_delimited_rows

    source_path = tmp_path / "cells.csv"
    source_path.write_bytes(b"a,b,c\n\x02,x\x02,\x0c\n\x00\x1f,y,=z\x02\n")
    written = [
        value
        for row in _work_copy_rows(source_path, tmp_path)
        for value in row
        if value is not None
    ]
    # The page estimate that billing uses counts these fields.
    counted = [
        field
        for row in read_delimited_rows(str(source_path))
        for field in row
        if field != ""
    ]
    assert written == counted == ["a", "b", "c", "x", "\n", "y", "=z"]


def test_control_character_log_has_the_count_but_not_the_content(
    worker_contract_environment: None,
    tmp_path: Path,
) -> None:
    del worker_contract_environment
    from loguru import logger

    from app.services.document_parser.formats.excel.normalize import read_delimited_rows

    dirty_path = tmp_path / "dirty.csv"
    dirty_path.write_bytes(b"id,text\n1,private\x02\x0btext\n")
    clean_path = tmp_path / "clean.csv"
    clean_path.write_bytes(b"id,text\n1,ok\n")
    messages: list[str] = []
    sink_id = logger.add(lambda message: messages.append(str(message)), level="WARNING")
    try:
        read_delimited_rows(str(dirty_path))
        read_delimited_rows(str(clean_path))
    finally:
        logger.remove(sink_id)

    assert len(messages) == 1
    assert "Cleaned 2 control characters" in messages[0]
    assert "private" not in messages[0]


def _long_text(length: int) -> str:
    """Text whose every part is distinct, so a cut or a repeat is visible."""
    numbered = "".join(f"句{index:07d}。" for index in range(length // 9 + 1))
    return numbered[:length]


# Excel holds 32,767 characters in a cell; Python's csv module reads 131,072 in a field.
@pytest.mark.parametrize("length", [32_767, 32_768, 131_073, 200_000])
def test_long_fields_reach_the_work_copy_whole(
    worker_contract_environment: None,
    tmp_path: Path,
    length: int,
) -> None:
    del worker_contract_environment
    text = _long_text(length)
    source_path = tmp_path / "long.csv"
    source_path.write_bytes(f"id,text\nfirst,{text}\nsecond,={text}\n".encode())
    rows = _work_copy_rows(source_path, tmp_path)
    assert [[len(str(value)) for value in row] for row in rows] == [
        [2, 4],
        [5, length],
        [6, length + 1],
    ]
    assert rows[1][1] == text
    assert rows[2][1] == f"={text}"


@pytest.mark.parametrize(("extension", "delimiter"), [("csv", ","), ("tsv", "\t")])
def test_long_field_is_whole_in_the_table_html(
    worker_contract_environment: None,
    tmp_path: Path,
    extension: str,
    delimiter: str,
) -> None:
    del worker_contract_environment
    text = _long_text(200_000)
    table_html = _parse_single_table(
        tmp_path,
        f"long.{extension}",
        f"school{delimiter}text\nnorth{delimiter}{text}\n".encode(),
        "long",
    )
    assert _table_cells(table_html) == ["school", "text", "north", text]


def test_long_field_is_whole_after_the_baseline_and_after_refinement(
    worker_contract_environment: None,
    tmp_path: Path,
    monkeypatch: MonkeyPatch,
) -> None:
    del worker_contract_environment
    import shutil

    from app.services.document_ingestion.sheet_enrichment_service import (
        SheetRevisionTarget,
        refine_sheet_group,
    )
    from app.services.document_parser.formats.excel.baseline import (
        WORKBOOK_REL,
        parse_excel_baseline,
    )
    from app.services.document_parser.formats.excel.normalize import (
        normalize_table_source,
    )

    text = _long_text(200_000)
    source_path = tmp_path / "long.csv"
    source_path.write_bytes(f"school,text\nnorth,{text}\n".encode())
    baseline_dir = tmp_path / "baseline"
    baseline = parse_excel_baseline(
        normalize_table_source(str(source_path), "long.csv", str(baseline_dir)),
        file_name="long.csv",
        output_dir=str(baseline_dir),
        relative_root="long.csv",
    )
    baseline_html = (baseline_dir / str(baseline["content"].iloc[0])).read_text(
        encoding="utf-8"
    )
    assert _table_cells(baseline_html) == ["school", "text", "north", text]
    coarse_metadata = baseline["extra_metadata"].iloc[0]
    assert text in str(coarse_metadata)

    class _BaselineStorage:
        def download_raw_to_temp(self, *, relative_path: str, temp_dir: str, **_: object) -> str:
            target = Path(temp_dir) / "downloaded.xlsx"
            shutil.copyfile(baseline_dir / relative_path, target)
            return str(target)

    monkeypatch.setattr(
        "app.services.document_parser.formats.excel.header_detect."
        "TextClientSpreadsheetHeaderDetector.detect_spreadsheet_headers",
        lambda self, rows_text: (1, 1),
    )
    # Refinement reads the stored xlsx, even if the display name loses its suffix.
    workspace_dir = tmp_path / "workspace"
    refined = refine_sheet_group(
        workspace_dir=str(workspace_dir),
        target=SheetRevisionTarget(
            document_id="doc_long",
            job_id="job_long",
            user_id="owner",
            namespace="default",
            source_file_name="long",
            raw_prefix=None,
            job_metadata={
                "sheet_progressive_artifact_refs": [WORKBOOK_REL],
                "parsing_params": {"summary_table": False},
            },
            claim_generation=None,
            serving_raw_prefix=None,
        ),
        scope_id="sheets:1",
        sheet_names=("long",),
        storage=_BaselineStorage(),  # type: ignore[arg-type]
    )
    assert refined.chunks[0]["metadata"]["row_header_col_count"] == 0
    refined_tables = list(workspace_dir.rglob("tables/*.html"))
    assert len(refined_tables) == 1
    assert _table_cells(refined_tables[0].read_text(encoding="utf-8")) == [
        "school",
        "text",
        "north",
        text,
    ]
