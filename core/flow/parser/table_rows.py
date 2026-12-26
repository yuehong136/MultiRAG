"""Preserve the two column projections while parsing a structured table pipeline."""

import csv
import math
from collections.abc import Iterable, Iterator, Sequence
from datetime import date, time
from io import BytesIO, StringIO
from typing import Any

from openpyxl import load_workbook

from common.constants import MAXIMUM_TASK_PAGE_NUMBER
from core.app.table import _deduplicate_column_names
from core.nlp import find_codec
from core.utils.table_metadata import TABLE_ROW_KEY, table_column_roles
from deepdoc.parser.excel_parser import ILLEGAL_CHARACTERS_RE


def _table_cell(value: Any) -> str | bool | int | float | None:
    if isinstance(value, str):
        return value if value.strip() else None
    if isinstance(value, int) or (isinstance(value, float) and math.isfinite(value)):
        return value
    if isinstance(value, (date, time)):
        return value.isoformat()
    return None


def _cell_text(value: str | bool | int | float) -> str:
    return str(value).lower() if isinstance(value, bool) else str(value)


def _project_sheet(rows: Iterable[tuple[int, Sequence[Any]]], sheet_index: int, roles: dict[str, str]) -> Iterator[dict[str, Any]]:
    names: list[str] = []
    for row_index, row in rows:
        if row_index >= MAXIMUM_TASK_PAGE_NUMBER:
            break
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
            if role != "metadata":
                lines.append(f"- {name}: {_cell_text(value)}")
            if role != "indexing":
                data[name] = value
        if lines or data:
            yield {"text": "\n".join(lines) or f"Row {row_index}", "doc_type_kwd": "text", "chunk_data": data, TABLE_ROW_KEY: f"{sheet_index}:{row_index}"}


def _delimited_rows(blob: bytes, delimiter: str) -> Iterator[tuple[int, Sequence[Any]]]:
    try:
        text = blob.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = blob.decode(find_codec(blob))
    reader = csv.reader(StringIO(ILLEGAL_CHARACTERS_RE.sub(" ", text), newline=""), delimiter=delimiter)
    start = 0
    for row in reader:
        yield start, row
        start = reader.line_num  # Quoted cells may span physical lines.


def parse_table_rows(name: str, blob: bytes, setup: dict[str, Any]) -> list[dict[str, Any]]:
    """Read cells without image enrichment, database writes or a lossy HTML round trip."""
    if setup.get("column_mode") not in (None, "", "auto", "manual"):
        raise ValueError("Invalid table column mode.")
    configured = setup.get("column_roles")
    if configured is not None and (not isinstance(configured, dict) or any(not isinstance(role, str) for role in configured.values())):
        raise ValueError("Invalid table column roles.")
    # The pipeline honors explicit roles even under automatic discovery.
    roles = table_column_roles({"table_column_mode": "manual", "table_column_roles": configured})
    extension = name.rsplit(".", 1)[-1].lower()
    if extension in ("csv", "tsv"):
        return list(_project_sheet(_delimited_rows(blob, "," if extension == "csv" else "\t"), 0, roles))
    if extension != "xlsx":
        raise ValueError("Unsupported structured spreadsheet format.")

    # Stream the worksheet directly. DataFrame inference mangles duplicate
    # headers, omits empty rows and coerces typed cells in sparse columns.
    workbook = load_workbook(BytesIO(blob), read_only=True, data_only=True, keep_links=False)
    try:
        result: list[dict[str, Any]] = []
        for sheet_index, sheet in enumerate(workbook.worksheets):
            sheet.reset_dimensions()
            rows = ((i, [cell.value if cell.data_type != "e" else None for cell in row]) for i, row in enumerate(sheet.iter_rows()))
            result.extend(_project_sheet(rows, sheet_index, roles))
        return result
    finally:
        workbook.close()
