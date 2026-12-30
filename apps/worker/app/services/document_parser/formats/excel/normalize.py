from __future__ import annotations

import codecs
import csv
import io
import math
import re
from pathlib import Path

import openpyxl
from loguru import logger
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.cell.rich_text import CellRichText
from openpyxl.packaging.custom import BoolProperty, CustomPropertyList
from openpyxl.workbook.child import INVALID_TITLE_REGEX

from app.services.document_parser.conversion.legacy_converter import xls_to_xlsx
from app.services.document_parser.formats.excel.workbook_grid import (
    CSV_SOURCE_PROPERTY,
    general_number_text,
)
from shared.core.config import settings
from shared.core.exceptions.domain_exceptions import TableParsingException

# OOXML worksheet title limit.
_EXCEL_SHEET_TITLE_MAX_LENGTH = 31
# UTF-16 is read only behind its byte-order mark: without one, many GB18030
# byte sequences also decode as UTF-16 and turn into unrelated characters.
_UTF16_BOMS: tuple[bytes, ...] = (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)
_TABLE_TEXT_ENCODINGS: tuple[str, ...] = (
    "utf-8-sig",
    "gb18030",
    "latin-1",
)
# Delimiters a delimited text file is checked for; a file with none of them
# consistently present has a single column.
_CSV_DELIMITERS = ",\t;|"
# Excel forbids these characters in a sheet title; the work copy replaces them.
_SHEET_TITLE_REPLACEMENT = "_"
_WORK_DIR_NAME = ".work"
# Control characters that separate text; deleting them would join the words.
_LINE_BREAK_CONTROL_CHARACTERS = "\v\f"


def normalize_table_source(path: str, filename: str, output_dir: str) -> str:
    """Return an xlsx work path for csv/tsv/xls/xlsx sources.

    Conversion follows the on-disk source extension (same input the router
    used). The original filename only names the work copy and sheet title.
    """
    extension = Path(path).suffix.lower()
    if extension == ".xlsx":
        return path
    if extension == ".xls":
        converted_path, _converted_name = xls_to_xlsx(path, output_dir)
        return converted_path
    if extension in {".csv", ".tsv"}:
        return _delimited_text_to_xlsx(
            source_path=path,
            output_dir=output_dir,
            stem=Path(filename).stem,
        )
    raise TableParsingException(
        user_message=f"Unsupported spreadsheet source type: {extension}",
        reason="UNSUPPORTED_TABLE_SOURCE",
    )


def read_delimited_rows(path: str) -> list[list[str]]:
    """Decoded fields of a csv/tsv source, one list per row.

    A tsv is split on tabs; a csv delimiter is detected from the text. Fields
    hold no control characters that a worksheet cell cannot store.
    """
    delimiter = "\t" if Path(path).suffix.lower() == ".tsv" else None
    text = _decode_table_text(Path(path).read_bytes())
    return _clean_control_characters(_read_delimited_rows(text, delimiter=delimiter))


def _delimited_text_to_xlsx(
    *,
    source_path: str,
    output_dir: str,
    stem: str,
) -> str:
    rows = read_delimited_rows(source_path)
    destination = _work_xlsx_path(output_dir, stem)
    _write_xlsx_rows(
        destination=destination,
        sheet_title=_sheet_title_from_stem(stem),
        is_csv=Path(source_path).suffix.lower() == ".csv",
        rows=rows,
    )
    return str(destination)


def _decode_table_text(data: bytes) -> str:
    if data.startswith(_UTF16_BOMS):
        return data.decode("utf-16")
    last_decode_error: UnicodeDecodeError | None = None
    for encoding in _TABLE_TEXT_ENCODINGS:
        try:
            return data.decode(encoding)
        except UnicodeDecodeError as exc:
            last_decode_error = exc
    raise TableParsingException(
        user_message="Could not decode the spreadsheet text file",
        reason="TABLE_TEXT_DECODE_FAILED",
        original_exception=last_decode_error,
    ) from last_decode_error


