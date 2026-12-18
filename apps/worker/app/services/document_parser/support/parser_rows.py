from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import pandas as pd
from pandas import Index

# Column order of the positional parser rows (``ParsedRow.to_list``). Defined in
# code next to ``ParsedRow`` so the two can never drift apart.
PARSER_ROW_COLUMNS: tuple[str, ...] = (
    "content",
    "path",
    "type",
    "length",
    "summary",
    "know_id",
    "tokens",
    "connectto",
    "addtime",
    "page_nums",
    "entities",
    "asset_title",
)

# ``extra_metadata`` is the trailing JSON-string column merged into chunk
# metadata by ``dataframe_to_chunks``, the same way the page track appends it.
PARSER_DF_COLUMNS: tuple[str, ...] = (*PARSER_ROW_COLUMNS, "extra_metadata")


def serialize_entities(entities: Any) -> str:
    """Serialize typed entities (§4.4) into the JSON string stored in the row.

    Accepts a list of ``{"text","type"}`` dicts (or objects exposing
    ``to_dict``). Returns ``""`` for an empty/invalid value so empty stays empty
    rather than becoming ``"[]"`` noise in the column.
    """
    if not entities:
        return ""
    normalized: list[dict[str, str]] = []
    for item in entities:
        if hasattr(item, "to_dict"):
            item = item.to_dict()
        if isinstance(item, dict):
            text = str(item.get("text", "")).strip()
            if not text:
                continue
            normalized.append({"text": text, "type": str(item.get("type", "")).strip()})
    if not normalized:
        return ""
    return json.dumps(normalized, ensure_ascii=False)


@dataclass(frozen=True)
class ParsedRow:
    content: str
    path: str
    type: str
    know_id: str
    addtime: str
    summary: str = ""
    tokens: str = ""
    connectto: str = ""
    page_nums: str = ""
    length: int | None = None
    entities: str = ""
    asset_title: str = ""
    extra_metadata: str = ""

    def to_list(self) -> list[object]:
        content_length = self.length if self.length is not None else len(self.content)
        return [
            self.content,
            self.path,
            self.type,
            content_length,
            self.summary,
            self.know_id,
            self.tokens,
            self.connectto,
            self.addtime,
            self.page_nums,
            self.entities,
            self.asset_title,
            self.extra_metadata,
        ]

    def to_dict(self) -> dict[str, object]:
        return dict(zip(PARSER_DF_COLUMNS, self.to_list()))

    @classmethod
    def from_values(cls, row_values: list[Any]) -> "ParsedRow":
        """Rebuild a row from its positional ``to_list`` form, read by column name."""
        values = dict(zip(PARSER_DF_COLUMNS, row_values))
        return cls(
            content=str(values.get("content", "")),
            path=str(values.get("path", "")),
            type=str(values.get("type", "")),
            length=int(values.get("length") or 0),
            summary=str(values.get("summary", "")),
            know_id=str(values.get("know_id", "")),
            tokens=str(values.get("tokens", "")),
            connectto=str(values.get("connectto", "")),
            addtime=str(values.get("addtime", "")),
            page_nums=str(values.get("page_nums", "")),
            entities=str(values.get("entities", "")),
            asset_title=str(values.get("asset_title", "")),
            extra_metadata=str(values.get("extra_metadata", "")),
        )


class ParsedRowsBuilder:
    def __init__(self) -> None:
        self._rows: list[ParsedRow] = []

    def append(self, row: ParsedRow) -> None:
        self._rows.append(row)

    def extend(self, rows: list[ParsedRow]) -> None:
        self._rows.extend(rows)

    def to_dataframe(self) -> pd.DataFrame:
        return pd.DataFrame(
            [row.to_list() for row in self._rows],
            columns=Index(PARSER_DF_COLUMNS),
        )


# Column indices into the positional raw-row lists (markdown/docx tracks). Named
# here so callers never poke magic offsets into a row.
COL_SUMMARY = PARSER_ROW_COLUMNS.index("summary")
COL_CONNECTTO = PARSER_ROW_COLUMNS.index("connectto")
COL_ENTITIES = PARSER_ROW_COLUMNS.index("entities")
COL_ASSET_TITLE = PARSER_ROW_COLUMNS.index("asset_title")


def apply_body_summary(row: list[Any], result: Any) -> None:
    """Write a ``BodySummary`` (Contract A) onto a positional raw row by name."""
    row[COL_SUMMARY] = result.summary or ""
    row[COL_ENTITIES] = serialize_entities(getattr(result, "entities", None))
