"""Preserve the two column projections while parsing a structured table pipeline."""

import csv
import math
from collections.abc import Iterable, Iterator, Sequence
from datetime import date, time
from io import BytesIO, StringIO
from typing import Any
from zipfile import ZipFile

from openpyxl import load_workbook
from openpyxl.xml.constants import MAX_COLUMN, MAX_ROW

from core.app.table import _deduplicate_column_names
from core.nlp import find_codec
from core.utils.table_metadata import TABLE_ROW_KEY, table_column_roles
from deepdoc.parser.excel_parser import ILLEGAL_CHARACTERS_RE

# Match the bounded local Office reader. Sheet coordinates alone do not bound
# repeated header/shared-string expansion or the product of many sparse rows.
_MAX_EXPANDED = 64 << 20


class _TableBudget:
    def __init__(self) -> None:
        self.cells = _MAX_EXPANDED // 16
        self.materialized = _MAX_EXPANDED
        self.projected = _MAX_EXPANDED


def _table_cell(value: Any) -> str | bool | int | float | None:
    if isinstance(value, str):
        return value if value.strip() else None
    if isinstance(value, int) and abs(value) > (1 << 53) - 1:
        return str(value)
    if isinstance(value, int) or (isinstance(value, float) and math.isfinite(value)):
        return value
    if isinstance(value, (date, time)):
        return value.isoformat()
    return None


def _cell_text(value: str | bool | int | float) -> str:
    return str(value).lower() if isinstance(value, bool) else str(value)


def _project_sheet(rows: Iterable[tuple[int, Sequence[Any]]], sheet_index: int, roles: dict[str, str], budget: _TableBudget) -> Iterator[dict[str, Any]]:
    names: list[str] = []
    for row_index, row in rows:
        budget.cells -= len(row)
        if row_index >= MAX_ROW or len(row) > MAX_COLUMN or budget.cells < 0:
            raise ValueError("Table exceeds worksheet limits.")
        budget.materialized -= sum(len(cell.encode("utf-8")) for cell in row if isinstance(cell, str))
        if budget.materialized < 0:
            raise ValueError("Table string expansion exceeds limit.")
        if not names:
            headers = [_cell_text(value).removeprefix("\ufeff").strip() if (value := _table_cell(cell)) is not None else "" for cell in row]
            if any(headers):
                names = _deduplicate_column_names(name or f"Column_{i + 1}" for i, name in enumerate(headers))
            continue
        data: dict[str, Any] = {}
        lines = []
        for index, raw in enumerate(row):
            value = _table_cell(raw)
            if value is None:
                continue
            if index >= len(names):
                # A wider row must not shift previously assigned names or overwrite a real Column_N.
                names = _deduplicate_column_names([*names, *(f"Column_{i + 1}" for i in range(len(names), len(row)))])
            name = names[index]
            role = roles.get(name, "both")
            text = _cell_text(value)
            budget.projected -= (len(name.encode("utf-8")) + len(text.encode("utf-8")) + 4) * (2 if role == "both" else 1)
            if budget.projected < 0:
                raise ValueError("Table output exceeds size limit.")
            if role != "metadata":
                lines.append(f"- {name}: {text}")
            if role != "indexing":
                data[name] = value
        if lines or data:
            yield {"text": "\n".join(lines) or f"Row {row_index}", "doc_type_kwd": "text", "chunk_data": data, TABLE_ROW_KEY: f"{sheet_index}:{row_index}"}


def _delimited_rows(blob: bytes, delimiter: str) -> Iterator[tuple[int, Sequence[Any]]]:
    try:
        text = blob.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = blob.decode(find_codec(blob))
    reader = csv.reader(StringIO(ILLEGAL_CHARACTERS_RE.sub(" ", text), newline=None), delimiter=delimiter, strict=True)
    start = 0
    for row in reader:
        yield start, row
        start = reader.line_num  # Quoted cells may span physical lines.


def _xlsx_rows(sheet: Any) -> Iterator[tuple[int, Sequence[Any]]]:
    # Ignore stale display dimensions. ReadOnlyWorksheet supplies empty tuples
    # for gaps, so skip them before building a list of cells or inspecting keys.
    sheet.reset_dimensions()
    for index, row in enumerate(sheet.iter_rows()):
        if index >= MAX_ROW:
            raise ValueError("Invalid XLSX row reference.")
        if not row:
            continue
        if len(row) > MAX_COLUMN:
            raise ValueError("Invalid XLSX column reference.")
        yield index, [cell.value if cell.data_type != "e" else None for cell in row]


def parse_table_rows(name: str, blob: bytes, setup: dict[str, Any]) -> list[dict[str, Any]]:
    """Read cells without image enrichment, database writes or a lossy HTML round trip."""
    if setup.get("column_mode") not in (None, "", "auto", "manual"):
        raise ValueError("Invalid table column mode.")
    configured = setup.get("column_roles")
    if configured is not None and (not isinstance(configured, dict) or any(not isinstance(role, str) for role in configured.values())):
        raise ValueError("Invalid table column roles.")
    # The pipeline honors explicit roles even under automatic discovery.
    roles = table_column_roles({"table_column_mode": "manual", "table_column_roles": configured})
    if len(blob) > 32 << 20:
        raise ValueError("Table document exceeds size limit.")
    budget = _TableBudget()
    extension = name.rsplit(".", 1)[-1].lower()
    if extension in ("csv", "tsv"):
        return list(_project_sheet(_delimited_rows(blob, "," if extension == "csv" else "\t"), 0, roles, budget))
    if extension != "xlsx":
        raise ValueError("Unsupported structured spreadsheet format.")

    # Stream the worksheet directly. DataFrame inference mangles duplicate
    # headers, omits empty rows and coerces typed cells in sparse columns.
    with ZipFile(BytesIO(blob)) as archive:
        entries = archive.infolist()
        if len(entries) > 4096 or sum(item.file_size for item in entries) > _MAX_EXPANDED:
            raise ValueError("Office archive exceeds size limit.")
    workbook = load_workbook(BytesIO(blob), read_only=True, data_only=True, keep_links=False)
    try:
        result: list[dict[str, Any]] = []
        for sheet_index, sheet in enumerate(workbook.worksheets):
            result.extend(_project_sheet(_xlsx_rows(sheet), sheet_index, roles, budget))
        return result
    finally:
        workbook.close()