def _read_delimited_rows(
    text: str,
    *,
    delimiter: str | None,
) -> list[list[str]]:
    if text == "":
        return []
    # A longer field raises; Python's default of 131,072 characters is below what
    # real files hold. No field is longer than the largest file accepted. The
    # limit is process-wide, so it is one constant and not the size of this text.
    csv.field_size_limit(settings.MAX_FILE_SIZE)
    stream = io.StringIO(text)
    if delimiter is None:
        try:
            reader = csv.reader(stream, csv.Sniffer().sniff(text, delimiters=_CSV_DELIMITERS))
        except csv.Error:
            reader = csv.reader(stream)
    else:
        reader = csv.reader(stream, delimiter=delimiter)
    return [list(row) for row in reader]


def _clean_control_characters(rows: list[list[str]]) -> list[list[str]]:
    cleaned_rows: list[list[str]] = []
    cleaned_count = 0
    for row in rows:
        cleaned_row: list[str] = []
        for field in row:
            cleaned_field, field_count = ILLEGAL_CHARACTERS_RE.subn(
                _replace_control_character, field
            )
            cleaned_row.append(cleaned_field)
            cleaned_count += field_count
        cleaned_rows.append(cleaned_row)
    if cleaned_count > 0:
        logger.warning(
            f"Cleaned {cleaned_count} control characters from a delimited table source"
        )
    return cleaned_rows


def _replace_control_character(match: re.Match[str]) -> str:
    return "\n" if match.group() in _LINE_BREAK_CONTROL_CHARACTERS else ""


def _work_xlsx_path(output_dir: str, stem: str) -> Path:
    work_dir = Path(output_dir) / _WORK_DIR_NAME
    work_dir.mkdir(parents=True, exist_ok=True)
    return work_dir / f"{stem}.xlsx"


def _sheet_title_from_stem(stem: str) -> str:
    title = INVALID_TITLE_REGEX.sub(_SHEET_TITLE_REPLACEMENT, stem)[
        :_EXCEL_SHEET_TITLE_MAX_LENGTH
    ]
    if not title:
        raise TableParsingException(
            user_message="Spreadsheet file name cannot be converted into an Excel sheet title",
            reason="INVALID_SHEET_TITLE",
        )
    return title


def _write_xlsx_rows(
    *,
    destination: Path,
    sheet_title: str,
    is_csv: bool,
    rows: list[list[str]],
) -> None:
    workbook = openpyxl.Workbook()
    if is_csv:
        # The openpyxl stubs omit Workbook.custom_doc_props.
        props: CustomPropertyList = getattr(workbook, "custom_doc_props")
        props.append(BoolProperty(name=CSV_SOURCE_PROPERTY, value=True))
    sheet = workbook.worksheets[0]
    sheet.title = sheet_title

    for row_index, row in enumerate(rows, start=1):
        for column_index, field in enumerate(row, start=1):
            value = _cell_value(field)
            # openpyxl cuts a plain string at Excel's 32,767 characters and reads
            # a leading "=" as a formula. It writes rich text as it is.
            sheet.cell(
                row=row_index,
                column=column_index,
                value=CellRichText(value) if isinstance(value, str) else value,
            )

    workbook.save(destination)
    workbook.close()


def _cell_value(field: str) -> str | int | float | None:
    """Store a field as a number only when the number shows exactly as written.

    ``001``, ``1.10``, ``+86…`` and ``1e5`` would show differently as numbers,
    so they stay text. Surrounding whitespace does not count.
    """
    if field.startswith("="):
        return field
    if field == "":
        return None
    written = field.strip()
    number = _parse_int(written)
    if number is None:
        number = _parse_float(written)
    if number is not None and general_number_text(number) == written:
        return number
    return field


def _parse_int(field: str) -> int | None:
    try:
        return int(field, 10)
    except ValueError:
        return None


def _parse_float(field: str) -> float | None:
    try:
        number = float(field)
    except ValueError:
        return None
    if not math.isfinite(number):
        return None
    return number
